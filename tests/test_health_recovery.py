import asyncio
import contextlib
import os
import queue
import signal
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, UTC

import pytest
import requests

from better_colab import ExecutionState
from better_colab.controller import ControllerServer
from better_colab.controller_client import ControllerClient
from better_colab.errors import ExitCode, api_error
from better_colab.execution import ExecutionCoordinator
from better_colab.kernel_transport import (
    KernelEvent,
    KernelIdleProof,
    PreparedExecution,
    TransportDisconnected,
)
from better_colab.models import CompletionSource
from better_colab.storage import DurableStore, ProfileSpec, StatePaths


@pytest.fixture
def paths(tmp_path):
    return StatePaths(
        state_dir=tmp_path / "state",
        runtime_dir=tmp_path / "run",
    )


@pytest.fixture
def profile(tmp_path):
    return ProfileSpec.from_values(
        config_path=tmp_path / "sessions.json",
        auth_provider="oauth2",
        oauth_config_path=tmp_path / "oauth.json",
    )


@pytest.fixture
def store(paths, profile):
    value = DurableStore(paths=paths, profile=profile)
    value.upsert_session(
        name="training",
        endpoint="endpoint",
        backend_url="https://runtime.example",
        runtime_token="secret",
        hardware="CPU",
        kernel_id="kernel-live",
        jupyter_session_id="jupyter-live",
    )
    yield value
    value.close()


def _event(channel, message_type, parent, content):
    return KernelEvent(
        channel=channel,
        message={
            "header": {"msg_type": message_type, "msg_id": str(uuid.uuid4())},
            "parent_header": {"msg_id": parent},
            "content": content,
        },
    )


def _create_running(store, execution_id, *, message_id="original-message"):
    record = store.create_execution(
        execution_id=execution_id,
        session_name="training",
        source=b"import time; time.sleep(10)",
        provenance={"kind": "stdin"},
        request={"session": "training", "source_sha256": "source"},
    )
    store.begin_dispatch(
        record.execution_id,
        kernel_message_id=message_id,
        session_endpoint="endpoint",
        kernel_id="kernel-live",
        jupyter_session_id="jupyter-live",
    )
    return store.confirm_dispatch(record.execution_id)


def test_kernel_idle_proof_requires_matching_reply_and_idle():
    proof = KernelIdleProof("kernel-info")
    proof.observe(
        _event(
            "iopub",
            "status",
            "kernel-info",
            {"execution_state": "idle"},
        )
    )
    assert proof.idle is False
    proof.observe(
        _event(
            "shell",
            "kernel_info_reply",
            "kernel-info",
            {"status": "ok", "protocol_version": "5.3"},
        )
    )
    assert proof.idle is True


class _RecoveryTransport:
    kernel_id = "kernel-live"
    jupyter_session_id = "jupyter-live"

    def __init__(self, events):
        self.events = queue.Queue()
        for event in events:
            self.events.put(event)
        self.sent_message_types = []
        self.closed = False

    def prepare_execution(self, _code):
        raise AssertionError("confirmed execution must never be replayed")

    def prepare_kernel_info(self):
        return PreparedExecution(
            message_id="kernel-info",
            message={
                "header": {
                    "msg_id": "kernel-info",
                    "msg_type": "kernel_info_request",
                },
                "content": {},
            },
        )

    def send(self, prepared):
        self.sent_message_types.append(prepared.message["header"]["msg_type"])

    def next_event(self, timeout):
        try:
            return self.events.get(timeout=timeout)
        except queue.Empty as error:
            raise TimeoutError from error

    def interrupt(self):
        pass

    def close(self):
        self.closed = True


def test_restart_reconciles_ambiguous_and_already_durable_proof(store):
    dispatching = store.create_execution(
        execution_id="00000000-0000-4000-8000-000000000701",
        session_name="training",
        source=b"pass",
        provenance={"kind": "stdin"},
        request={"session": "training", "source_sha256": "dispatching"},
    )
    store.begin_dispatch(
        dispatching.execution_id,
        kernel_message_id="ambiguous-message",
        session_endpoint="endpoint",
        kernel_id="kernel-live",
        jupyter_session_id="jupyter-live",
    )
    durable = _create_running(
        store,
        "00000000-0000-4000-8000-000000000702",
        message_id="durable-message",
    )
    store.record_execution_evidence(
        durable.execution_id,
        reply_received=True,
        idle_received=True,
        reply_status="ok",
    )

    recovery_ids = store.reconcile_after_restart()

    ambiguous = store.get_execution(dispatching.execution_id)
    completed = store.get_execution(durable.execution_id)
    assert recovery_ids == []
    assert ambiguous.state is ExecutionState.UNKNOWN
    assert ambiguous.output_complete is False
    assert completed.state is ExecutionState.FINISHED
    assert completed.output_complete is True
    assert completed.completion_source is CompletionSource.DURABLE_EVIDENCE


def test_confirmed_restart_reconnects_without_replay_and_accepts_late_proof(
    paths,
    profile,
    store,
):
    running = _create_running(
        store,
        "00000000-0000-4000-8000-000000000703",
    )
    recovery_ids = store.reconcile_after_restart()
    transport = _RecoveryTransport(
        [
            _event(
                "iopub",
                "stream",
                "original-message",
                {"name": "stdout", "text": "after-reconnect\n"},
            ),
            _event(
                "shell",
                "execute_reply",
                "original-message",
                {"status": "ok", "execution_count": 1},
            ),
            _event(
                "iopub",
                "status",
                "original-message",
                {"execution_state": "idle"},
            ),
        ]
    )
    coordinator = ExecutionCoordinator(
        paths=paths,
        store_factory=store.view,
        transport_factory=lambda _session: transport,
    )

    assert recovery_ids == [running.execution_id]
    coordinator.recover(profile, running.execution_id)
    coordinator.wait_idle(timeout=2)

    recovered = store.get_execution(running.execution_id)
    output = store.list_output_events(running.execution_id)
    coordinator.close()
    assert recovered.state is ExecutionState.FINISHED
    assert recovered.output_complete is False
    assert recovered.reconnect_count == 1
    assert recovered.completion_source is CompletionSource.RECOVERY
    assert output[0]["text"] == "after-reconnect\n"
    assert transport.sent_message_types == ["kernel_info_request"]


def test_recovery_idle_boundary_without_terminal_proof_becomes_unknown(
    paths,
    profile,
    store,
):
    running = _create_running(
        store,
        "00000000-0000-4000-8000-000000000704",
    )
    store.reconcile_after_restart()
    transport = _RecoveryTransport(
        [
            _event(
                "shell",
                "kernel_info_reply",
                "kernel-info",
                {"status": "ok"},
            ),
            _event(
                "iopub",
                "status",
                "kernel-info",
                {"execution_state": "idle"},
            ),
        ]
    )
    coordinator = ExecutionCoordinator(
        paths=paths,
        store_factory=store.view,
        transport_factory=lambda _session: transport,
    )

    coordinator.recover(profile, running.execution_id)
    coordinator.wait_idle(timeout=2)

    recovered = store.get_execution(running.execution_id)
    coordinator.close()
    assert recovered.state is ExecutionState.UNKNOWN
    assert recovered.completion_source is CompletionSource.RECOVERY
    assert recovered.output_complete is False
    assert store.list_transitions(running.execution_id)[-1].reason == (
        "kernel_idle_without_terminal_proof"
    )
    assert transport.sent_message_types == ["kernel_info_request"]


def test_controller_start_reconciles_recovery_before_queued_work(
    paths,
    profile,
    store,
):
    running = _create_running(
        store,
        "00000000-0000-4000-8000-000000000705",
    )
    queued = store.create_execution(
        execution_id="00000000-0000-4000-8000-000000000706",
        session_name="training",
        source=b"pass",
        provenance={"kind": "stdin"},
        request={"session": "training", "source_sha256": "queued"},
    )
    transport = _RecoveryTransport(
        [
            _event(
                "shell",
                "kernel_info_reply",
                "kernel-info",
                {"status": "ok"},
            ),
            _event(
                "iopub",
                "status",
                "kernel-info",
                {"execution_state": "idle"},
            ),
        ]
    )
    store.close()
    server = ControllerServer(
        paths=paths,
        transport_factory=lambda _session: transport,
    )

    async def scenario():
        await server.start()
        try:
            server._coordinator.wait_idle(timeout=2)
        finally:
            await server.close()

    asyncio.run(scenario())
    store = DurableStore(paths=paths, profile=profile)

    recovered = store.get_execution(running.execution_id)
    assert recovered.state is ExecutionState.UNKNOWN
    assert recovered.completion_source is CompletionSource.RECOVERY
    # The fake refuses execution sends. Reaching queued work therefore proves
    # startup scheduled recovery first, then handled its worker failure.
    assert store.get_execution(queued.execution_id).state is ExecutionState.INTERRUPTED


def test_hard_controller_death_elects_one_replacement(paths):
    client = ControllerClient(paths=paths, startup_timeout=5)
    original = client.ensure_running()
    os.kill(original["pid"], signal.SIGKILL)
    deadline = time.monotonic() + 3
    while client._lifetime_lock_held() and time.monotonic() < deadline:
        time.sleep(0.01)
    clients = [ControllerClient(paths=paths, startup_timeout=5) for _ in range(8)]

    try:
        with ThreadPoolExecutor(max_workers=len(clients)) as pool:
            statuses = list(pool.map(lambda item: item.ensure_running(), clients))
        replacement_pids = {status["pid"] for status in statuses}
        assert len(replacement_pids) == 1
        assert original["pid"] not in replacement_pids
    finally:
        with contextlib.suppress(Exception):
            clients[0].stop(force=True)


def _iso_utc(delta_seconds: float) -> str:
    return (
        (datetime.now(UTC) + timedelta(seconds=delta_seconds))
        .isoformat()
        .replace("+00:00", "Z")
    )


def _set_token_expiry(store: DurableStore, delta_seconds: float) -> None:
    store.upsert_session(
        name="training",
        endpoint="endpoint",
        backend_url="https://runtime.example",
        runtime_token="secret",
        hardware="CPU",
        kernel_id="kernel-live",
        jupyter_session_id="jupyter-live",
        runtime_token_expires_at=_iso_utc(delta_seconds),
    )


def test_recovery_fails_fast_on_session_not_found_when_token_expired(
    paths,
    profile,
    store,
):
    _set_token_expiry(store, -60)
    running = _create_running(
        store,
        "00000000-0000-4000-8000-000000000711",
    )
    store.reconcile_after_restart()
    refresh_calls = 0
    transport_calls = 0

    def refresh_session(_profile, _name, _force):
        nonlocal refresh_calls
        refresh_calls += 1
        raise api_error(
            "SESSION_NOT_FOUND",
            "Session missing remotely",
            exit_code=ExitCode.NOT_FOUND,
            retryable=False,
            suggested_action="ensure_session",
        )

    def transport_factory(_session):
        nonlocal transport_calls
        transport_calls += 1
        raise AssertionError("transport_factory must not be called")

    coordinator = ExecutionCoordinator(
        paths=paths,
        store_factory=store.view,
        transport_factory=transport_factory,
        refresh_session=refresh_session,
        recovery_base_backoff_seconds=0.01,
        recovery_max_backoff_seconds=0.05,
        recovery_max_attempts=5,
    )
    try:
        coordinator.recover(profile, running.execution_id)
        coordinator.wait_idle(timeout=2)
    finally:
        coordinator.close()

    recovered = store.get_execution(running.execution_id)
    last_transition = store.list_transitions(running.execution_id)[-1]
    assert refresh_calls == 1
    assert transport_calls == 0
    assert recovered.state is ExecutionState.UNKNOWN
    assert recovered.completion_source is CompletionSource.RECOVERY
    assert store.session_has_active_work("training") is False
    assert last_transition.reason == "remote_session_gone_during_recovery"
    assert last_transition.evidence["error_code"] == "SESSION_NOT_FOUND"
    assert last_transition.evidence["retryable"] is False


def test_recovery_fails_fast_on_session_not_found_when_token_not_expired(
    paths,
    profile,
    store,
):
    # Within the 600s refresh margin, so refresh runs, while not yet expired.
    _set_token_expiry(store, 120)
    running = _create_running(
        store,
        "00000000-0000-4000-8000-000000000712",
    )
    store.reconcile_after_restart()
    refresh_calls = 0
    transport_calls = 0

    def refresh_session(_profile, _name, _force):
        nonlocal refresh_calls
        refresh_calls += 1
        raise api_error(
            "SESSION_NOT_FOUND",
            "Session missing remotely",
            exit_code=ExitCode.NOT_FOUND,
            retryable=False,
            suggested_action="ensure_session",
        )

    def transport_factory(_session):
        nonlocal transport_calls
        transport_calls += 1
        raise AssertionError("transport_factory must not be called")

    coordinator = ExecutionCoordinator(
        paths=paths,
        store_factory=store.view,
        transport_factory=transport_factory,
        refresh_session=refresh_session,
        recovery_base_backoff_seconds=0.01,
        recovery_max_backoff_seconds=0.05,
        recovery_max_attempts=5,
    )
    try:
        coordinator.recover(profile, running.execution_id)
        coordinator.wait_idle(timeout=2)
    finally:
        coordinator.close()

    recovered = store.get_execution(running.execution_id)
    last_transition = store.list_transitions(running.execution_id)[-1]
    assert refresh_calls == 1
    assert transport_calls == 0
    assert recovered.state is ExecutionState.UNKNOWN
    assert recovered.completion_source is CompletionSource.RECOVERY
    assert store.session_has_active_work("training") is False
    assert last_transition.reason == "remote_session_gone_during_recovery"
    assert last_transition.evidence["error_code"] == "SESSION_NOT_FOUND"


def test_recovery_fails_fast_on_raw_http_404_from_transport_factory(
    paths,
    profile,
    store,
):
    running = _create_running(
        store,
        "00000000-0000-4000-8000-000000000713",
    )
    store.reconcile_after_restart()
    transport_calls = 0

    def transport_factory(_session):
        nonlocal transport_calls
        transport_calls += 1
        response = requests.Response()
        response.status_code = 404
        raise requests.HTTPError("404 Not Found", response=response)

    coordinator = ExecutionCoordinator(
        paths=paths,
        store_factory=store.view,
        transport_factory=transport_factory,
        recovery_base_backoff_seconds=0.01,
        recovery_max_backoff_seconds=0.05,
        recovery_max_attempts=5,
    )
    try:
        coordinator.recover(profile, running.execution_id)
        coordinator.wait_idle(timeout=2)
    finally:
        coordinator.close()

    recovered = store.get_execution(running.execution_id)
    last_transition = store.list_transitions(running.execution_id)[-1]
    assert transport_calls == 1
    assert recovered.state is ExecutionState.UNKNOWN
    assert recovered.completion_source is CompletionSource.RECOVERY
    assert store.session_has_active_work("training") is False
    assert last_transition.reason == "remote_session_gone_during_recovery"
    assert last_transition.evidence["status_code"] == 404


def test_recovery_bounds_transient_errors_and_transitions_to_unknown(
    paths,
    profile,
    store,
):
    running = _create_running(
        store,
        "00000000-0000-4000-8000-000000000714",
    )
    store.reconcile_after_restart()
    transport_calls = 0

    def transport_factory(_session):
        nonlocal transport_calls
        transport_calls += 1
        raise RuntimeError("transient network hiccup")

    coordinator = ExecutionCoordinator(
        paths=paths,
        store_factory=store.view,
        transport_factory=transport_factory,
        recovery_base_backoff_seconds=0.01,
        recovery_max_backoff_seconds=0.02,
        recovery_max_attempts=3,
        recovery_max_seconds=5.0,
    )
    try:
        coordinator.recover(profile, running.execution_id)
        coordinator.wait_idle(timeout=2)
    finally:
        coordinator.close()

    recovered = store.get_execution(running.execution_id)
    last_transition = store.list_transitions(running.execution_id)[-1]
    assert transport_calls == 3
    assert recovered.state is ExecutionState.UNKNOWN
    assert recovered.completion_source is CompletionSource.RECOVERY
    assert store.session_has_active_work("training") is False
    assert last_transition.reason == "recovery_retry_exhausted"
    assert last_transition.evidence["attempts"] == 3
    assert last_transition.evidence["last_error_type"] == "RuntimeError"
    assert last_transition.evidence["last_status"] is None


def test_recovery_transient_refresh_error_with_unexpired_token_falls_through(
    paths,
    profile,
    store,
):
    # Within the 600s refresh margin, so refresh runs, while not yet expired.
    _set_token_expiry(store, 120)
    running = _create_running(
        store,
        "00000000-0000-4000-8000-000000000715",
    )
    store.reconcile_after_restart()
    refresh_calls = 0
    transport_calls = 0
    transport = _RecoveryTransport(
        [
            _event(
                "shell",
                "execute_reply",
                "original-message",
                {"status": "ok", "execution_count": 1},
            ),
            _event(
                "iopub",
                "status",
                "original-message",
                {"execution_state": "idle"},
            ),
        ]
    )

    def refresh_session(_profile, _name, _force):
        nonlocal refresh_calls
        refresh_calls += 1
        raise RuntimeError("transient refresh timeout")

    def transport_factory(_session):
        nonlocal transport_calls
        transport_calls += 1
        return transport

    coordinator = ExecutionCoordinator(
        paths=paths,
        store_factory=store.view,
        transport_factory=transport_factory,
        refresh_session=refresh_session,
        recovery_base_backoff_seconds=0.01,
        recovery_max_backoff_seconds=0.02,
        recovery_max_attempts=3,
    )
    try:
        coordinator.recover(profile, running.execution_id)
        coordinator.wait_idle(timeout=2)
    finally:
        coordinator.close()

    recovered = store.get_execution(running.execution_id)
    assert refresh_calls == 1
    assert transport_calls == 1
    assert recovered.state is ExecutionState.FINISHED
    assert recovered.completion_source is CompletionSource.RECOVERY
    assert transport.sent_message_types == ["kernel_info_request"]


class _FailingNextEventTransport(_RecoveryTransport):
    def __init__(self, error_factory):
        super().__init__([])
        self._error_factory = error_factory

    def next_event(self, timeout):
        raise self._error_factory()


@pytest.mark.parametrize(
    "error_factory",
    [
        lambda: TransportDisconnected("websocket closed after send"),
        lambda: RuntimeError("read failed after send"),
    ],
)
def test_recovery_bounds_next_event_errors_after_send_succeeds(
    paths,
    profile,
    store,
    error_factory,
):
    running = _create_running(
        store,
        str(uuid.uuid4()),
    )
    store.reconcile_after_restart()
    transports = []

    def transport_factory(_session):
        transport = _FailingNextEventTransport(error_factory)
        transports.append(transport)
        return transport

    coordinator = ExecutionCoordinator(
        paths=paths,
        store_factory=store.view,
        transport_factory=transport_factory,
        recovery_base_backoff_seconds=0.01,
        recovery_max_backoff_seconds=0.02,
        recovery_max_attempts=3,
        recovery_max_seconds=5.0,
    )
    try:
        coordinator.recover(profile, running.execution_id)
        coordinator.wait_idle(timeout=2)
    finally:
        coordinator.close()

    recovered = store.get_execution(running.execution_id)
    last_transition = store.list_transitions(running.execution_id)[-1]
    assert len(transports) == 3
    assert all(t.closed for t in transports)
    assert recovered.reconnect_count == 3
    assert recovered.state is ExecutionState.UNKNOWN
    assert recovered.completion_source is CompletionSource.RECOVERY
    assert store.session_has_active_work("training") is False
    assert last_transition.reason == "recovery_retry_exhausted"
    assert last_transition.evidence["attempts"] == 3


def test_recovery_fails_fast_on_wrapped_http_404(
    paths,
    profile,
    store,
):
    running = _create_running(
        store,
        "00000000-0000-4000-8000-000000000716",
    )
    store.reconcile_after_restart()
    transport_calls = 0

    def transport_factory(_session):
        nonlocal transport_calls
        transport_calls += 1
        response = requests.Response()
        response.status_code = 404
        http_error = requests.HTTPError("404 Not Found", response=response)
        raise RuntimeError("wrap") from http_error

    coordinator = ExecutionCoordinator(
        paths=paths,
        store_factory=store.view,
        transport_factory=transport_factory,
        recovery_base_backoff_seconds=0.01,
        recovery_max_backoff_seconds=0.05,
        recovery_max_attempts=5,
    )
    try:
        coordinator.recover(profile, running.execution_id)
        coordinator.wait_idle(timeout=2)
    finally:
        coordinator.close()

    recovered = store.get_execution(running.execution_id)
    last_transition = store.list_transitions(running.execution_id)[-1]
    assert transport_calls == 1
    assert recovered.state is ExecutionState.UNKNOWN
    assert recovered.completion_source is CompletionSource.RECOVERY
    assert store.session_has_active_work("training") is False
    assert last_transition.reason == "remote_session_gone_during_recovery"
    assert last_transition.evidence["status_code"] == 404


def test_recovery_fails_fast_when_auth_forced_refresh_raises_session_not_found(
    paths,
    profile,
    store,
):
    # Outside the refresh margin so proactive refresh does not trigger.
    _set_token_expiry(store, 3600)
    running = _create_running(
        store,
        "00000000-0000-4000-8000-000000000717",
    )
    store.reconcile_after_restart()
    refresh_forces = []
    transport_calls = 0

    def refresh_session(_profile, _name, force):
        refresh_forces.append(force)
        raise api_error(
            "SESSION_NOT_FOUND",
            "Session missing remotely",
            exit_code=ExitCode.NOT_FOUND,
            retryable=False,
            suggested_action="ensure_session",
        )

    def transport_factory(_session):
        nonlocal transport_calls
        transport_calls += 1
        response = requests.Response()
        response.status_code = 401
        raise requests.HTTPError("401 Unauthorized", response=response)

    coordinator = ExecutionCoordinator(
        paths=paths,
        store_factory=store.view,
        transport_factory=transport_factory,
        refresh_session=refresh_session,
        recovery_base_backoff_seconds=0.01,
        recovery_max_backoff_seconds=0.05,
        recovery_max_attempts=5,
    )
    try:
        coordinator.recover(profile, running.execution_id)
        coordinator.wait_idle(timeout=2)
    finally:
        coordinator.close()

    recovered = store.get_execution(running.execution_id)
    last_transition = store.list_transitions(running.execution_id)[-1]
    assert refresh_forces == [True]
    assert transport_calls == 1
    assert recovered.state is ExecutionState.UNKNOWN
    assert recovered.completion_source is CompletionSource.RECOVERY
    assert store.session_has_active_work("training") is False
    assert last_transition.reason == "remote_session_gone_during_recovery"
    assert last_transition.evidence["error_code"] == "SESSION_NOT_FOUND"


@pytest.mark.parametrize(
    ("code", "retryable"),
    [
        ("AUTHORIZATION_REQUIRED", False),
        ("SESSION_IDENTITY_CHANGED", True),
        ("STORAGE_FAILED", False),
    ],
)
def test_recovery_non_retryable_error_emits_accurate_reason(
    paths,
    profile,
    store,
    code,
    retryable,
):
    running = _create_running(
        store,
        str(uuid.uuid4()),
    )
    store.reconcile_after_restart()
    transport_calls = 0

    def transport_factory(_session):
        nonlocal transport_calls
        transport_calls += 1
        raise api_error(
            code,
            f"Terminal error: {code}",
            exit_code=ExitCode.CONFLICT,
            retryable=retryable,
            suggested_action="inspect",
        )

    coordinator = ExecutionCoordinator(
        paths=paths,
        store_factory=store.view,
        transport_factory=transport_factory,
        recovery_base_backoff_seconds=0.01,
        recovery_max_backoff_seconds=0.05,
        recovery_max_attempts=5,
    )
    try:
        coordinator.recover(profile, running.execution_id)
        coordinator.wait_idle(timeout=2)
    finally:
        coordinator.close()

    recovered = store.get_execution(running.execution_id)
    last_transition = store.list_transitions(running.execution_id)[-1]
    assert transport_calls == 1
    assert recovered.state is ExecutionState.UNKNOWN
    assert recovered.completion_source is CompletionSource.RECOVERY
    assert store.session_has_active_work("training") is False
    assert last_transition.reason == "non_retryable_recovery_error"
    assert last_transition.evidence["error_code"] == code


def test_recovery_bounds_transient_errors_by_recovery_max_seconds(
    paths,
    profile,
    store,
):
    running = _create_running(
        store,
        "00000000-0000-4000-8000-000000000718",
    )
    store.reconcile_after_restart()
    transport_calls = 0

    def transport_factory(_session):
        nonlocal transport_calls
        transport_calls += 1
        raise RuntimeError("transient network hiccup")

    coordinator = ExecutionCoordinator(
        paths=paths,
        store_factory=store.view,
        transport_factory=transport_factory,
        recovery_base_backoff_seconds=0.02,
        recovery_max_backoff_seconds=0.02,
        recovery_max_attempts=100,
        recovery_max_seconds=0.05,
    )
    try:
        coordinator.recover(profile, running.execution_id)
        coordinator.wait_idle(timeout=2)
    finally:
        coordinator.close()

    recovered = store.get_execution(running.execution_id)
    last_transition = store.list_transitions(running.execution_id)[-1]
    assert 1 <= transport_calls < 100
    assert recovered.state is ExecutionState.UNKNOWN
    assert recovered.completion_source is CompletionSource.RECOVERY
    assert store.session_has_active_work("training") is False
    assert last_transition.reason == "recovery_retry_exhausted"
    assert last_transition.evidence["elapsed_seconds"] >= 0.05


def test_ensure_transport_closes_transport_when_store_record_fails(
    paths,
    profile,
    store,
    monkeypatch,
):
    running = _create_running(
        store,
        "00000000-0000-4000-8000-000000000719",
    )
    store.reconcile_after_restart()
    transports = []

    def fail_record(*_args, **_kwargs):
        raise RuntimeError("sqlite busy during record")

    monkeypatch.setattr(DurableStore, "record_kernel_connection", fail_record)

    def transport_factory(_session):
        transport = _RecoveryTransport([])
        transports.append(transport)
        return transport

    coordinator = ExecutionCoordinator(
        paths=paths,
        store_factory=store.view,
        transport_factory=transport_factory,
        recovery_base_backoff_seconds=0.01,
        recovery_max_backoff_seconds=0.02,
        recovery_max_attempts=2,
        recovery_max_seconds=5.0,
    )
    try:
        coordinator.recover(profile, running.execution_id)
        coordinator.wait_idle(timeout=2)
        worker = coordinator._worker(profile, "training", create=False)
        assert worker is not None
        assert worker.transport is None
        assert worker.connection_id is None
    finally:
        coordinator.close()

    recovered = store.get_execution(running.execution_id)
    assert len(transports) == 2
    assert all(t.closed for t in transports)
    assert recovered.state is ExecutionState.UNKNOWN
    assert recovered.completion_source is CompletionSource.RECOVERY


@pytest.mark.parametrize(
    "kwargs",
    [
        {"recovery_base_backoff_seconds": 0},
        {"recovery_base_backoff_seconds": -0.1},
        {"recovery_base_backoff_seconds": float("nan")},
        {"recovery_base_backoff_seconds": float("inf")},
        {"recovery_base_backoff_seconds": True},
        {"recovery_base_backoff_seconds": 0.5, "recovery_max_backoff_seconds": 0.1},
        {"recovery_max_backoff_seconds": float("nan")},
        {"recovery_max_backoff_seconds": float("inf")},
        {"recovery_max_backoff_seconds": False},
        {"recovery_max_attempts": 0},
        {"recovery_max_attempts": -2},
        {"recovery_max_attempts": True},
        {"recovery_max_attempts": 1.5},
        {"recovery_max_seconds": 0},
        {"recovery_max_seconds": -1.0},
        {"recovery_max_seconds": float("nan")},
        {"recovery_max_seconds": float("inf")},
        {"recovery_max_seconds": True},
    ],
)
def test_invalid_recovery_knobs_rejected(paths, store, kwargs):
    with pytest.raises(ValueError):
        ExecutionCoordinator(
            paths=paths,
            store_factory=store.view,
            **kwargs,
        )
