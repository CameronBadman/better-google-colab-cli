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

from datetime import datetime, timedelta, UTC
import logging
import logging.handlers
import os
import re
import signal
import sys
import time
from pathlib import Path
from typing import Any

import typer

from colab_cli.auth import AuthProvider, get_credentials
from colab_cli.client import Client, Prod, RuntimeProxyInfo
from colab_cli.history import HistoryLogger
from colab_cli.private_files import ensure_private_directory, ensure_private_file
from colab_cli.state import SessionState, StateStore, SettingsStore


TOKEN_REFRESH_MARGIN = timedelta(minutes=5)


def _apply_proxy_info(s: SessionState, info: RuntimeProxyInfo):
    s.token = info.token
    s.url = info.url
    s.token_expires_at = info.expires_at()


class State:
    def __init__(self):
        self.client_oauth_config = os.path.expanduser("~/.colab-cli-oauth-config.json")
        self.config_path = None
        self.account_name: str | None = None
        self.token_path: str | None = None
        self.logtostderr = False
        self.auth_provider = AuthProvider.OAUTH2
        self.durable_wrappers = False
        self.use_public_api: bool | None = None
        self._client = None
        self._store = None
        self._settings_store = None
        self._history = None
        self._sessions = None

    @property
    def store(self):
        if self._store is None:
            self._store = StateStore(self.config_path)
        return self._store

    @property
    def settings_store(self):
        if self._settings_store is None:
            # We don't currently allow overriding settings path via CLI,
            # but we could if needed. For now, use default.
            self._settings_store = SettingsStore()
        return self._settings_store

    @property
    def history(self):
        if self._history is None:
            self._history = HistoryLogger()
        return self._history

    @property
    def client(self):
        if self._client is None:
            if self.token_path is not None:
                creds = get_credentials(
                    self.client_oauth_config,
                    provider=self.auth_provider,
                    token_path=self.token_path,
                )
            else:
                creds = get_credentials(
                    self.client_oauth_config, provider=self.auth_provider
                )
            use_public = self.use_public_api
            if use_public is None:
                use_public = self.settings_store.load().use_public_api
            self._client = Client(Prod(), creds, use_public_api=use_public, settings_store=self.settings_store)
        return self._client

    def prune_session(self, name: str):
        """Removes a session from local state and kills its keep-alive process."""
        s = self.store.get(name)
        if s and s.keep_alive_pid:
            kill_process(s.keep_alive_pid)
        self.store.remove(name)
        if self._sessions and name in self._sessions:
            del self._sessions[name]
        self.history.log_event(name, "session_terminated", {"reason": "pruned"})

    def get_session(
        self, name: str, ignore_missing_session: bool = False
    ) -> SessionState | None:
        """Load a session, refreshing its runtime proxy token if it's near expiry.

        A session is missing if it's unknown locally or its assignment is gone
        server-side (in which case it's pruned). Missing sessions print an error
        and exit, unless ignore_missing_session is set, in which case this
        returns None.
        """
        s = self.store.get(name)
        if s and (
            not s.token_expires_at
            or s.token_expires_at - datetime.now(UTC) <= TOKEN_REFRESH_MARGIN
        ):
            by_endpoint = {a.endpoint: a for a in self.client.list_assignments()}
            if s.endpoint in by_endpoint:
                _apply_proxy_info(s, by_endpoint[s.endpoint].runtime_proxy_info)
                self.store.add(s)
            else:
                self.prune_session(name)
                s = None

        if s is None and not ignore_missing_session:
            typer.echo(f"[colab] Session '{name}' not found.")
            raise typer.Exit(1)
        return s

    def sync_sessions(self, *, emit_diagnostics: bool = True):
        if self._sessions is not None:
            return self._sessions, self.client.list_assignments()

        # Check local store first. If it's empty, we don't necessarily need to hit the backend
        # unless we are specifically looking for server-side assignments (e.g. 'colab sessions').
        local_sessions = self.store.list()
        if not local_sessions:
            self._sessions = {}
            # We still need to return assignments for 'colab sessions' to work
            # But we only trigger client creation (and thus auth) if we have to.
            assignments = self.client.list_assignments()
            return self._sessions, assignments

        assignments = self.client.list_assignments()
        active_endpoints = {a.endpoint: a for a in assignments}

        self._sessions = local_sessions
        pruned = 0
        for name, s in list(self._sessions.items()):
            if s.endpoint not in active_endpoints:
                self.prune_session(name)
                pruned += 1
            else:
                _apply_proxy_info(s, active_endpoints[s.endpoint].runtime_proxy_info)
                self.store.add(s)

        if pruned > 0 and emit_diagnostics:
            typer.echo(f"[colab] Pruned {pruned} stale local session(s).")

        return self._sessions, assignments

    def resolve_session(self, session_name: str | None) -> str:
        if session_name:
            return session_name

        # Check local store first to avoid hitting the backend (and triggering auth) if we don't have to
        local_sessions = self.store.list()
        if not local_sessions:
            typer.echo(
                "[colab] Error: No active sessions found. Create one with 'colab new'."
            )
            raise typer.Exit(1)

        # If we have local sessions, we need to sync to make sure they are still valid.
        # This will trigger auth if valid credentials are not present.
        sessions, _ = self.sync_sessions()
        active_names = list(sessions.keys())

        if len(active_names) == 1:
            name = active_names[0]
            typer.echo(f"[colab] Using unique session '{name}'.")
            return name
        elif len(active_names) > 1:
            typer.echo(
                f"[colab] Error: Multiple active sessions found. Specify one with -s: {', '.join(active_names)}"
            )
            raise typer.Exit(1)
        else:
            typer.echo(
                "[colab] Error: No active sessions found. Create one with 'colab new'."
            )
            raise typer.Exit(1)


state = State()


def kill_process(pid: int):
    """Safely terminates a process by PID."""
    if not pid:
        return
    try:
        os.kill(pid, signal.SIGTERM)
        # Give it a moment to exit
        for _ in range(5):
            time.sleep(0.1)
            os.kill(pid, 0)
    except OSError:
        # Already dead
        pass
    except Exception:
        logging.debug(f"Failed to kill process {pid}")


_SENSITIVE_FIELD_PATTERN = r"(?:[\w-]*token|code|code_verifier|client_secret)"
# Each alternative has exactly one capturing group, the prefix to keep:
# _RedactingFormatter keeps m.group(m.lastindex or 0) and masks the rest.
# Grouped value repeats are possessive (++) so long values use constant memory.
_SECRET_RE = re.compile(
    rf"""
    # Credential header in a dict, tuple, bytes or raw line; keeps the scheme.
    (\b(?:authorization|cookie|set-cookie|x-colab-runtime-proxy-token
        |x-goog-colab-token)(?:['"]?\s*:|['"]\s*,)\s*(?:b?['"])?
        (?:(?:bearer|basic)\s+)?)[^'"\r\n]+
    # Quoted token key in JSON or a dict repr, also bytes or escaped JSON; the
    # value runs through JSON escapes like \/ up to a quote, escaped or not.
    |((?<![\w-])b?\\?['"]{_SENSITIVE_FIELD_PATTERN}\\?['"]\s*:\s*b?\\?['"])
        (?:[^'"\\]|\\[^'"])++
    # Token key in a URL query or form body, also percent- or JSON-escaped
    # (%3D, %253D, \u003d), at a word start or after %XX, %25XX or \uXXXX.
    |((?:(?<![\w-])|(?<=%[0-9a-f]{{2}})|(?<=%25[0-9a-f]{{2}})
        |(?<=\\u[0-9a-f]{{4}}))
        {_SENSITIVE_FIELD_PATTERN}(?:=|%(?:25)?3D|\\u003d))
        (?:[^&\s'"#%]|%(?!(?:25)?26)[0-9a-f]{{2}})++
    # Bearer or Basic credential anywhere in free text.
    |(\b(?:bearer|basic)\s+)[\w.~+/=-]{{8,}}
    """,
    re.IGNORECASE | re.VERBOSE,
)


class _RedactingFormatter(logging.Formatter):
    """Formatter that masks tokens, auth headers and cookies in its output."""

    def format(self, record: logging.LogRecord) -> str:
        return _SECRET_RE.sub(
            lambda m: m.group(m.lastindex or 0) + "<redacted>", super().format(record)
        )


class _CredentialRedactionFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        record.msg = _SECRET_RE.sub(
            lambda match: match.group(match.lastindex or 0) + "<redacted>", record.getMessage()
        )
        record.args = ()
        return True


class _PrivateRotatingFileHandler(logging.handlers.RotatingFileHandler):
    def _open(self):
        ensure_private_file(self.baseFilename)
        return super()._open()

    def doRollover(self):
        super().doRollover()
        for index in range(1, self.backupCount + 1):
            backup = f"{self.baseFilename}.{index}"
            if os.path.exists(backup):
                ensure_private_file(backup, create=False)


def setup_logging(log_to_stderr: bool):
    log_format = "%(asctime)s - %(name)s - %(levelname)s - %(message)s"
    logger = logging.getLogger()
    logger.setLevel(logging.WARNING)
    logging.getLogger("colab_cli").setLevel(logging.DEBUG)
    logging.getLogger("better_colab").setLevel(logging.DEBUG)
    for noisy_logger in ("urllib3", "requests", "websocket", "google.auth"):
        logging.getLogger(noisy_logger).setLevel(logging.WARNING)

    logging.getLogger("jupyter_kernel_client").setLevel(logging.INFO)
    log_dir = os.path.expanduser("~/.config/colab-cli")
    ensure_private_directory(log_dir, harden_existing=True)
    log_path = str(Path(log_dir) / "colab.log")

    file_handler = next(
        (
            handler
            for handler in logger.handlers
            if getattr(handler, "_colab_cli_handler", False)
            and getattr(handler, "baseFilename", None) == log_path
        ),
        None,
    )
    if file_handler is None:
        file_handler = _PrivateRotatingFileHandler(
            log_path,
            maxBytes=5 * 1024 * 1024,
            backupCount=3,
            encoding="utf-8",
        )
        file_handler_any: Any = file_handler
        file_handler_any._colab_cli_handler = True
        file_handler.addFilter(_CredentialRedactionFilter())
        file_handler.setFormatter(_RedactingFormatter(log_format))
        logger.addHandler(file_handler)

    has_stream = any(
        getattr(handler, "_colab_cli_stderr_handler", False)
        for handler in logger.handlers
    )
    if log_to_stderr and not has_stream:
        stream_handler = logging.StreamHandler(sys.stderr)
        stream_handler_any: Any = stream_handler
        stream_handler_any._colab_cli_handler = True
        stream_handler_any._colab_cli_stderr_handler = True
        stream_handler.addFilter(_CredentialRedactionFilter())
        stream_handler.setFormatter(_RedactingFormatter(log_format))
        logger.addHandler(stream_handler)
