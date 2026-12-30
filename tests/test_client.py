# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

import uuid
import json
import requests
from colab_cli.client import (Accelerator, ColabRequestError, ConnectionInfo, GetAssignmentResponse, Operation, Shape, Status, TooManyAssignmentsError, Variant)
import pytest
from unittest.mock import MagicMock
from colab_cli.client import Client, Prod, PostAssignmentResponse, Assignment


@pytest.fixture
def mock_session():
    return MagicMock()


@pytest.fixture
def client(mock_session):
    return Client(Prod(), mock_session)


def test_client_assign_new(client, mock_session):
    # Mock _get_assignment (GET)
    get_resp = MagicMock()
    get_resp.ok = True
    get_resp.text = ")]}'\n" + json.dumps(
        {"acc": "NONE", "nbh": "some_nbh", "token": "xsrf_token", "variant": "DEFAULT"}
    )

    # Mock _post_assignment (POST)
    post_resp = MagicMock()
    post_resp.ok = True
    post_resp.text = ")]}'\n" + json.dumps(
        {
            "accelerator": "NONE",
            "endpoint": "new_endpoint",
            "runtimeProxyInfo": {
                "token": "proxy_token",
                "tokenExpiresInSeconds": 3600,
                "url": "http://backend",
            },
            "variant": 0,
        }
    )

    mock_session.request.side_effect = [get_resp, post_resp]

    res = client.assign(uuid.uuid4())

    assert isinstance(res, PostAssignmentResponse)
    assert res.endpoint == "new_endpoint"
    assert res.runtime_proxy_info.token == "proxy_token"

    # Check POST request headers for XSRF token
    assert mock_session.request.call_count == 2
    last_call_args = mock_session.request.call_args_list[1]
    assert last_call_args.kwargs["headers"]["X-Goog-Colab-Token"] == "xsrf_token"


def test_client_unassign(client, mock_session):
    # Mock GET for XSRF token
    get_resp = MagicMock()
    get_resp.ok = True
    get_resp.text = ")]}'\n" + json.dumps({"token": "unassign_xsrf_token"})

    # Mock POST for unassign
    post_resp = MagicMock()
    post_resp.ok = True
    post_resp.text = ""  # 204 No Content typically

    mock_session.request.side_effect = [get_resp, post_resp]

    client.unassign("my_endpoint")

    assert mock_session.request.call_count == 2
    last_call_args = mock_session.request.call_args_list[1]
    assert (
        last_call_args.kwargs["headers"]["X-Goog-Colab-Token"] == "unassign_xsrf_token"
    )
    assert "unassign/my_endpoint" in last_call_args.args[1]


def test_client_assign_existing(client, mock_session):
    # Mock _get_assignment (GET) returning existing Assignment
    get_resp = MagicMock()
    get_resp.ok = True
    get_resp.text = ")]}'\n" + json.dumps(
        {
            "endpoint": "existing_endpoint",
            "runtimeProxyInfo": {
                "token": "existing_token",
                "tokenExpiresInSeconds": 3600,
                "url": "http://existing-backend",
            },
        }
    )

    mock_session.request.return_value = get_resp

    res = client.assign(uuid.uuid4())

    assert isinstance(res, Assignment)
    assert res.endpoint == "existing_endpoint"
    assert mock_session.request.call_count == 1


def test_client_list_assignments(client, mock_session):
    # Mock list_assignments (GET)
    resp = MagicMock()
    resp.ok = True
    resp.text = ")]}'\n" + json.dumps(
        {
            "assignments": [
                {
                    "accelerator": "NONE",
                    "endpoint": "e1",
                    "variant": 0,
                    "machineShape": 0,
                    "runtimeProxyInfo": {
                        "token": "t1",
                        "tokenExpiresInSeconds": 3600,
                        "url": "u1",
                    },
                }
            ]
        }
    )

    mock_session.request.return_value = resp

    # This should fail if list_assignments is not implemented
    res = client.list_assignments()

    assert len(res) == 1
    assert res[0].endpoint == "e1"
    assert "tun/m/assignments" in mock_session.request.call_args.args[1]


def test_client_keep_alive_assignment_handles_empty_response(client, mock_session):
    """The tunnel keep-alive ping returns an empty body. With no `schema=`,
    _issue_request must short-circuit and not attempt to parse it."""
    resp = MagicMock()
    resp.ok = True
    resp.text = ""
    mock_session.request.return_value = resp

    # Should NOT raise.
    result = client.keep_alive_assignment("m-s-test")
    assert result is None  # no schema, so no return value


def test_client_keep_alive_assignment_request_shape(client, mock_session):
    """Keep-alive is a Tunnel Frontend (TFE) HTTP ping, NOT the
    `colab.pa.googleapis.com` RuntimeService RPC.

    Background: the RuntimeService RPC requires the caller to be a
    serviceusage consumer of Colab's internal project (1014160490159), which
    no ordinary user account is. That path returned HTTP 403
    USER_PROJECT_DENIED for every external user (issue #14). The official
    Colab clients (and the colab-vscode extension) keep assignments alive via
    a TFE-intercepted GET that only needs the user's own Gaia bearer token:

        GET https://colab.research.google.com/tun/m/<endpoint>/keep-alive/
        X-Colab-Tunnel: Google

    TFE records LastActiveTime before forwarding, so the request keeps the VM
    from being idle-pruned. This test pins that wire format.
    """
    resp = MagicMock()
    resp.ok = True
    resp.text = ""
    mock_session.request.return_value = resp

    client.keep_alive_assignment("m-s-test-endpoint")

    assert mock_session.request.call_count == 1
    call = mock_session.request.call_args
    method, url = call.args[0], call.args[1]
    headers = call.kwargs["headers"]

    assert method == "GET"
    # TFE tunnel keep-alive path on the session backend host.
    assert url.endswith("/tun/m/m-s-test-endpoint/keep-alive/")
    assert "colab.research.google.com" in url
    # The request must be resolved through the Colab tunnel; without this
    # header the front-door rejects the request with HTTP 400.
    assert headers["X-Colab-Tunnel"] == "Google"
    # Must NOT hit the RuntimeService / pa.googleapis.com path anymore.
    assert "pa.googleapis.com" not in url
    assert "KeepAliveAssignment" not in url
    # No fire-and-forget JSON body; this is a plain GET.
    assert "json" not in call.kwargs
    # A short timeout is supplied so the daemon stays responsive on its cadence.
    assert call.kwargs.get("timeout") is not None


def test_client_keep_alive_assignment_treats_read_timeout_as_success(
    client, mock_session
):
    """TFE records activity as soon as the request arrives, then forwards to a
    VM that may not respond — so the request commonly read-times-out even
    though the keep-alive succeeded. A ReadTimeout must NOT propagate as an
    error (otherwise the daemon would log spurious keep_alive_error events)."""
    import requests

    mock_session.request.side_effect = requests.exceptions.ReadTimeout("timed out")

    # Should NOT raise.
    result = client.keep_alive_assignment("m-s-test-endpoint")
    assert result is None


def test_client_keep_alive_assignment_propagates_http_error(client, mock_session):
    """A genuine HTTP error (e.g. 404 for a deleted assignment) must still
    surface so the daemon can react (e.g. stop after consecutive 4xx)."""
    from colab_cli.client import ColabRequestError

    resp = MagicMock()
    resp.ok = False
    resp.status_code = 404
    resp.reason = "Not Found"
    resp.text = "gone"
    mock_session.request.return_value = resp

    with pytest.raises(ColabRequestError):
        client.keep_alive_assignment("m-s-test-endpoint")


def test_issue_request_logs_metadata_without_credentials(mock_session):
    canary = "CANARY-secret-value-123"
    logger = MagicMock()
    client = Client(Prod(), mock_session, logger=logger)
    response = MagicMock()
    response.ok = True
    response.status_code = 200
    response.reason = "OK"
    response.text = json.dumps({"refresh_token": canary})
    response.content = response.text.encode()
    response.headers = {"Set-Cookie": canary, "X-Request-Id": "request-1"}
    response.request.headers = {"Authorization": f"Bearer {canary}"}
    mock_session.request.return_value = response

    client._issue_request(
        f"https://colab.research.google.com/test?access_token={canary}",
        params={"token": canary},
    )

    rendered = "\n".join(
        " ".join(str(part) for part in call.args)
        for call in logger.debug.call_args_list
    )
    assert canary not in rendered
    assert "access_token=" not in rendered
    assert "Request Headers" not in rendered
    assert "Response Body" not in rendered
    assert "GET https://colab.research.google.com/test" in rendered
    assert "status=200" in rendered


def test_request_error_message_uses_query_free_endpoint(mock_session):
    from colab_cli.client import ColabRequestError

    canary = "CANARY-query-token"
    response = MagicMock()
    response.ok = False
    response.status_code = 403
    response.reason = "Forbidden"
    response.text = "sensitive response"
    response.content = response.text.encode()
    response.request = MagicMock()
    mock_session.request.return_value = response
    client = Client(Prod(), mock_session)

    with pytest.raises(ColabRequestError) as raised:
        client._issue_request(
            f"https://colab.research.google.com/test?access_token={canary}"
        )

    assert canary not in str(raised.value)
    assert "access_token=" not in str(raised.value)


def test_refresh_runtime_proxy_info_uses_token_endpoint(client, mock_session):
    resp = MagicMock()
    resp.ok = True
    resp.status_code = 200
    resp.reason = "OK"
    resp.text = ")]}'\n" + json.dumps(
        {
            "token": "fresh-proxy-token",
            "tokenExpiresInSeconds": 3600,
            "url": "https://8080-m-s-fresh.prod.colab.dev",
        }
    )
    resp.content = resp.text.encode()
    mock_session.request.return_value = resp

    info = client.refresh_runtime_proxy_info("m-s-fresh")

    assert info is not None
    assert info.token == "fresh-proxy-token"
    assert info.token_expires_in_seconds == 3600
    assert info.url == "https://8080-m-s-fresh.prod.colab.dev"
    call = mock_session.request.call_args
    assert call.args[0] == "GET"
    assert call.args[1].endswith("/tun/m/runtime-proxy-token")
    assert call.kwargs["params"]["endpoint"] == "m-s-fresh"
    assert call.kwargs["params"]["port"] == "8080"
    assert call.kwargs["headers"]["X-Colab-Tunnel"] == "Google"


def test_refresh_runtime_proxy_info_returns_none_on_404(client, mock_session):
    resp = MagicMock()
    resp.ok = False
    resp.status_code = 404
    resp.reason = "Not Found"
    resp.text = "gone"
    resp.content = b"gone"
    resp.request = MagicMock()
    mock_session.request.return_value = resp

    assert client.refresh_runtime_proxy_info("m-s-missing") is None
    assert mock_session.request.call_count == 1


def test_refresh_runtime_proxy_info_falls_back_to_list_assignments_when_url_missing(
    client, mock_session
):
    tok_resp = MagicMock()
    tok_resp.ok = True
    tok_resp.status_code = 200
    tok_resp.reason = "OK"
    tok_resp.text = ")]}'\n" + json.dumps(
        {
            "token": "partial-token",
            "tokenExpiresInSeconds": 3600,
        }
    )
    tok_resp.content = tok_resp.text.encode()

    list_resp = MagicMock()
    list_resp.ok = True
    list_resp.status_code = 200
    list_resp.reason = "OK"
    list_resp.text = ")]}'\n" + json.dumps(
        {
            "assignments": [
                {
                    "accelerator": "NONE",
                    "endpoint": "m-s-fallback",
                    "variant": 0,
                    "machineShape": 0,
                    "runtimeProxyInfo": {
                        "token": "listed-token",
                        "tokenExpiresInSeconds": 3599,
                        "url": "https://8080-m-s-fallback.prod.colab.dev",
                    },
                }
            ]
        }
    )
    list_resp.content = list_resp.text.encode()
    mock_session.request.side_effect = [tok_resp, list_resp]

    info = client.refresh_runtime_proxy_info("m-s-fallback")

    assert info is not None
    assert info.token == "partial-token"
    assert info.url == "https://8080-m-s-fallback.prod.colab.dev"
    assert info.token_expires_in_seconds == 3600


@pytest.mark.parametrize(
    "bad_endpoint",
    ["../assign?foo=1", "ep/bad", "ep?x=1", ""],
)
def test_client_rejects_unsafe_endpoints(client, mock_session, bad_endpoint):
    with pytest.raises(ValueError):
        client.unassign(bad_endpoint)
    with pytest.raises(ValueError):
        client.keep_alive_assignment(bad_endpoint)
    with pytest.raises(ValueError):
        client.refresh_runtime_proxy_info(bad_endpoint)

    mock_session.request.assert_not_called()


def test_request_timeout_override_and_explicit_precedence(
    client, mock_session, monkeypatch
):
    monkeypatch.setenv("COLAB_CLI_REQUEST_TIMEOUT", "300")
    mock_session.request.return_value.text = ""
    client._issue_request("https://colab.research.google.com/test")
    assert mock_session.request.call_args.kwargs["timeout"] == 300
    client._issue_request("https://colab.research.google.com/test", timeout=12)
    assert mock_session.request.call_args.kwargs["timeout"] == 12


def test_request_default_timeout_is_preserved(client, mock_session, monkeypatch):
    monkeypatch.delenv("COLAB_CLI_REQUEST_TIMEOUT", raising=False)
    mock_session.request.return_value.text = ""
    client._issue_request("https://colab.research.google.com/test")
    assert mock_session.request.call_args.kwargs["timeout"] == (15.0, 60.0)


def pending_assignment(token="initial"):
    return GetAssignmentResponse(acc="NONE", nbh="same", token=token, variant="DEFAULT")


def allocated_assignment():
    return Assignment(
        endpoint="recovered",
        runtimeProxyInfo={
            "token": "proxy",
            "tokenExpiresInSeconds": 3600,
            "url": "http://backend",
        },
    )


@pytest.mark.parametrize("status", [None, 502, 503, 504])
def test_assign_recovers_before_another_post(client, mocker, monkeypatch, status):
    monkeypatch.setenv("COLAB_CLI_ASSIGN_RETRIES", "3")
    monkeypatch.setenv("COLAB_CLI_RETRY_BACKOFF", "10")
    recovered = allocated_assignment()
    get = mocker.patch.object(
        client, "_get_assignment", side_effect=[pending_assignment(), recovered]
    )
    error = (
        requests.exceptions.ReadTimeout("allocation pending")
        if status is None
        else ColabRequestError(
            "transient", request=None, response=MagicMock(status_code=status)
        )
    )
    post = mocker.patch.object(client, "_post_assignment", side_effect=error)
    sleep = mocker.patch("time.sleep")
    notebook = uuid.uuid4()
    assert client.assign(notebook) is recovered
    assert get.call_count == 2
    assert all(call.args[0] == notebook for call in get.call_args_list)
    post.assert_called_once()
    sleep.assert_called_once_with(10)


def test_assign_refreshes_token_and_uses_bounded_backoff(client, mocker, monkeypatch):
    monkeypatch.setenv("COLAB_CLI_ASSIGN_RETRIES", "3")
    monkeypatch.setenv("COLAB_CLI_RETRY_BACKOFF", "10")
    mocker.patch.object(
        client,
        "_get_assignment",
        side_effect=[pending_assignment(str(i)) for i in range(4)],
    )
    post = mocker.patch.object(
        client,
        "_post_assignment",
        side_effect=requests.exceptions.ReadTimeout("pending"),
    )
    sleep = mocker.patch("time.sleep")
    notebook = uuid.uuid4()
    with pytest.raises(requests.exceptions.ReadTimeout):
        client.assign(notebook)
    assert [call.args[:2] for call in post.call_args_list] == [
        (notebook, str(i)) for i in range(4)
    ]
    assert [call.args[0] for call in sleep.call_args_list] == [10, 20, 40]


@pytest.mark.parametrize("status", [400, 401, 403])
def test_assign_does_not_retry_nontransient_errors(client, mocker, status):
    get = mocker.patch.object(
        client, "_get_assignment", return_value=pending_assignment()
    )
    post = mocker.patch.object(
        client,
        "_post_assignment",
        side_effect=ColabRequestError(
            "permanent", request=None, response=MagicMock(status_code=status)
        ),
    )
    sleep = mocker.patch("time.sleep")
    with pytest.raises(ColabRequestError):
        client.assign(uuid.uuid4())
    get.assert_called_once()
    post.assert_called_once()
    sleep.assert_not_called()


def test_assign_succeeds_after_recovery_refreshes_token(client, mocker, monkeypatch):
    monkeypatch.setenv("COLAB_CLI_ASSIGN_RETRIES", "1")
    monkeypatch.setenv("COLAB_CLI_RETRY_BACKOFF", "0")
    get = mocker.patch.object(
        client,
        "_get_assignment",
        side_effect=[pending_assignment("first"), pending_assignment("fresh")],
    )
    result = PostAssignmentResponse(
        accelerator="NONE",
        endpoint="new",
        variant=0,
        runtimeProxyInfo={
            "token": "proxy",
            "tokenExpiresInSeconds": 3600,
            "url": "http://backend",
        },
    )
    post = mocker.patch.object(
        client,
        "_post_assignment",
        side_effect=[requests.exceptions.ReadTimeout("pending"), result],
    )
    mocker.patch("time.sleep")
    notebook = uuid.uuid4()
    assert client.assign(notebook) is result
    assert get.call_count == 2
    assert [call.args[:2] for call in post.call_args_list] == [
        (notebook, "first"),
        (notebook, "fresh"),
    ]


def test_assign_retries_can_be_disabled(client, mocker, monkeypatch):
    monkeypatch.setenv("COLAB_CLI_ASSIGN_RETRIES", "0")
    get = mocker.patch.object(
        client, "_get_assignment", return_value=pending_assignment()
    )
    post = mocker.patch.object(
        client,
        "_post_assignment",
        side_effect=requests.exceptions.ReadTimeout("pending"),
    )
    sleep = mocker.patch("time.sleep")
    with pytest.raises(requests.exceptions.ReadTimeout):
        client.assign(uuid.uuid4())
    get.assert_called_once()
    post.assert_called_once()
    sleep.assert_not_called()


def test_client_assign_412_raises_too_many_assignments(client, mock_session):
    """A 412 on the POST /assign step should surface as
    TooManyAssignmentsError, not the raw ColabRequestError."""
    get_resp = MagicMock()
    get_resp.ok = True
    get_resp.text = ")]}'\n" + json.dumps(
        {"acc": "NONE", "nbh": "some_nbh", "token": "xsrf_token", "variant": "DEFAULT"}
    )

    post_resp = MagicMock()
    post_resp.ok = False
    post_resp.status_code = 412
    post_resp.reason = "Precondition Failed"
    post_resp.text = "Precondition Failed"

    mock_session.request.side_effect = [get_resp, post_resp]

    with pytest.raises(TooManyAssignmentsError):
        client.assign(uuid.uuid4())


def test_public_client_list_assignments(mock_session):
    public_client = Client(Prod(), mock_session, use_public_api=True)
    resp = MagicMock()
    resp.ok = True
    resp.text = json.dumps(
        {
            "runtimes": [
                {
                    "name": "runtimes/r1",
                    "connectionInfo": {
                        "expireTime": "2026-09-24T19:00:00Z",
                        "endpoint": "e1",
                        "url": "u1",
                        "token": "t1",
                    },
                    "runtimeSpec": {
                        "variant": "VARIANT_CPU",
                        "accelerator": "NONE",
                        "shape": "SHAPE_STANDARD",
                    },
                }
            ]
        }
    )

    mock_session.request.return_value = resp

    res = public_client.list_assignments()

    assert len(res) == 1
    assert res[0].endpoint == "e1"
    assert "/v1beta/runtimes" in mock_session.request.call_args.args[1]


@pytest.mark.parametrize("accelerator, expected", [(Accelerator.A100, True), (Accelerator.L4, False)])
def test_client_assign_high_ram_wire_shape(client, mock_session, accelerator, expected):
    get_resp = MagicMock()
    get_resp.ok = True
    get_resp.text = ")]}'\n" + json.dumps(
        {"acc": "NONE", "nbh": "some_nbh", "token": "xsrf_token", "variant": "DEFAULT"}
    )
    post_resp = MagicMock()
    post_resp.ok = True
    post_resp.text = ")]}'\n" + json.dumps(
        {
            "accelerator": accelerator.value,
            "endpoint": "new_endpoint",
            "runtimeProxyInfo": {
                "token": "proxy_token",
                "tokenExpiresInSeconds": 3600,
                "url": "http://backend",
            },
            "variant": 1,
        }
    )
    mock_session.request.side_effect = [get_resp, post_resp]

    client.assign(
        uuid.uuid4(),
        variant=Variant.GPU,
        accelerator=accelerator,
        shape=Shape.HIGH_RAM,
    )

    get_url = mock_session.request.call_args_list[0].args[1]
    post_url = mock_session.request.call_args_list[1].args[1]
    for url in (get_url, post_url):
        if expected:
            assert "shape=hm" in url
        else:
            assert "shape=" not in url


@pytest.mark.parametrize("shape", [None, Shape.STANDARD])
def test_client_assign_url_omits_shape_for_standard(client, mock_session, shape):
    get_resp = MagicMock()
    get_resp.ok = True
    get_resp.text = ")]}'\n" + json.dumps(
        {"acc": "NONE", "nbh": "some_nbh", "token": "xsrf_token", "variant": "DEFAULT"}
    )
    post_resp = MagicMock()
    post_resp.ok = True
    post_resp.text = ")]}'\n" + json.dumps(
        {
            "accelerator": "NONE",
            "endpoint": "new_endpoint",
            "runtimeProxyInfo": {
                "token": "proxy_token",
                "tokenExpiresInSeconds": 3600,
                "url": "http://backend",
            },
            "variant": 0,
        }
    )
    mock_session.request.side_effect = [get_resp, post_resp]

    client.assign(uuid.uuid4(), shape=shape)

    get_url = mock_session.request.call_args_list[0].args[1]
    assert "shape=" not in get_url
    post_url = mock_session.request.call_args_list[1].args[1]
    assert "shape=" not in post_url


def test_public_models_connection_info_and_operation():
    info = ConnectionInfo(
        expireTime="2026-09-24T19:00:00Z", url="https://u1", token="t1"
    )
    assert info.endpoint is None

    op = Operation(
        name="operations/op1",
        done=True,
        error=Status(
            code=9, message="quota exceeded", details=[{"reason": "NO_RUNTIMES"}]
        ),
    )
    assert op.name == "operations/op1"
    assert op.done is True
    assert op.error.code == 9
    assert op.error.details[0]["reason"] == "NO_RUNTIMES"


def test_check_api_access_caches_results(tmp_path, mock_session):
    from colab_cli.state import SettingsStore

    store = SettingsStore(str(tmp_path / "settings.json"))
    c = Client(Prod(), mock_session, settings_store=store)

    pub_resp = MagicMock(ok=False, status_code=403, reason="Forbidden", text="denied")
    tun_resp = MagicMock(ok=True, text=")]}'\n" + json.dumps({"assignments": []}))
    mock_session.request.side_effect = [pub_resp, tun_resp]

    pub_ok, tun_ok = c.check_api_access()

    assert pub_ok is False
    assert tun_ok is True
    saved = store.load()
    assert saved.public_api_supported is False
    assert saved.tunnel_api_supported is True


def test_issue_request_auth_error_uses_cached_support_for_hint(tmp_path, mock_session):
    from colab_cli.state import Settings, SettingsStore

    store = SettingsStore(str(tmp_path / "settings.json"))
    store.save(Settings(public_api_supported=True, tunnel_api_supported=True))
    c = Client(Prod(), mock_session, settings_store=store)

    resp = MagicMock(ok=False, status_code=403, reason="Forbidden", text="denied")
    mock_session.request.return_value = resp

    with pytest.raises(ColabRequestError) as exc:
        c._issue_request("https://colaboratory.googleapis.com/v1beta/runtimes")

    assert "--no-public-api" in str(exc.value)
    assert store.load().public_api_supported is False

    store.save(Settings(public_api_supported=True, tunnel_api_supported=True))
    with pytest.raises(ColabRequestError) as exc2:
        c._issue_request("https://colab.research.google.com/tun/m/assignments")

    assert "--public-api" in str(exc2.value)
    assert store.load().tunnel_api_supported is False


def test_acquisition_disables_nested_environment_retries(client, mocker, monkeypatch):
    monkeypatch.setenv("COLAB_CLI_ASSIGN_RETRIES", "3")
    mocker.patch.object(client, "_get_assignment", return_value=pending_assignment())
    post = mocker.patch.object(client, "_post_assignment", side_effect=requests.exceptions.ReadTimeout())
    mocker.patch("time.sleep")
    with pytest.raises(requests.exceptions.ReadTimeout):
        client.assign(uuid.uuid4(), retry=False)
    post.assert_called_once()


def test_requests_supports_socks5_proxy_adapter():
    adapter = requests.adapters.HTTPAdapter()
    manager = adapter.proxy_manager_for("socks5://127.0.0.1:1080")
    assert manager is not None
