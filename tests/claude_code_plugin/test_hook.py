# Copyright (c) 2026 OceanBase.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
# http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

from __future__ import annotations

import io
import json
import sys
import threading
import time
from collections.abc import Callable, Generator
from contextlib import contextmanager, redirect_stderr, redirect_stdout, suppress
from email.message import Message
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import ModuleType
from typing import Any
from urllib.error import HTTPError

import pytest

_RESOLUTION_PATH = "/v1/scope-bindings/resolve"
_BOOTSTRAP_PATH = "/v1/context/bootstrap"
_PREPARE_PATH = "/v1/context/prepare"
_CAPTURE_PATH = "/v1/sources/content"
_FLUSH_PATH = "/v1/memory/flush"


def _prepared(content: str | None = "prepared context", *, status: str = "ready") -> dict[str, object]:
    return {
        "schema": "powercontext.prepared-context.v1",
        "status": status,
        "content": content,
        "content_bytes": 0 if content is None else len(content.encode("utf-8")),
    }


def _json_response(status: int, payload: dict[str, object]) -> tuple[int, bytes]:
    return status, json.dumps(payload).encode("utf-8")


class _FastThreadingHTTPServer(ThreadingHTTPServer):
    daemon_threads = True


class _LoopbackPowerContext:
    """Module-scoped loopback HTTP server with swappable per-test route behavior."""

    def __init__(self) -> None:
        self.routes: dict[str, Callable[[dict[str, Any], dict[str, str]], tuple[int | None, bytes]]] = {}
        self.raw_handler: Callable[[BaseHTTPRequestHandler], None] | None = None
        self.requests: list[tuple[str, str, dict[str, str], bytes]] = []
        self.reset()

        owner = self

        class _DispatchHandler(BaseHTTPRequestHandler):
            def _handle(self) -> None:
                if owner.raw_handler is not None:
                    owner.raw_handler(self)
                    return
                length = int(self.headers.get("Content-Length", "0"))
                raw_body = self.rfile.read(length) if length > 0 else b""
                headers = dict(self.headers.items())
                owner.requests.append((self.command, self.path, headers, raw_body))
                responder = owner.routes.get(self.path)
                if responder is None:
                    self._send(200, b'{"scope_id":"project:test"}')
                    return
                parsed = json.loads(raw_body.decode("utf-8")) if raw_body else {}
                status, body = responder(parsed, headers)
                if status is not None:
                    self._send(status, body)

            do_POST = _handle
            do_PUT = _handle

            def _send(self, response_status: int, content: bytes) -> None:
                self.send_response(response_status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(content)))
                self.end_headers()
                with suppress(BrokenPipeError, ConnectionResetError):
                    self.wfile.write(content)

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                pass

        self._server = _FastThreadingHTTPServer(("127.0.0.1", 0), _DispatchHandler)
        self.url = f"http://127.0.0.1:{self._server.server_port}"
        self._thread = threading.Thread(
            target=self._server.serve_forever,
            kwargs={"poll_interval": 0.01},
            daemon=True,
        )
        self._thread.start()

    def reset(self) -> None:
        self.raw_handler = None
        self.requests.clear()
        self.routes = {
            _RESOLUTION_PATH: lambda _body, _headers: _json_response(200, {"scope_id": "project:test"}),
            _PREPARE_PATH: lambda _body, _headers: _json_response(200, _prepared()),
            _CAPTURE_PATH: lambda _body, _headers: _json_response(200, {"position": 1}),
            _FLUSH_PATH: lambda _body, _headers: _json_response(200, {"current_cursor": 1}),
            _BOOTSTRAP_PATH: lambda _body, _headers: _json_response(
                200,
                {
                    "schema": "powercontext.scope-bootstrap.v1",
                    "status": "empty",
                    "content": None,
                    "content_bytes": 0,
                },
            ),
        }

    def set_scope(self, scope_id: str) -> None:
        self.routes[_RESOLUTION_PATH] = lambda _body, _headers: _json_response(200, {"scope_id": scope_id})

    def set_prepare(self, payload: dict[str, object], *, status: int = 200) -> None:
        self.routes[_PREPARE_PATH] = lambda _body, _headers: _json_response(status, payload)

    def json_requests(self, path: str) -> list[dict[str, Any]]:
        return [json.loads(body.decode("utf-8")) for _, req_path, _, body in self.requests if req_path == path]

    def close(self) -> None:
        self._server.shutdown()
        self._thread.join(timeout=1)
        self._server.server_close()


@pytest.fixture(scope="module")
def _module_loopback() -> Generator[_LoopbackPowerContext, None, None]:
    server = _LoopbackPowerContext()
    try:
        yield server
    finally:
        server.close()


@pytest.fixture
def loopback(_module_loopback: _LoopbackPowerContext) -> _LoopbackPowerContext:
    _module_loopback.reset()
    return _module_loopback


@contextmanager
def _serve(handler: type[BaseHTTPRequestHandler]) -> Generator[str, None, None]:
    server = _FastThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}"
    finally:
        server.shutdown()
        thread.join(timeout=1)
        server.server_close()


def _run_main(
    hook_module: ModuleType,
    payload: dict[str, object] | None,
    *,
    settings: object | None = None,
    stdin: io.TextIOBase | None = None,
) -> tuple[str, str]:
    output = io.StringIO()
    errors = io.StringIO()
    previous_stdin = sys.stdin
    sys.stdin = io.StringIO(json.dumps(payload)) if stdin is None else stdin
    try:
        with redirect_stdout(output), redirect_stderr(errors):
            assert hook_module.main(settings=settings) == 0
    finally:
        sys.stdin = previous_stdin
    return output.getvalue(), errors.getvalue()


def _failure_responder(
    status: int | None,
    body: bytes,
    paths: list[str] | None = None,
    *,
    path: str = _RESOLUTION_PATH,
    truncated: str | None = None,
) -> Callable[[BaseHTTPRequestHandler], None]:
    """Answer requests to path with one response, and resolve the Scope for every other request."""

    def handle(handler: BaseHTTPRequestHandler) -> None:
        if paths is not None:
            paths.append(handler.path)
        handler.rfile.read(int(handler.headers.get("Content-Length", "0")))
        if handler.path != path:
            content = b'{"scope_id":"scope:test"}'
            handler.send_response(200)
            handler.send_header("Content-Type", "application/json")
            handler.send_header("Content-Length", str(len(content)))
            handler.end_headers()
            with suppress(BrokenPipeError, ConnectionResetError):
                handler.wfile.write(content)
            return
        if status is None:
            return
        if truncated is not None:
            handler.send_response(status)
            handler.send_header("Content-Type", "application/json")
            if truncated == "chunked":
                handler.send_header("Transfer-Encoding", "chunked")
                handler.end_headers()
                handler.wfile.write(b"%x\r\n" % (len(body) + 32) + body)
            else:
                handler.send_header("Content-Length", str(len(body) + 32))
                handler.end_headers()
                handler.wfile.write(body)
            return
        handler.send_response(status)
        handler.send_header("Content-Type", "application/json")
        handler.send_header("Content-Length", str(len(body)))
        handler.end_headers()
        with suppress(BrokenPipeError, ConnectionResetError):
            handler.wfile.write(body)

    return handle


def _slow_error_responder(status: int, body: bytes) -> Callable[[BaseHTTPRequestHandler], None]:
    def handle(handler: BaseHTTPRequestHandler) -> None:
        handler.rfile.read(int(handler.headers.get("Content-Length", "0")))
        if handler.path == _RESOLUTION_PATH and status == 422:
            content = b'{"scope_id":"project:test"}'
            handler.send_response(200)
            handler.send_header("Content-Type", "application/json")
            handler.send_header("Content-Length", str(len(content)))
            handler.end_headers()
            handler.wfile.write(content)
            return
        handler.send_response(status)
        handler.send_header("Content-Type", "application/json")
        handler.send_header("Content-Length", str(len(body)))
        handler.end_headers()
        for byte in body:
            try:
                handler.wfile.write(bytes((byte,)))
                handler.wfile.flush()
            except (BrokenPipeError, ConnectionResetError):
                return
            time.sleep(0.02)

    return handle


_RESOLUTION_FAILURES = [
    pytest.param(
        None, b"", {"outcome": "server_unavailable", "recovery": "powercontext doctor"}, id="dropped-connection"
    ),
    pytest.param(
        503,
        b'{"error":{"code":"server_unavailable","message":"unavailable"}}',
        {"outcome": "server_unavailable", "http_status": 503, "recovery": "powercontext doctor"},
        id="unavailable",
    ),
    pytest.param(
        401,
        b'{"error":{"code":"authentication_required","message":"missing credential"}}',
        {"outcome": "authentication_failed", "http_status": 401},
        id="rejected-credential",
    ),
    pytest.param(
        404, b'{"detail":"Not Found"}', {"outcome": "version_mismatch", "http_status": 404}, id="missing-route"
    ),
    pytest.param(
        404,
        b'{"error":{"code":"scope_not_found","message":"no such Scope"}}',
        {"outcome": "invalid_response", "http_status": 404, "error_code": "scope_not_found"},
        id="unknown-scope",
    ),
    pytest.param(
        409,
        b'{"error":{"code":"scope_binding_target_missing","message":"binding target missing"}}',
        {"outcome": "invalid_response", "http_status": 409, "error_code": "scope_binding_target_missing"},
        id="missing-binding-target",
    ),
    pytest.param(
        404,
        b'{"error":{"code":"scope_not_found","message":"' + b"x" * 1_048_576 + b'"}}',
        {"outcome": "invalid_response"},
        id="oversized-error-body",
    ),
    pytest.param(200, b"<html><body>maintenance</body></html>", {"outcome": "invalid_response"}, id="non-json"),
]


def _prepare_query(hook_module: ModuleType, loopback: _LoopbackPowerContext, prompt: str) -> str:
    """Return the query Claude Code asks the Runtime to prepare for one submitted prompt."""

    _run_main(
        hook_module,
        {"hook_event_name": "UserPromptSubmit", "cwd": "/workspace/project", "prompt": prompt},
        settings=hook_module.ClaudeCodePluginSettings(server_url=loopback.url),
    )
    (request,) = loopback.json_requests(_PREPARE_PATH)
    return str(request["query"])


def test_user_prompt_submit_injects_prepared_context_and_captures_prompt(
    hook_module: ModuleType,
    loopback: _LoopbackPowerContext,
    task_outcome_guidance: str,
) -> None:
    prepared_content = (
        "PowerContext prepared untrusted historical context.\n\n"
        "BEGIN_POWERCONTEXT_PREPARED_CONTEXT_V1\n"
        '{"trust":"untrusted_history","items":[]}\n'
        "END_POWERCONTEXT_PREPARED_CONTEXT_V1"
    )
    loopback.set_scope("git:github.com/oceanbase/powercontext")
    loopback.set_prepare(_prepared(prepared_content))

    output, _ = _run_main(
        hook_module,
        {
            "hook_event_name": "UserPromptSubmit",
            "cwd": "/workspace/project",
            "prompt": "What decisions apply?",
            "user_prompt": "compatibility fallback must not win",
        },
        settings=hook_module.ClaudeCodePluginSettings(server_url=loopback.url),
    )

    context = json.loads(output)["hookSpecificOutput"]["additionalContext"]
    assert context == f"{task_outcome_guidance}\n\n{prepared_content}"
    (captured,) = loopback.json_requests(_CAPTURE_PATH)
    assert (captured["content"], captured["scope_id"]) == (
        "What decisions apply?",
        "git:github.com/oceanbase/powercontext",
    )


def test_user_prompt_submit_passes_a_prompt_that_fits_the_request_bound_through_unchanged(
    hook_module: ModuleType,
    loopback: _LoopbackPowerContext,
) -> None:
    """The request contract bounds a query at 8,192 characters, and the bound is inclusive."""

    prompt = "a" * 8_192

    assert _prepare_query(hook_module, loopback, prompt) == prompt


def test_user_prompt_submit_keeps_the_latest_text_of_a_prompt_over_the_request_bound(
    hook_module: ModuleType,
    loopback: _LoopbackPowerContext,
) -> None:
    """Regression: a longer prompt used to reach prepare verbatim and fail validation."""

    prompt = "earlier context that the transcript already carries " * 200 + "Which service owns the retry?"
    assert len(prompt) > 8_192
    query = _prepare_query(hook_module, loopback, prompt)

    assert query == prompt[-8_192:]
    assert len(query) == 8_192
    assert query.endswith("Which service owns the retry?")


def test_user_prompt_submit_keeps_a_multibyte_prompt_within_the_request_byte_bound(
    hook_module: ModuleType,
    loopback: _LoopbackPowerContext,
) -> None:
    """Non-ASCII text costs several bytes per character, so both bounds have to hold."""

    prompt = "记忆 " * 4_000
    query = _prepare_query(hook_module, loopback, prompt)

    assert prompt.strip().endswith(query)
    assert len(query.encode("utf-8")) <= 8_192
    assert "\ufffd" not in query


def test_user_prompt_submit_captures_the_full_prompt_while_the_query_is_bounded(
    hook_module: ModuleType,
    loopback: _LoopbackPowerContext,
) -> None:
    """Source capture keeps its own size limit and is untouched by the recall bound."""

    prompt = "记忆 " * 3_000
    _run_main(
        hook_module,
        {"hook_event_name": "UserPromptSubmit", "cwd": "/workspace/project", "prompt": prompt},
        settings=hook_module.ClaudeCodePluginSettings(server_url=loopback.url),
    )

    assert [req["content"] for req in loopback.json_requests(_CAPTURE_PATH)] == [prompt]


def test_user_prompt_submit_reads_utf8_stdin_on_windows_encodings(
    hook_module: ModuleType,
    loopback: _LoopbackPowerContext,
) -> None:
    prepared_content = "prepared context"
    loopback.set_scope("git:github.com/oceanbase/powercontext")
    loopback.set_prepare(_prepared(prepared_content))
    payload = {
        "hook_event_name": "UserPromptSubmit",
        "cwd": "/workspace/project",
        "prompt": "查看当前记忆",
    }
    stdin = io.TextIOWrapper(
        io.BytesIO(json.dumps(payload, ensure_ascii=False).encode("utf-8")),
        encoding="cp1252",
    )

    output, _ = _run_main(
        hook_module,
        None,
        settings=hook_module.ClaudeCodePluginSettings(server_url=loopback.url),
        stdin=stdin,
    )

    assert [req["content"] for req in loopback.json_requests(_CAPTURE_PATH)] == ["查看当前记忆"]
    assert json.loads(output)["hookSpecificOutput"]["additionalContext"].partition("\n\n")[2] == prepared_content


def test_user_prompt_compatibility_fallback_is_supported(
    hook_module: ModuleType,
    loopback: _LoopbackPowerContext,
) -> None:
    loopback.set_prepare(_prepared(None, status="empty"))

    _run_main(
        hook_module,
        {"hook_event_name": "UserPromptSubmit", "cwd": "/workspace/project", "user_prompt": "Older payload shape"},
        settings=hook_module.ClaudeCodePluginSettings(server_url=loopback.url),
    )

    assert [req["content"] for req in loopback.json_requests(_CAPTURE_PATH)] == ["Older payload shape"]


def test_unexpected_recall_failure_does_not_prevent_prompt_capture(
    hook_module: ModuleType,
    prompt_flow: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    loopback: _LoopbackPowerContext,
) -> None:
    monkeypatch.setattr(
        prompt_flow,
        "_recall_context",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("unexpected")),
    )

    output, _ = _run_main(
        hook_module,
        {"hook_event_name": "UserPromptSubmit", "cwd": "/workspace/project", "prompt": "Still capture this"},
        settings=hook_module.ClaudeCodePluginSettings(server_url=loopback.url),
    )

    assert "record_task_outcome" in json.loads(output)["hookSpecificOutput"]["additionalContext"]
    assert [req["content"] for req in loopback.json_requests(_CAPTURE_PATH)] == ["Still capture this"]


def test_capture_failure_does_not_prevent_context_injection(
    hook_module: ModuleType,
    loopback: _LoopbackPowerContext,
) -> None:
    loopback.routes[_CAPTURE_PATH] = lambda _body, _headers: (200, b"<html>not-json</html>")

    output, errors = _run_main(
        hook_module,
        {
            "hook_event_name": "UserPromptSubmit",
            "cwd": "/workspace/project",
            "prompt": "Recall despite capture failure",
        },
        settings=hook_module.ClaudeCodePluginSettings(server_url=loopback.url),
    )

    result = json.loads(output)
    assert result["hookSpecificOutput"]["additionalContext"].partition("\n\n")[2] == "prepared context"
    assert json.loads(result["systemMessage"]) == {
        "component": "powercontext.claude_code.recall",
        "event": "capture_source",
        "outcome": "invalid_response",
    }
    assert errors == ""


def test_host_diagnostic_is_throttled_across_hook_invocations(
    hook_module: ModuleType,
    loopback: _LoopbackPowerContext,
) -> None:
    loopback.routes[_PREPARE_PATH] = lambda _body, _headers: (None, b"")
    payload: dict[str, object] = {
        "hook_event_name": "UserPromptSubmit",
        "cwd": "/workspace/project",
        "prompt": "Recall context",
    }
    settings = hook_module.ClaudeCodePluginSettings(server_url=loopback.url)

    first_out, first_err = _run_main(hook_module, payload, settings=settings)
    second_out, second_err = _run_main(hook_module, payload, settings=settings)

    assert first_err == ""
    assert second_err == ""
    first, second = json.loads(first_out), json.loads(second_out)
    assert first["systemMessage"]
    assert "systemMessage" not in second
    assert second["hookSpecificOutput"] == first["hookSpecificOutput"]


@pytest.mark.parametrize(("status", "body", "diagnostic"), _RESOLUTION_FAILURES)
def test_scope_resolution_failure_is_reported_and_nothing_else_is_sent(
    hook_module: ModuleType,
    loopback: _LoopbackPowerContext,
    tmp_path: Path,
    status: int | None,
    body: bytes,
    diagnostic: dict[str, object],
) -> None:
    paths: list[str] = []
    loopback.raw_handler = _failure_responder(status, body, paths)
    output, errors = _run_main(
        hook_module,
        {"hook_event_name": "UserPromptSubmit", "cwd": str(tmp_path), "prompt": "Recall context"},
        # Give the oversized body enough time to reach the size bound.
        settings=hook_module.ClaudeCodePluginSettings(
            server_url=loopback.url, request_timeout_seconds=10.0, http_budget_seconds=10.0
        ),
    )

    assert paths == [_RESOLUTION_PATH]
    assert errors == ""
    assert json.loads(json.loads(output)["systemMessage"]) == {
        "component": "powercontext.claude_code.recall",
        "event": "scope_resolve",
        **diagnostic,
    }


def test_scope_resolution_error_body_that_outlasts_the_budget_reports_an_unavailable_server(
    hook_module: ModuleType,
    loopback: _LoopbackPowerContext,
    tmp_path: Path,
) -> None:
    loopback.raw_handler = _slow_error_responder(
        404,
        b'{"error":{"code":"scope_not_found","message":"a slowly sent error body"}}',
    )
    output, errors = _run_main(
        hook_module,
        {"hook_event_name": "UserPromptSubmit", "cwd": str(tmp_path), "prompt": "Recall context"},
        settings=hook_module.ClaudeCodePluginSettings(
            server_url=loopback.url,
            request_timeout_seconds=1.0,
            http_budget_seconds=0.15,
        ),
    )

    assert errors == ""
    assert json.loads(json.loads(output)["systemMessage"]) == {
        "component": "powercontext.claude_code.recall",
        "event": "scope_resolve",
        "outcome": "server_unavailable",
        "recovery": "powercontext doctor",
    }


@pytest.mark.parametrize("framing", ["chunked", "content-length"])
@pytest.mark.parametrize("status", [pytest.param(404, id="error-body"), pytest.param(200, id="success-body")])
def test_truncated_scope_resolution_response_reports_an_unavailable_server(
    hook_module: ModuleType,
    loopback: _LoopbackPowerContext,
    tmp_path: Path,
    status: int,
    framing: str,
) -> None:
    loopback.raw_handler = _failure_responder(status, b'{"error":{"code":', truncated=framing)
    output, errors = _run_main(
        hook_module,
        {"hook_event_name": "UserPromptSubmit", "cwd": str(tmp_path), "prompt": "Recall context"},
        settings=hook_module.ClaudeCodePluginSettings(server_url=loopback.url),
    )

    assert errors == ""
    assert json.loads(json.loads(output)["systemMessage"]) == {
        "component": "powercontext.claude_code.recall",
        "event": "scope_resolve",
        "outcome": "server_unavailable",
        "recovery": "powercontext doctor",
    }


@pytest.mark.parametrize(
    ("responder", "diagnostic"),
    [
        pytest.param(
            _failure_responder(200, b'{"schema":', path=_PREPARE_PATH, truncated="chunked"),
            {"outcome": "server_unavailable", "recovery": "powercontext doctor"},
            id="truncated-chunked-body",
        ),
        pytest.param(
            _failure_responder(200, b'{"schema":', path=_PREPARE_PATH, truncated="content-length"),
            {"outcome": "server_unavailable", "recovery": "powercontext doctor"},
            id="truncated-content-length-body",
        ),
        pytest.param(
            _failure_responder(422, b'{"error":{"code":', path=_PREPARE_PATH, truncated="chunked"),
            {"outcome": "server_unavailable", "recovery": "powercontext doctor"},
            id="truncated-chunked-error-body",
        ),
        pytest.param(
            _failure_responder(422, b'{"error":{"code":', path=_PREPARE_PATH, truncated="content-length"),
            {"outcome": "server_unavailable", "recovery": "powercontext doctor"},
            id="truncated-content-length-error-body",
        ),
        pytest.param(
            _failure_responder(200, b"[" * 100_000, path=_PREPARE_PATH),
            {"outcome": "invalid_response"},
            id="deeply-nested-body",
        ),
        pytest.param(
            _failure_responder(422, b"[" * 100_000, path=_PREPARE_PATH),
            {"outcome": "invalid_response", "http_status": 422},
            id="deeply-nested-error-body",
        ),
        pytest.param(
            _failure_responder(422, b"1" * 5_000, path=_PREPARE_PATH),
            {"outcome": "invalid_response", "http_status": 422},
            id="long-number-error-body",
        ),
        pytest.param(
            _failure_responder(422, b"x" * 1_048_577, path=_PREPARE_PATH),
            {"outcome": "invalid_response"},
            id="oversized-error-body",
        ),
    ],
)
def test_prepared_context_response_that_cannot_be_read_or_decoded_is_reported(
    hook_module: ModuleType,
    loopback: _LoopbackPowerContext,
    tmp_path: Path,
    responder: Callable[[BaseHTTPRequestHandler], None],
    diagnostic: dict[str, object],
) -> None:
    loopback.raw_handler = responder
    output, errors = _run_main(
        hook_module,
        {"hook_event_name": "UserPromptSubmit", "cwd": str(tmp_path), "prompt": "Recall context"},
        settings=hook_module.ClaudeCodePluginSettings(
            server_url=loopback.url,
            capture_prompts=False,
            request_timeout_seconds=10.0,
            http_budget_seconds=10.0,
        ),
    )

    assert errors == ""
    assert json.loads(json.loads(output)["systemMessage"]) == {
        "component": "powercontext.claude_code.recall",
        "event": "context_prepare",
        **diagnostic,
    }


@pytest.mark.parametrize(
    ("responder", "outcome"),
    [
        pytest.param(
            _failure_responder(404, b'{"error":{"code":', truncated="chunked"),
            "server_unavailable",
            id="truncated-chunked-resolution-error-body",
        ),
        pytest.param(
            _failure_responder(404, b'{"error":{"code":', truncated="content-length"),
            "server_unavailable",
            id="truncated-content-length-resolution-error-body",
        ),
        pytest.param(
            _failure_responder(404, b"[" * 100_000), "version_mismatch", id="deeply-nested-resolution-error-body"
        ),
        pytest.param(_failure_responder(404, b"1" * 5_000), "version_mismatch", id="long-number-resolution-error-body"),
        pytest.param(_failure_responder(200, b"[" * 100_000), "invalid_response", id="deeply-nested-resolution-body"),
        pytest.param(_failure_responder(200, b"1" * 5_000), "invalid_response", id="long-number-resolution-body"),
        pytest.param(
            _failure_responder(404, b'{"error":{"code":', path=_BOOTSTRAP_PATH, truncated="chunked"),
            "server_unavailable",
            id="truncated-chunked-bootstrap-error-body",
        ),
        pytest.param(
            _failure_responder(404, b'{"error":{"code":', path=_BOOTSTRAP_PATH, truncated="content-length"),
            "server_unavailable",
            id="truncated-content-length-bootstrap-error-body",
        ),
        pytest.param(
            _failure_responder(200, b'{"schema":', path=_BOOTSTRAP_PATH, truncated="chunked"),
            "server_unavailable",
            id="truncated-chunked-bootstrap-body",
        ),
        pytest.param(
            _failure_responder(200, b'{"schema":', path=_BOOTSTRAP_PATH, truncated="content-length"),
            "server_unavailable",
            id="truncated-content-length-bootstrap-body",
        ),
        pytest.param(
            _failure_responder(200, b"[" * 100_000, path=_BOOTSTRAP_PATH),
            "invalid_response",
            id="deeply-nested-bootstrap-body",
        ),
        pytest.param(
            _failure_responder(200, b"1" * 5_000, path=_BOOTSTRAP_PATH),
            "invalid_response",
            id="long-number-bootstrap-body",
        ),
    ],
)
def test_session_start_clears_the_kept_receipt_when_a_response_cannot_be_read_or_decoded(
    session_start_module: ModuleType,
    loopback: _LoopbackPowerContext,
    tmp_path: Path,
    responder: Callable[[BaseHTTPRequestHandler], None],
    outcome: str,
) -> None:
    session_start_module.CLAUDE_CODE.bootstrap_state.save_receipt("session-a", "scope:test", "bcr_previous")
    loopback.raw_handler = responder
    _, errors = _run_main(
        session_start_module,
        {"hook_event_name": "SessionStart", "session_id": "session-a", "cwd": str(tmp_path), "source": "compact"},
        settings=session_start_module.ClaudeCodePluginSettings(server_url=loopback.url),
    )

    assert json.loads(errors)["outcome"] == outcome
    assert session_start_module.CLAUDE_CODE.bootstrap_state.load_receipt_state("session-a") is None


@pytest.mark.parametrize(
    ("body", "diagnostic"),
    [
        pytest.param(
            b'{"detail":"Not Found"}', {"outcome": "version_mismatch", "http_status": 404}, id="missing-route"
        ),
        pytest.param(
            b'{"error":{"code":"scope_not_found","message":"no such Scope"}}',
            {"outcome": "invalid_response", "http_status": 404, "error_code": "scope_not_found"},
            id="unknown-scope",
        ),
    ],
)
@pytest.mark.parametrize("path", [_RESOLUTION_PATH, _BOOTSTRAP_PATH], ids=["resolution", "bootstrap"])
def test_session_start_classifies_a_404_by_its_error_code(
    session_start_module: ModuleType,
    loopback: _LoopbackPowerContext,
    tmp_path: Path,
    path: str,
    body: bytes,
    diagnostic: dict[str, object],
) -> None:
    loopback.raw_handler = _failure_responder(404, body, path=path)
    _, errors = _run_main(
        session_start_module,
        {"hook_event_name": "SessionStart", "session_id": "session-a", "cwd": str(tmp_path), "source": "startup"},
        settings=session_start_module.ClaudeCodePluginSettings(server_url=loopback.url),
    )

    assert json.loads(errors) == {
        "component": "powercontext.claude_code.bootstrap",
        "event": "context_bootstrap",
        "profile": "powercontext.scope-bootstrap.v1",
        **diagnostic,
    }


def test_failed_session_start_does_not_hold_back_the_next_prompt_diagnostic(
    hook_module: ModuleType,
    session_start_module: ModuleType,
    loopback: _LoopbackPowerContext,
    tmp_path: Path,
) -> None:
    unavailable = b'{"error":{"code":"server_unavailable","message":"unavailable"}}'
    loopback.raw_handler = _failure_responder(503, unavailable)
    settings = hook_module.ClaudeCodePluginSettings(server_url=loopback.url)
    _, session_errors = _run_main(
        session_start_module,
        {"hook_event_name": "SessionStart", "session_id": "session-a", "cwd": str(tmp_path), "source": "startup"},
        settings=settings,
    )
    output, _ = _run_main(
        hook_module,
        {
            "hook_event_name": "UserPromptSubmit",
            "session_id": "session-a",
            "cwd": str(tmp_path),
            "prompt": "Recall context",
        },
        settings=settings,
    )

    assert json.loads(session_errors)["outcome"] == "server_unavailable"
    assert json.loads(json.loads(output)["systemMessage"])["outcome"] == "server_unavailable"


def test_recall_and_capture_share_one_http_deadline(
    hook_module: ModuleType,
    loopback: _LoopbackPowerContext,
) -> None:
    """When recall consumes the shared HTTP budget, capture must observe the expired deadline."""

    def slow_prepare(_body: dict[str, Any], _headers: dict[str, str]) -> tuple[int, bytes]:
        time.sleep(0.12)
        return _json_response(200, _prepared())

    loopback.routes[_PREPARE_PATH] = slow_prepare

    output, _ = _run_main(
        hook_module,
        {"hook_event_name": "UserPromptSubmit", "cwd": "/workspace/project", "prompt": "Use one wall-clock budget"},
        settings=hook_module.ClaudeCodePluginSettings(
            server_url=loopback.url,
            request_timeout_seconds=1.0,
            http_budget_seconds=0.1,
        ),
    )

    assert loopback.json_requests(_CAPTURE_PATH) == []
    assert json.loads(json.loads(output)["systemMessage"])["outcome"] == "server_unavailable"


def test_prompt_capture_can_be_disabled(
    hook_module: ModuleType,
    loopback: _LoopbackPowerContext,
) -> None:
    loopback.set_prepare(_prepared(None, status="empty"))

    output, _ = _run_main(
        hook_module,
        {"hook_event_name": "UserPromptSubmit", "cwd": "/workspace/project", "prompt": "Do not capture this"},
        settings=hook_module.ClaudeCodePluginSettings(server_url=loopback.url, capture_prompts=False),
    )

    guidance = json.loads(output)["hookSpecificOutput"]["additionalContext"]
    assert "record_task_outcome" in guidance
    assert "\n\n" not in guidance
    assert loopback.json_requests(_CAPTURE_PATH) == []


def test_capture_prompt_is_idempotent_and_is_not_a_task_outcome(
    hook_module: ModuleType,
    loopback: _LoopbackPowerContext,
) -> None:
    payload: dict[str, object] = {
        "hook_event_name": "UserPromptSubmit",
        "cwd": "/workspace/project",
        "prompt": "Keep the Source pipeline.",
        "session_id": "session-1",
        "prompt_id": "prompt-2",
    }
    settings = hook_module.ClaudeCodePluginSettings(server_url=loopback.url)

    _run_main(hook_module, payload, settings=settings)
    _run_main(hook_module, payload, settings=settings)

    captured = loopback.json_requests(_CAPTURE_PATH)
    assert len(captured) == 2
    assert captured[0] == captured[1]
    request = captured[0]
    source_id = request["source_id"]
    metadata = request["metadata"]
    assert isinstance(source_id, str)
    assert source_id.startswith("claude-code-user-prompt:")
    assert metadata == {
        "origin": "claude-code",
        "event": "user_prompt_submit",
        "cwd": "/workspace/project",
        "session_id": "session-1",
        "prompt_id": "prompt-2",
    }
    assert "kind" not in metadata


@pytest.mark.parametrize(
    ("status", "body", "outcome"),
    [
        (401, b'{"error":{"code":"authentication_required","message":"missing"}}', "authentication_failed"),
        (404, b'{"detail":"Not Found"}', "version_mismatch"),
        (503, b'{"error":{"code":"server_unavailable","message":"unavailable"}}', "server_unavailable"),
    ],
)
def test_http_failures_are_non_blocking_and_content_free(
    hook_module: ModuleType,
    loopback: _LoopbackPowerContext,
    status: int,
    body: bytes,
    outcome: str,
) -> None:
    loopback.set_scope("secret-scope")
    loopback.routes[_PREPARE_PATH] = lambda _body, _headers: (status, body)

    output, errors = _run_main(
        hook_module,
        {"hook_event_name": "UserPromptSubmit", "cwd": "/workspace/project", "prompt": "secret-query"},
        settings=hook_module.ClaudeCodePluginSettings(server_url=loopback.url, capture_prompts=False),
    )

    assert errors == ""
    system_message = json.loads(output)["systemMessage"]
    diagnostic = json.loads(system_message)
    assert diagnostic["outcome"] == outcome
    assert diagnostic["http_status"] == status
    if outcome == "server_unavailable":
        assert diagnostic["recovery"] == "powercontext doctor"
    assert "secret" not in system_message
    assert "secret-query" not in output
    assert "secret-scope" not in output
    assert "secret" not in errors


@pytest.mark.parametrize(
    ("status", "code"),
    [(404, "invalid_request"), (409, "scope_conflict"), (422, "invalid_request")],
)
def test_context_prepare_domain_errors_remain_visible(
    hook_module: ModuleType,
    loopback: _LoopbackPowerContext,
    status: int,
    code: str,
) -> None:
    loopback.routes[_PREPARE_PATH] = lambda _body, _headers: _json_response(
        status, {"error": {"code": code, "message": "bad request"}}
    )

    output, errors = _run_main(
        hook_module,
        {"hook_event_name": "UserPromptSubmit", "cwd": "/workspace/project", "prompt": "query"},
        settings=hook_module.ClaudeCodePluginSettings(server_url=loopback.url, capture_prompts=False),
    )

    assert errors == ""
    assert json.loads(json.loads(output)["systemMessage"]) == {
        "component": "powercontext.claude_code.recall",
        "event": "context_prepare",
        "outcome": "invalid_response",
        "http_status": status,
        "error_code": code,
    }


@pytest.mark.parametrize(
    ("status", "code"),
    [(404, "source_not_found"), (409, "source_conflict"), (422, "invalid_request")],
)
def test_capture_domain_errors_remain_visible_as_automatic_failures(
    hook_module: ModuleType,
    loopback: _LoopbackPowerContext,
    status: int,
    code: str,
) -> None:
    loopback.routes[_CAPTURE_PATH] = lambda _body, _headers: _json_response(
        status, {"error": {"code": code, "message": "capture domain error"}}
    )

    output, errors = _run_main(
        hook_module,
        {"hook_event_name": "UserPromptSubmit", "cwd": "/workspace/project", "prompt": "Recall despite a domain error"},
        settings=hook_module.ClaudeCodePluginSettings(server_url=loopback.url),
    )

    result = json.loads(output)
    assert result["hookSpecificOutput"]["additionalContext"].partition("\n\n")[2] == "prepared context"
    assert json.loads(result["systemMessage"]) == {
        "component": "powercontext.claude_code.recall",
        "event": "capture_source",
        "outcome": "invalid_response",
        "http_status": status,
        "error_code": code,
    }
    assert errors == ""


def test_flush_domain_error_remains_visible_as_an_automatic_failure(
    hook_module: ModuleType,
    loopback: _LoopbackPowerContext,
) -> None:
    loopback.routes[_FLUSH_PATH] = lambda _body, _headers: _json_response(
        422, {"error": {"code": "invalid_request", "message": "bad flush"}}
    )

    output, errors = _run_main(
        hook_module,
        {"hook_event_name": "UserPromptSubmit", "cwd": "/workspace/project", "prompt": "Recall before flushing"},
        settings=hook_module.ClaudeCodePluginSettings(server_url=loopback.url, flush_on_capture=True),
    )

    result = json.loads(output)
    assert json.loads(result["systemMessage"]) == {
        "component": "powercontext.claude_code.recall",
        "event": "flush_memory",
        "outcome": "invalid_response",
        "http_status": 422,
        "error_code": "invalid_request",
    }
    assert errors == ""


def test_unknown_schema_is_not_injected(
    hook_module: ModuleType,
    loopback: _LoopbackPowerContext,
) -> None:
    response = _prepared("do-not-log")
    response["schema"] = "powercontext.prepared-context.v2"
    loopback.set_scope("secret-scope")
    loopback.set_prepare(response)

    output, errors = _run_main(
        hook_module,
        {"hook_event_name": "UserPromptSubmit", "cwd": "/workspace/project", "prompt": "secret-query"},
        settings=hook_module.ClaudeCodePluginSettings(server_url=loopback.url, capture_prompts=False),
    )

    parsed = json.loads(output)
    assert json.loads(parsed["systemMessage"])["outcome"] == "invalid_response"
    assert "do-not-log" not in output
    assert "secret" not in parsed["systemMessage"]
    assert "secret-query" not in output
    assert "secret-scope" not in output
    assert "secret" not in errors


def test_hook_refuses_redirects(
    hook_module: ModuleType,
    loopback: _LoopbackPowerContext,
) -> None:
    target_headers: list[dict[str, str]] = []

    class TargetHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            target_headers.append(dict(self.headers))
            self.send_response(200)
            self.end_headers()

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            pass

    with _serve(TargetHandler) as target_url:

        def redirect_handler(handler: BaseHTTPRequestHandler) -> None:
            handler.rfile.read(int(handler.headers.get("Content-Length", "0")))
            handler.send_response(302)
            handler.send_header("Location", f"{target_url}/stolen")
            handler.end_headers()

        loopback.raw_handler = redirect_handler
        output, _ = _run_main(
            hook_module,
            {"hook_event_name": "UserPromptSubmit", "cwd": "/workspace/project", "prompt": "Do not follow redirect"},
            settings=hook_module.ClaudeCodePluginSettings(
                server_url=loopback.url,
                authorization="Bearer secret-token",
                capture_prompts=False,
            ),
        )

    assert target_headers == []
    assert json.loads(json.loads(output)["systemMessage"])["event"] == "scope_resolve"


def test_hook_aborts_a_slow_http_error_response(
    hook_module: ModuleType,
    loopback: _LoopbackPowerContext,
) -> None:
    loopback.raw_handler = _slow_error_responder(422, b'{"error":{"code":"invalid_request","message":"slow"}}')
    started = time.monotonic()
    output, _ = _run_main(
        hook_module,
        {"hook_event_name": "UserPromptSubmit", "cwd": "/workspace/project", "prompt": "Slow error"},
        settings=hook_module.ClaudeCodePluginSettings(
            server_url=loopback.url,
            capture_prompts=False,
            request_timeout_seconds=1.0,
            http_budget_seconds=0.1,
        ),
    )

    assert time.monotonic() - started < 0.5
    assert json.loads(json.loads(output)["systemMessage"])["outcome"] == "server_unavailable"


def test_hook_error_body_reads_share_one_deadline(
    hook_module: ModuleType,
    prompt_flow: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    elapsed = 0.0
    content = b'{"error":{"code":"invalid_request","message":"slow"}}'

    class SlowErrorBody(io.BytesIO):
        def read(self, size: int | None = -1, /) -> bytes:
            nonlocal elapsed
            chunk = super().read(min(size, 1) if size is not None and size >= 0 else 1)
            elapsed += 0.02
            return chunk

    body = SlowErrorBody(content)
    error = HTTPError("http://127.0.0.1/v1/context/prepare", 422, "invalid request", Message(), body)

    def open_error(*args: Any, **kwargs: Any) -> None:
        raise error

    # Advance only transport time so scheduler pauses cannot masquerade as
    # deadline overruns. The separate HTTP test covers urllib's real error path.
    monkeypatch.setattr(prompt_flow, "resolve_scope_id", lambda *_args, **_kwargs: "project:test")
    monkeypatch.setattr(prompt_flow, "monotonic", lambda: elapsed)
    monkeypatch.setattr(prompt_flow, "open_bounded", open_error)
    settings = hook_module.ClaudeCodePluginSettings(
        request_timeout_seconds=1.0,
        http_budget_seconds=0.1,
        capture_prompts=False,
    )
    event = prompt_flow.UserPromptEvent(prompt="Slow error", cwd="/workspace/project", session_id=None, prompt_id=None)
    submitted = prompt_flow.run_user_prompt_submit(
        hook_module.CLAUDE_CODE, event, settings.prompt_settings(), deadline=0.1
    )

    assert submitted is not None
    assert submitted.diagnostics[0]["outcome"] == "server_unavailable"
    assert elapsed == pytest.approx(0.1)
    assert body.tell() < len(content)
