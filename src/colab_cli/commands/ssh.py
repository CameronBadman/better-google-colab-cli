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

"""Connect to a Colab runtime through ssh.

Modes:

* ``colab ssh``                    use your only active session (or auto-create
                                   one) and open an interactive shell in
                                   ``/content``.
* ``colab ssh -s SESSION``         same, targeting SESSION explicitly.
* ``colab ssh --proxy-mode -s S``  act as an OpenSSH ProxyCommand-compatible
                                   WebSocket-stdio bridge for ``~/.ssh/config``.
* ``colab ssh [-s S] -- CMD``      run CMD in ``/content`` on an existing
                                   session and exit with its status.

Every ``colab ssh`` flag also works in ``--proxy-mode``: with ``-s NAME`` the
session is created if it does not exist (so a config host works on first
connect), ``--gpu/--tpu`` pick the accelerator for that auto-created runtime,
and ``--rm`` stops the runtime when you disconnect.

``--identity/-i`` overrides the default key order (``~/.ssh/id_ed25519`` ->
``id_ecdsa``); it accepts either a public key (``.pub``) or a private key path,
reading the ``.pub`` file directly when present and falling back to
``ssh-keygen -y -f`` to populate the ``X-Colab-Ssh-Pubkey`` header. RSA keys are
rejected by the server, so ``id_rsa`` is not auto-selected.
"""

import contextlib
import json
import io
import re
from collections.abc import Sequence
from typing import BinaryIO
import os
from pathlib import Path
import shlex
import shutil
import signal
import subprocess
import sys
import threading
from collections.abc import Callable
from urllib.parse import urlparse
import uuid

from colab_cli.auth import AuthProvider
from colab_cli.client import COLAB_CLIENT_AGENT_HEADER, COLAB_TUNNEL_HEADER
from colab_cli.commands import execution
from colab_cli.state import SessionState
import typer
from typing import Annotated
import websocket

_SSH_PATH = "/colab/ssh"
# ssh-rsa keys are rejected server-side, so they are not auto-selected.
_KEY_TYPES = ["id_ed25519.pub", "id_ecdsa.pub"]
_PUBKEY_HEADER = "X-Colab-Ssh-Pubkey"
_SSH_HOST = "root@colab-runtime"
# Colab's standard working directory; land here instead of root's home.
_DEFAULT_REMOTE_DIR = "/content"
_DEFAULT_SSH_MODE = "proxy"
_CMD_SSH_MODE = "cmd"
_SSH_MODES = ("interactive", _DEFAULT_SSH_MODE, _CMD_SSH_MODE)
_MAX_SSH_SESSIONS = 5


SSH_PROXY_TOKEN_HEADER = "X-Colab-Runtime-Proxy-Token"  # noqa: S105
SSH_PUBKEY_HEADER = "X-Colab-Ssh-Pubkey"

ALLOWED_SSH_KEY_TYPES: frozenset[str] = frozenset(
    {
        "ssh-ed25519",
        "ecdsa-sha2-nistp256",
        "ecdsa-sha2-nistp384",
        "ecdsa-sha2-nistp521",
        "sk-ssh-ed25519@openssh.com",
        "sk-ecdsa-sha2-nistp256@openssh.com",
    }
)
DEFAULT_PUBKEY_CANDIDATES: tuple[str, ...] = (
    "~/.ssh/id_ed25519.pub",
    "~/.ssh/id_ecdsa.pub",
)
_BASE64_KEY_RE = re.compile(r"[A-Za-z0-9+/=]+")
_PROXY_READ_CHUNK = 65536


class SshKeyError(ValueError):
    """Raised when no valid, supported SSH public key can be resolved."""


def _redact_token(message: str, token: str) -> str:
    if token:
        return message.replace(token, "<redacted>")
    return message


def validate_ssh_public_key(pubkey_text: str) -> str:
    """Validate an OpenSSH public key line and return ``"<type> <base64>"``.

    Rejects RSA keys (``ssh-rsa``), empty inputs, multiline/header-injection
    payloads, and unsupported key algorithms.
    """
    stripped = pubkey_text.strip()
    if not stripped:
        raise SshKeyError("SSH public key is empty.")
    if "\n" in stripped or "\r" in stripped:
        raise SshKeyError("SSH public key must be a single line.")

    parts = stripped.split()
    if len(parts) < 2:
        raise SshKeyError("Malformed SSH public key (expected '<type> <key>').")

    key_type, key_blob = parts[0], parts[1]
    if key_type == "ssh-rsa" or key_type.startswith("rsa-"):
        raise SshKeyError(
            "RSA SSH keys (ssh-rsa) are not supported by Colab SSH. "
            "Use an ed25519 or ecdsa key (e.g. `ssh-keygen -t ed25519`)."
        )
    if key_type not in ALLOWED_SSH_KEY_TYPES:
        raise SshKeyError(
            f"Unsupported SSH public key type '{key_type}'. "
            "Supported types: ssh-ed25519, ecdsa-sha2-nistp256/384/521."
        )
    if not _BASE64_KEY_RE.fullmatch(key_blob):
        raise SshKeyError("SSH public key data contains invalid characters.")

    return f"{key_type} {key_blob}"


def resolve_ssh_key(
    identity_file: str | None = None,
) -> tuple[str, str | None]:
    """Discover or derive a validated SSH public key and optional private key path.

    Returns ``(public_key, private_key_path)``.
    """
    if identity_file is not None:
        expanded = os.path.expanduser(identity_file)
        if not os.path.isfile(expanded):
            raise SshKeyError(f"SSH key file not found: {identity_file}")
        if expanded.endswith(".pub"):
            with open(expanded, encoding="utf-8") as handle:
                pubkey = validate_ssh_public_key(handle.read())
            candidate_priv = expanded[:-4]
            priv_path = candidate_priv if os.path.isfile(candidate_priv) else None
            return pubkey, priv_path

        try:
            proc = subprocess.run(  # noqa: S603
                ["ssh-keygen", "-y", "-f", expanded],  # noqa: S607
                capture_output=True,
                text=True,
                check=False,
            )
        except FileNotFoundError as exc:
            raise SshKeyError(
                "ssh-keygen is required to derive a public key from a private key."
            ) from exc
        if proc.returncode != 0:
            detail = proc.stderr.strip() or "ssh-keygen exited with an error"
            raise SshKeyError(
                f"Failed to derive public key from '{identity_file}': {detail}"
            )
        pubkey = validate_ssh_public_key(proc.stdout)
        return pubkey, expanded

    for candidate in DEFAULT_PUBKEY_CANDIDATES:
        expanded = os.path.expanduser(candidate)
        if os.path.isfile(expanded):
            with open(expanded, encoding="utf-8") as handle:
                pubkey = validate_ssh_public_key(handle.read())
            candidate_priv = expanded[:-4]
            priv_path = candidate_priv if os.path.isfile(candidate_priv) else None
            return pubkey, priv_path

    raise SshKeyError(
        "No supported SSH public key found (~/.ssh/id_ed25519.pub or "
        "~/.ssh/id_ecdsa.pub). Generate one with `ssh-keygen -t ed25519` "
        "or pass `-i <key_path>`."
    )


def build_ssh_ws_url(proxy_url: str) -> str:
    """Build the ``ws(s)://<host>/colab/ssh`` URL without any credentials."""
    parsed = urlparse(proxy_url)
    if parsed.scheme in {"https", "wss"}:
        ws_scheme = "wss"
    elif parsed.scheme in {"http", "ws"}:
        ws_scheme = "ws"
    else:
        raise ValueError(f"Unsupported runtime proxy URL scheme: {parsed.scheme!r}")
    if not parsed.netloc:
        raise ValueError("Runtime proxy URL is missing a host.")
    base_path = parsed.path.rstrip("/")
    return f"{ws_scheme}://{parsed.netloc}{base_path}{_SSH_PATH}"


def build_ssh_ws_headers(proxy_token: str, public_key: str) -> dict[str, str]:
    """Build the authenticated headers required by Colab's ``/colab/ssh`` endpoint."""
    return {
        COLAB_TUNNEL_HEADER["key"]: COLAB_TUNNEL_HEADER["value"],
        SSH_PROXY_TOKEN_HEADER: proxy_token,
        COLAB_CLIENT_AGENT_HEADER["key"]: COLAB_CLIENT_AGENT_HEADER["value"],
        SSH_PUBKEY_HEADER: public_key.strip(),
    }


def _stream_fileno(stream: BinaryIO) -> int | None:
    try:
        return stream.fileno()
    except (AttributeError, OSError, io.UnsupportedOperation):
        return None


def _read_chunk(stream: BinaryIO, fd: int | None) -> bytes:
    if fd is not None:
        return os.read(fd, _PROXY_READ_CHUNK)
    data = stream.read(_PROXY_READ_CHUNK)
    return data if isinstance(data, bytes) else bytes(data)


def run_ssh_proxy(
    proxy_url: str,
    proxy_token: str,
    public_key: str,
    *,
    stdin: BinaryIO | None = None,
    stdout: BinaryIO | None = None,
    connect_timeout: float = 15.0,
) -> int:
    """Bridge raw SSH bytes between stdio and the ``/colab/ssh`` WebSocket.

    Never writes diagnostics to stdout and never exposes ``proxy_token`` in
    stderr messages.
    """
    in_stream: BinaryIO = stdin if stdin is not None else sys.stdin.buffer
    out_stream: BinaryIO = stdout if stdout is not None else sys.stdout.buffer

    try:
        ws_url = build_ssh_ws_url(proxy_url)
        headers = build_ssh_ws_headers(proxy_token, public_key)
        ws = websocket.create_connection(
            ws_url,
            header=headers,
            suppress_origin=True,
            timeout=connect_timeout,
        )
    except Exception as exc:
        safe_msg = _redact_token(str(exc), proxy_token)
        typer.echo(
            f"[colab] Failed to connect to Colab SSH endpoint: {safe_msg}",
            err=True,
        )
        return 1

    stop_event = threading.Event()
    stdin_eof = threading.Event()
    stdin_fd = _stream_fileno(in_stream)

    def _stdin_to_ws() -> None:
        try:
            while not stop_event.is_set():
                chunk = _read_chunk(in_stream, stdin_fd)
                if not chunk:
                    stdin_eof.set()
                    break
                ws.send_binary(chunk)
        except Exception:
            stdin_eof.set()

    stdin_thread = threading.Thread(target=_stdin_to_ws, daemon=True)
    stdin_thread.start()

    exit_code = 0
    try:
        if hasattr(ws, "settimeout"):
            ws.settimeout(0.5)
        while not stop_event.is_set():
            try:
                frame = ws.recv()
            except (websocket.WebSocketTimeoutException, TimeoutError):
                if stdin_eof.is_set():
                    break
                continue
            except websocket.WebSocketConnectionClosedException:
                break
            except Exception as exc:
                if not stop_event.is_set():
                    safe_msg = _redact_token(str(exc), proxy_token)
                    typer.echo(
                        f"[colab] SSH WebSocket error: {safe_msg}",
                        err=True,
                    )
                    exit_code = 1
                break

            if not frame:
                break
            payload = frame.encode("utf-8") if isinstance(frame, str) else bytes(frame)
            try:
                out_stream.write(payload)
                out_stream.flush()
            except BrokenPipeError:
                break
    finally:
        # For in-memory test streams (no OS fd), let the stdin pump finish
        # sending buffered bytes before closing the socket.
        if stdin_fd is None:
            stdin_thread.join(timeout=1.0)
        stop_event.set()
        with contextlib.suppress(Exception):
            ws.close()

    return exit_code


def build_ssh_command(
    *,
    proxy_command: str,
    identity_file: str | None = None,
    remote_command: Sequence[str] | None = None,
    extra_ssh_args: Sequence[str] = (),
    remote_user: str = "root",
    host_alias: str = "colab",
    workdir: str = "/content",
) -> list[str]:
    """Build the local OpenSSH invocation for interactive, one-shot, or tunnel modes."""
    cmd: list[str] = [
        "ssh",
        "-o",
        "ControlMaster=no",
        "-o",
        "ControlPath=none",
        "-o",
        "StrictHostKeyChecking=no",
        "-o",
        "UserKnownHostsFile=/dev/null",
        "-o",
        "LogLevel=ERROR",
        "-o",
        f"ProxyCommand={proxy_command}",
    ]
    if identity_file:
        cmd.extend(["-i", identity_file, "-o", "IdentitiesOnly=yes"])
    cmd.extend(extra_ssh_args)
    cmd.append(f"{remote_user}@{host_alias}")
    if remote_command:
        quoted_dir = shlex.quote(workdir)
        command_expr = (
            remote_command[0]
            if len(remote_command) == 1
            else shlex.join(remote_command)
        )
        cmd.append(f"cd {quoted_dir} 2>/dev/null || true; {command_expr}")
    return cmd


def _pubkey_from_identity(identity: str) -> str:
    """Derives the public key from a private key via ``ssh-keygen -y -f``.

    Args:
      identity: Path to the private key (``~`` is expanded).

    Returns:
      The public key text.

    Raises:
      typer.Exit: If the file is missing, ssh-keygen fails, or it yields no key
        (exit code 2).
    """
    identity = os.path.expanduser(identity)
    if not os.path.exists(identity):
        typer.echo(f"[colab] --identity {identity}: file not found.", err=True)
        raise typer.Exit(code=2)
    try:
        res = subprocess.run(  # noqa: S603
            ["ssh-keygen", "-y", "-f", identity],  # noqa: S607
            check=True,
            capture_output=True,
            text=True,
        )
    except (subprocess.CalledProcessError, FileNotFoundError) as e:
        typer.echo(
            f"[colab] failed to derive public key from {identity}: {e}",
            err=True,
        )
        raise typer.Exit(code=2) from None
    pubkey = res.stdout.strip()
    if not pubkey:
        typer.echo(f"[colab] ssh-keygen produced no key for {identity}.", err=True)
        raise typer.Exit(code=2)
    return pubkey


def _resolve_pubkey(identity: str | None) -> str:
    """Returns the public key for the ``X-Colab-Ssh-Pubkey`` header.

    With ``identity``, reads the matching ``.pub`` file directly if present
    (whether ``identity`` was passed with or without ``.pub``), falling back to
    deriving it from the private key via ``_pubkey_from_identity``; otherwise
    scans ``~/.ssh`` for the first existing ``id_<type>.pub`` in preference
    order.

    Args:
      identity: Path to a public or private key, or None to scan ``~/.ssh``.

    Returns:
      The public key text to send verbatim in the header.

    Raises:
      typer.Exit: If no usable key is found (exit code 2).
    """
    if identity:
        expanded = Path(os.path.expanduser(identity))
        if expanded.suffix == ".pub":
            pub_path = expanded
            priv_path = expanded.with_suffix("")
        else:
            priv_path = expanded
            pub_path = Path(f"{expanded}.pub")
        if pub_path.exists() and (pubkey := pub_path.read_text().strip()):
            return pubkey
        target = str(priv_path) if priv_path.exists() else identity
        return _pubkey_from_identity(target)

    ssh_dir = Path(os.path.expanduser("~/.ssh"))
    for name in _KEY_TYPES:
        candidate = ssh_dir / name
        if candidate.exists():
            return candidate.read_text().strip()
    typer.echo(
        "[colab] no SSH public key found in ~/.ssh/. Run "
        "`ssh-keygen -t ed25519` to generate one, or pass --identity.",
        err=True,
    )
    raise typer.Exit(code=2)


def _resolve_session(name: str | None) -> SessionState:
    """Resolves the named session, or exits with an actionable message.

    Args:
      name: The session name, or None to use the single active session.

    Returns:
      The resolved ``SessionState``.

    Raises:
      typer.Exit: If the session cannot be resolved (exit code 2).
    """
    from colab_cli.common import state

    resolved = state.resolve_session(name)
    s = state.get_session(resolved, ignore_missing_session=True)
    if not s:
        typer.echo(
            f"[colab] session '{resolved}' not found. "
            "Run `colab sessions` to list active sessions.",
            err=True,
        )
        raise typer.Exit(code=2)
    return s


def _session_exists(name: str) -> bool:
    """True if a session with this exact name is in the local store."""
    from colab_cli.common import state

    return state.store.get(name) is not None


def _has_local_sessions() -> bool:
    """True if the local store has any session.

    Gates bare ``colab ssh`` auto-create: we create only when there are zero
    sessions, matching ``state.resolve_session`` (which errors on an empty
    store).
    """
    from colab_cli.common import state

    return bool(state.store.list())


def _auto_create_session(
    gpu: str | None,
    tpu: str | None,
    name: str | None = None,
    *,
    high_mem: bool = False,
) -> SessionState:
    """Creates a runtime via ``colab new`` and returns its session.

    Reuses ``colab new``'s creation path verbatim so the two commands cannot drift.

    Args:
      gpu: GPU accelerator to request, or None for CPU.
      tpu: TPU accelerator to request, or None for CPU.
      name: Session name to pin; a random one is generated when omitted.

    Returns:
      The newly created ``SessionState``.
    """
    from colab_cli.commands import session as session_cmd

    name = name or uuid.uuid4().hex[:6]
    typer.echo(f"[colab] Creating runtime '{name}'...")
    session_cmd.new(session=name, gpu=gpu, tpu=tpu, high_mem=high_mem)
    return _resolve_session(name)


def _stop_session(name: str) -> None:
    """Best-effort ``colab stop`` for a session (used by ``--rm``)."""
    from colab_cli.commands import session as session_cmd

    try:
        session_cmd.stop(session=name)
    except typer.Exit:
        raise
    except Exception as e:  # Cleanup must not mask the shell's own exit.
        typer.echo(f"[colab] --rm: failed to stop '{name}': {e}", err=True)


def _build_ws_url(session: SessionState, mode: str = _DEFAULT_SSH_MODE) -> str:
    """Builds the WebSocket URL for the session's SSH endpoint."""
    if mode not in _SSH_MODES:
        mode = _DEFAULT_SSH_MODE
    parsed = urlparse(session.url)
    scheme = "wss" if parsed.scheme == "https" else "ws"
    return (
        f"{scheme}://{parsed.netloc}{_SSH_PATH}"
        f"?colab-runtime-proxy-token={session.token}"
        f"&colab-client-agent={COLAB_CLIENT_AGENT_HEADER['value']}"
        f"&colab-client-agent=ssh-mode-{mode}"
    )


def _session_limit(body: bytes) -> int | None:
    """Returns the session limit from a 429 body, or None if there is none.

    Args:
      body: The raw HTTP 429 response body.

    Returns:
      The limit when the body is the server's ``already-active-session``
      error with an integer limit from 1 to ``_MAX_SSH_SESSIONS``; otherwise
      None.
    """
    try:
        data = json.loads(body.decode("utf-8", errors="replace"))
    except (ValueError, RecursionError):
        return None
    if not isinstance(data, dict):
        return None
    if data.get("error") != "already-active-session":
        return None
    limit = data.get("limit")
    if isinstance(limit, bool) or not isinstance(limit, int):
        return None
    if not 1 <= limit <= _MAX_SSH_SESSIONS:
        return None
    return limit


def _explain_handshake_failure(status: int | None, body: bytes) -> str:
    """Maps an upgrade-handshake status/body to an actionable message.

    Args:
      status: The HTTP status of the failed upgrade, or None if there was no
        HTTP status (e.g. a network error).
      body: The raw response body, used to refine the 400 and 429 messages.

    Returns:
      A human-readable, actionable error message.
    """
    snippet = body.decode("utf-8", errors="replace").strip()[:200]
    match status:
        case 400 if "missing pubkey" in snippet:
            message = (
                "Server rejected request: missing pubkey header. This is "
                "likely a CLI bug; please file a colab-cli issue."
            )
        case 400 if "unsupported key type" in snippet:
            message = (
                "Server rejected pubkey: unsupported key type. Accepted "
                "key types: ssh-ed25519, ecdsa-sha2-nistp{256,384,521}. RSA "
                "keys (ssh-rsa) are NOT accepted. Generate an Ed25519 key "
                "with `ssh-keygen -t ed25519` and re-run (optionally with "
                "--identity)."
            )
        case 400:
            message = (
                f"Server rejected pubkey (HTTP 400): {snippet}. "
                "Re-check your key with `ssh-keygen -y -f <key>`."
            )
        case 401:
            message = (
                "Authentication failed (HTTP 401): the runtime-proxy token "
                "is invalid. The session may have expired - try `colab new`."
            )
        case 403:
            message = (
                "Forbidden (HTTP 403): the server refused this request; the "
                "runtime-proxy token may lack permission for this action. (A "
                "runtime without SSH enabled returns 404, not 403.)"
            )
        case 404:
            message = (
                "Endpoint not found (HTTP 404): this runtime does not expose "
                "the /colab/ssh endpoint. SSH is enabled at runtime creation, "
                "so an older or non-SSH runtime will not have it - run "
                "`colab new` for a fresh runtime with SSH."
            )
        case 429 if (limit := _session_limit(body)) is not None:
            message = (
                f"SSH session limit reached (HTTP 429): {limit} of {limit} "
                "SSH sessions in use on this runtime. Close another "
                "`colab ssh` or IDE connection to it and retry. If the "
                "previous client died, retry with `--force`. The limit "
                "depends on your Colab plan."
            )
        case 429:
            message = (
                "Already-active SSH session (HTTP 429): another `colab ssh` "
                "is connected to this runtime. Disconnect it and retry. "
                "If the previous client died, retry with `--force`."
            )
        case 502:
            message = (
                "Bad gateway (HTTP 502): the runtime's local sshd is "
                "unreachable. The runtime may be unhealthy; try `colab "
                "status`, then `colab stop` + `colab new`."
            )
        case None:
            message = (
                "WebSocket upgrade failed without an HTTP status: "
                f"{snippet}. Check your network."
            )
        case _:
            message = f"WebSocket upgrade rejected (HTTP {status}): {snippet}"
    return message


def _connect_websocket(url: str, pubkey: str) -> websocket.WebSocket:
    """Opens the WebSocket, mapping handshake failures to messages.

    Args:
      url: The ``wss://.../colab/ssh`` URL to connect to.
      pubkey: Public key to send in the ``X-Colab-Ssh-Pubkey`` header.

    Returns:
      A connected ``websocket.WebSocket``.

    Raises:
      typer.Exit: On any handshake or connection failure (exit code 1), after
        printing an actionable message.
    """
    ws = websocket.WebSocket()
    agent = COLAB_CLIENT_AGENT_HEADER
    if "\r" in pubkey or "\n" in pubkey:
        raise SshKeyError("SSH public key must be a single line.")
    header = [f"{_PUBKEY_HEADER}: {pubkey}", f"{agent['key']}: {agent['value']}"]
    try:
        # The runtime rejects an upgrade that carries an Origin header with 403,
        # treating it as a cross-origin browser request. A CLI is not a browser,
        # so the header must not be sent at all.
        ws.connect(url, header=header, suppress_origin=True)
        return ws
    except websocket.WebSocketBadStatusException as e:
        status = getattr(e, "status_code", None)
        body = getattr(e, "resp_body", b"") or b""
        if isinstance(body, str):
            body = body.encode("utf-8", errors="replace")
        msg = _explain_handshake_failure(status, body)
        typer.echo(f"[colab] {msg}", err=True)
        raise typer.Exit(code=1) from None
    except (
        websocket.WebSocketAddressException,
        websocket.WebSocketTimeoutException,
        ConnectionRefusedError,
        OSError,
    ) as e:
        typer.echo(
            f"[colab] WebSocket connection failed: {type(e).__name__}. Check your network "
            "and that the runtime is healthy (`colab status`).",
            err=True,
        )
        raise typer.Exit(code=1) from None


def _close_quietly(ws: websocket.WebSocket) -> None:
    """Closes a WebSocket, ignoring any error (best-effort teardown)."""
    with contextlib.suppress(Exception):
        ws.close()


def _killStaleSshd(session: SessionState) -> None:
    """Kills existing SSH sessions on the runtime via the kernel."""
    from colab_cli.runtime import ColabRuntime

    typer.echo("[colab] --force: killing stale SSH sessions...", err=True)
    rt = ColabRuntime(session.url, session.token, kernel_id=session.kernel_id)
    try:
        rt.execute_code(
            "import os; os.system('pkill -P $(pgrep -o -x sshd)')",
            timeout=10.0,
        )
    except Exception as e:
        typer.echo(f"[colab] --force: failed to kill sshd: {e}", err=True)
    finally:
        rt.stop()


_DATA_OPCODES = (websocket.ABNF.OPCODE_BINARY, websocket.ABNF.OPCODE_TEXT)


def _bridge_proxy_mode(ws: websocket.WebSocket) -> int:
    """Bridges the WebSocket <-> stdin/stdout as an OpenSSH ProxyCommand.

    Args:
      ws: The connected WebSocket to bridge.

    Returns:
      0 when either side closes.
    """
    stdin_fd = sys.stdin.buffer.fileno()

    def stdin_to_ws():
        try:
            while True:
                data = os.read(stdin_fd, 8192)
                if not data:
                    break
                ws.send_binary(data)
        except (OSError, websocket.WebSocketException):
            pass
        finally:
            _close_quietly(ws)

    threading.Thread(target=stdin_to_ws, daemon=True).start()

    try:
        while True:
            opcode, frame = ws.recv_data(control_frame=True)
            if opcode == websocket.ABNF.OPCODE_CLOSE:
                break
            if opcode not in _DATA_OPCODES:
                continue
            if isinstance(frame, str):
                frame = frame.encode("utf-8")
            sys.stdout.buffer.write(frame)
            sys.stdout.buffer.flush()
    except (websocket.WebSocketException, OSError):
        pass
    finally:
        _close_quietly(ws)
    return 0


def _proxy_command(session: SessionState, identity: str | None, mode: str) -> str:
    """Builds the OpenSSH ProxyCommand that bridges this session's WebSocket.

    Re-invoked by the interactive shell in ``--proxy-mode``. The session
    already exists by then, so it passes ``-s NAME`` and the identity, and
    keeps a non-default global ``--auth`` or ``--config`` because the child is
    a fresh CLI.
    """
    from colab_cli.common import state

    win = sys.platform == "win32"

    def path_arg(p: str) -> str:
        """Forward slashes on Windows: Git for Windows' ssh runs ProxyCommand
        through bash, which eats unquoted backslashes as escapes, while
        CreateProcessW and Python accept `D:/...` paths just the same."""
        return p.replace("\\", "/") if win else p

    argv = [path_arg(sys.executable), "-m", "colab_cli.cli"]
    if state.auth_provider is not AuthProvider.OAUTH2:
        argv += ["--auth", state.auth_provider.value]
    if state.account_name:
        argv += ["--account", state.account_name]
    if state.config_path:
        argv += ["--config", path_arg(os.path.abspath(state.config_path))]
    argv += ["ssh", "--proxy-mode", "-s", session.name]
    if identity:
        argv += ["--identity", path_arg(identity)]
    argv += ["--colab-internal-mode", mode]
    if win:
        return subprocess.list2cmdline(argv)
    return shlex.join(argv)


def _ssh_null_device() -> str:
    """Null device path understood by the ``ssh`` on PATH.

    Native Windows OpenSSH wants ``nul``, but MSYS/Cygwin builds (Git for
    Windows' ``/usr/bin/ssh``) treat ``nul`` as a regular file and write the
    host key into ``./nul``. Those builds ship ``msys-2.0.dll`` or
    ``cygwin1.dll`` next to ``ssh.exe`` and understand ``/dev/null``.
    """
    if sys.platform != "win32":
        return os.devnull
    ssh_path = shutil.which("ssh")
    if ssh_path:
        bin_dir = os.path.dirname(ssh_path)
        if any(
            os.path.exists(os.path.join(bin_dir, dll))
            for dll in ("msys-2.0.dll", "cygwin1.dll")
        ):
            return "/dev/null"
    return os.devnull


def _ssh_base_args(proxy_command: str, identity: str | None) -> list[str]:
    """Builds the shared ``ssh`` invocation (ProxyCommand + hardening)."""
    args = [
        "ssh",
        "-o",
        f"ProxyCommand={proxy_command}",
        "-o",
        "StrictHostKeyChecking=no",
        "-o",
        f"UserKnownHostsFile={_ssh_null_device()}",
        "-o",
        "ControlMaster=no",
        "-o",
        "ControlPath=none",
        "-o",
        "LogLevel=ERROR",
    ]
    if identity:
        ssh_identity = os.path.expanduser(identity)
        if ssh_identity.endswith(".pub"):
            priv_path = ssh_identity.removesuffix(".pub")
            if os.path.exists(priv_path):
                ssh_identity = priv_path
        args.extend(["-i", ssh_identity])
    return args


def _run_interactive_ssh(session: SessionState, identity: str | None) -> int:
    """Spawns an interactive ``ssh`` that uses this CLI as its ProxyCommand.

    The subprocess connects to the abstract host ``colab-runtime``; its
    ProxyCommand re-invokes ``colab ssh --proxy-mode`` to bridge the WebSocket.

    A remote command ``cd``s into ``/content`` (Colab's working dir) and then
    execs the login shell, so the user lands where their notebooks/uploads live
    rather than in root's home. ``-t`` forces a PTY (required once a remote
    command is present) so the exec'd shell is interactive; a missing
    ``/content`` is tolerated (stderr suppressed, the shell still starts).

    Args:
      session: The session to connect to.
      identity: Optional private key path forwarded to ``ssh``.

    Returns:
      The exit code of the ``ssh`` subprocess.
    """
    ssh_args = _ssh_base_args(
        _proxy_command(session, identity, "interactive"), identity
    )
    ssh_args.append("-t")
    ssh_args.append(_SSH_HOST)
    ssh_args.append(
        f"cd {_DEFAULT_REMOTE_DIR} 2>/dev/null; exec ${{SHELL:-/bin/bash}} -l"
    )
    return subprocess.call(ssh_args)  # noqa: S603


def _run_remote_command(
    session: SessionState, identity: str | None, cmd: list[str]
) -> int:
    """Runs CMD in ``/content`` over ``ssh`` and returns ssh's exit code.

    One argument is a shell command line, as with OpenSSH; several are an exact
    argv. ``-t`` only when stdin and stdout are terminals, else ``-T``.

    Args:
      session: The session to connect to.
      identity: Optional private key path forwarded to ``ssh``.
      cmd: The command and its arguments.

    Returns:
      The exit code of the ``ssh`` subprocess.
    """
    proxy = _proxy_command(session, identity, _CMD_SSH_MODE)
    ssh_args = _ssh_base_args(proxy, identity)
    tty = execution.is_stdin_tty() and execution.is_stdout_tty()
    ssh_args.append("-t" if tty else "-T")
    ssh_args.append(_SSH_HOST)
    line = cmd[0] if len(cmd) == 1 else shlex.join(cmd)
    ssh_args.append(f"cd {_DEFAULT_REMOTE_DIR} 2>/dev/null; {line}")
    return subprocess.call(ssh_args)  # noqa: S603


def _select_proxy_session(
    session: str | None,
    gpu: str | None,
    tpu: str | None,
    *,
    high_mem: bool = False,
) -> tuple[SessionState, bool]:
    """Resolves (or creates) the session for ``--proxy-mode``.

    With ``-s NAME`` and no such session, creates it -- routing creation
    output to stderr so stdout stays the clean ssh byte stream -- so a
    ``~/.ssh/config`` host works on first connect. Otherwise resolves the
    named (or single active) session.

    Args:
      session: The requested session name, or None.
      gpu: GPU accelerator for an auto-created runtime.
      tpu: TPU accelerator for an auto-created runtime.

    Returns:
      A ``(session_state, created)`` pair.
    """
    if session and not _session_exists(session):
        with contextlib.redirect_stdout(sys.stderr):
            return _auto_create_session(gpu, tpu, name=session, high_mem=high_mem), True
    return _resolve_session(session), False


def _select_interactive_session(
    session: str | None,
    gpu: str | None,
    tpu: str | None,
    *,
    high_mem: bool = False,
) -> tuple[SessionState, bool]:
    """Resolves (or auto-creates) the session for an interactive shell.

    Bare ``colab ssh`` with an empty store auto-creates a runtime (like
    ``colab new``); otherwise the named or single active session is resolved.

    Args:
      session: The requested session name, or None.
      gpu: GPU accelerator for an auto-created runtime.
      tpu: TPU accelerator for an auto-created runtime.

    Returns:
      A ``(session_state, created)`` pair.
    """
    if not session and not _has_local_sessions():
        return _auto_create_session(gpu, tpu, high_mem=high_mem), True
    return _resolve_session(session), False


def _warn_accelerator_ignored(
    gpu: str | None,
    tpu: str | None,
    created: bool,
    *,
    high_mem: bool = False,
) -> None:
    """Warns that ``--gpu/--tpu/--high-mem`` are no-ops when no runtime was created."""
    if (gpu or tpu or high_mem) and not created:
        typer.echo(
            "[colab] --gpu/--tpu/--high-mem ignored: only applies to a "
            "created runtime.",
            err=True,
        )


def _install_rm_signal_handlers(do_rm: Callable[[], None]) -> None:
    """Routes terminating signals to ``do_rm`` then a clean exit.

    OpenSSH ends a ProxyCommand on disconnect by sending SIGHUP (not just
    stdin EOF); Python's default SIGHUP action would terminate us WITHOUT
    running teardown, leaking the runtime. Convert
    SIGHUP/SIGTERM/SIGINT into ``do_rm`` + ``os._exit`` so ``--rm`` teardown
    always runs.

    Args:
      do_rm: Idempotent teardown callback to run before exiting.
    """

    def _on_signal(signum, frame):
        do_rm()
        os._exit(0)

    for name in ("SIGHUP", "SIGTERM", "SIGINT"):
        sig = getattr(signal, name, None)
        if sig is None:
            continue
        with contextlib.suppress(ValueError, OSError):
            signal.signal(sig, _on_signal)


def _run_proxy_bridge(
    s: SessionState, identity: str | None, rm: bool, mode: str = _DEFAULT_SSH_MODE
) -> int:
    """Runs the ``--proxy-mode`` WebSocket-stdio bridge, honoring ``--rm``.

    Args:
      s: The session to bridge.
      identity: Optional private key path for the pubkey header.
      rm: If True, stop the session when the bridge closes or a terminating
        signal arrives.
      mode: The ssh mode to tag the WebSocket with.

    Returns:
      The bridge exit code.
    """
    # --rm teardown must be idempotent: it can fire from either a terminating
    # signal (how OpenSSH ends a ProxyCommand) or the `finally` clean-close
    # path. Output goes to stderr because our stdout is the ssh byte stream.
    done = {"stopped": False}

    def _do_rm() -> None:
        if rm and not done["stopped"]:
            done["stopped"] = True
            with contextlib.redirect_stdout(sys.stderr):
                _stop_session(s.name)

    if rm:
        _install_rm_signal_handlers(_do_rm)

    pubkey = _resolve_pubkey(identity)
    ws = _connect_websocket(_build_ws_url(s, mode), pubkey)
    try:
        return _bridge_proxy_mode(ws)
    finally:
        _do_rm()


def _run_interactive_shell(
    s: SessionState, identity: str | None, created: bool, rm: bool
) -> int:
    """Runs the interactive ssh shell, honoring ``--rm`` on exit.

    Args:
      s: The session to connect to.
      identity: Optional private key path forwarded to ssh.
      created: Whether this command auto-created the runtime.
      rm: If True, stop an auto-created runtime on exit.

    Returns:
      The exit code of the ssh subprocess.
    """
    if rm and not created:
        typer.echo(
            "[colab] --rm ignored: only a runtime auto-created by `colab ssh` "
            "is removed on exit.",
            err=True,
        )
    try:
        return _run_interactive_ssh(s, identity)
    finally:
        if created and rm:
            _stop_session(s.name)


def ssh(
    session: Annotated[
        str | None, typer.Option("-s", "--session", help="Session name")
    ] = None,
    proxy_mode: Annotated[
        bool,
        typer.Option(
            "--proxy-mode",
            help=(
                "Act as an OpenSSH ProxyCommand-compatible WebSocket-stdio "
                "bridge (reads stdin, writes stdout). Use in ~/.ssh/config "
                "as `ProxyCommand colab ssh --proxy-mode -s SESS`. All flags "
                "below also apply here."
            ),
        ),
    ] = False,
    identity: Annotated[
        str | None,
        typer.Option(
            "--identity",
            "-i",
            help=(
                "SSH key (public `.pub` or private key path) whose public key "
                "is sent in the X-Colab-Ssh-Pubkey header (default: first of "
                "~/.ssh/id_ed25519.pub, id_ecdsa.pub)."
            ),
        ),
    ] = None,
    gpu: Annotated[
        str | None,
        typer.Option(
            "--gpu",
            help=(
                "GPU accelerator for a runtime created by this command "
                "(T4, L4, G4, H100, A100). Used when the session is "
                "auto-created."
            ),
        ),
    ] = None,
    tpu: Annotated[
        str | None,
        typer.Option(
            "--tpu",
            help=(
                "TPU accelerator for a runtime created by this command "
                "(v5e1, v6e1). Used when the session is auto-created."
            ),
        ),
    ] = None,
    high_mem: Annotated[
        bool,
        typer.Option(
            "--high-mem",
            help=(
                "Request a high-RAM machine shape when this command "
                "auto-creates a runtime."
            ),
        ),
    ] = False,
    rm: Annotated[
        bool,
        typer.Option(
            "--rm",
            help=(
                "Stop the runtime when the session ends. In interactive "
                "mode this applies only to a runtime `colab ssh` "
                "auto-created; in --proxy-mode it stops the bridged session "
                "on disconnect (ephemeral ~/.ssh/config host)."
            ),
        ),
    ] = False,
    force: Annotated[
        bool,
        typer.Option(
            "--force",
            help=(
                "Kill all existing SSH sessions on the runtime before "
                "connecting. Use when a dead client causes HTTP 429 on "
                "reconnect."
            ),
        ),
    ] = False,
    ssh_mode: Annotated[
        str, typer.Option("--colab-internal-mode", hidden=True)
    ] = _DEFAULT_SSH_MODE,
    cmd: Annotated[
        list[str] | None,
        typer.Argument(
            metavar="[-- CMD [ARGS]...]",
            help="Command to run on an existing session instead of a shell.",
        ),
    ] = None,
):
    """Connect to a Colab runtime via SSH.

    Bare ``colab ssh`` uses your only active session, or auto-creates one (like
    ``colab new``) if you have none, and opens a shell in ``/content``. With
    --proxy-mode it is a ProxyCommand-compatible WebSocket-stdio bridge; every
    flag above still applies (``-s NAME`` creates the session if missing,
    ``--gpu/--tpu`` set its accelerator, ``--rm`` stops it on disconnect).
    With ``-- CMD`` it runs CMD in ``/content`` on an existing session and
    exits with its status, using a PTY only when stdin and stdout are terminals.
    """
    if proxy_mode and cmd:
        typer.echo("[colab] --proxy-mode takes no command.", err=True)
        raise typer.Exit(code=2)
    if cmd:
        with contextlib.redirect_stdout(sys.stderr):
            s = _resolve_session(session)
        if force:
            _killStaleSshd(s)
        _warn_accelerator_ignored(gpu, tpu, False, high_mem=high_mem)
        if rm:
            typer.echo("[colab] --rm ignored with -- CMD.", err=True)
        raise typer.Exit(code=_run_remote_command(s, identity, cmd))
    if proxy_mode and ssh_mode == _CMD_SSH_MODE:
        with contextlib.redirect_stdout(sys.stderr):
            s = _resolve_session(session)
        raise typer.Exit(code=_run_proxy_bridge(s, identity, rm, ssh_mode))
    if proxy_mode:
        s, created = _select_proxy_session(session, gpu, tpu, high_mem=high_mem)
        if force:
            _killStaleSshd(s)
        _warn_accelerator_ignored(gpu, tpu, created, high_mem=high_mem)
        raise typer.Exit(code=_run_proxy_bridge(s, identity, rm, ssh_mode))

    s, created = _select_interactive_session(session, gpu, tpu, high_mem=high_mem)
    if force:
        _killStaleSshd(s)
    _warn_accelerator_ignored(gpu, tpu, created, high_mem=high_mem)
    raise typer.Exit(code=_run_interactive_shell(s, identity, created, rm))


def register(app: typer.Typer):
    # Options after the first CMD word belong to CMD, not to `colab ssh`.
    app.command(context_settings={"allow_interspersed_args": False})(ssh)
