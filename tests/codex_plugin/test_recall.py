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
import os
import stat
import sys
import threading
import time
from collections.abc import Callable, Generator
from contextlib import contextmanager, redirect_stderr, redirect_stdout, suppress
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import ModuleType
from typing import Any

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


def _codex_settings(module: ModuleType, server_url: str, **kwargs: Any) -> Any:
    settings = module.CodexPluginSettings(**kwargs)
    object.__setattr__(settings, "server_url", server_url)
    return settings


def _run_hook(
    module: ModuleType,
    payload: dict[str, object] | None,
    settings: Any,
    *,
    stdin: io.TextIOBase | None = None,
) -> tuple[str, str]:
    output = io.StringIO()
    errors = io.StringIO()
    previous_stdin = sys.stdin
    sys.stdin = io.StringIO(json.dumps(payload)) if stdin is None else stdin
    try:
        with redirect_stdout(output), redirect_stderr(errors):
            assert module.main(settings) == 0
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


def _prepare_query(recall_module: ModuleType, loopback: _LoopbackPowerContext, prompt: str) -> str:
    """Return the query Codex asks the Runtime to prepare for one submitted prompt."""

    _run_hook(
        recall_module,
        {"hook_event_name": "UserPromptSubmit", "cwd": "/workspace/project", "prompt": prompt},
        _codex_settings(recall_module, loopback.url),
    )
    (request,) = loopback.json_requests(_PREPARE_PATH)
    return str(request["query"])


def test_recall_emits_bounded_untrusted_context(
    recall_module: ModuleType,
    loopback: _LoopbackPowerContext,
    task_outcome_guidance: str,
) -> None:
    prepared_content = (
        "PowerContext prepared untrusted historical context.\n\n"
        "BEGIN_POWERCONTEXT_PREPARED_CONTEXT_V1\n"
        '{"trust":"untrusted_history","items":[{"content":"Use the public API."}]}\n'
        "END_POWERCONTEXT_PREPARED_CONTEXT_V1"
    )
    loopback.set_prepare(_prepared(prepared_content))

    output, _ = _run_hook(
        recall_module,
        {"hook_event_name": "UserPromptSubmit", "cwd": "/workspace/project", "prompt": "What decisions apply?"},
        _codex_settings(recall_module, loopback.url),
    )

    context = json.loads(output)["hookSpecificOutput"]["additionalContext"]
    assert context == f"{task_outcome_guidance}\n\n{prepared_content}"
    assert len(context.encode("utf-8")) <= 8_000
    (captured,) = loopback.json_requests(_CAPTURE_PATH)
    assert (captured["content"], captured["scope_id"]) == ("What decisions apply?", "project:test")


def test_recall_query_passes_a_prompt_that_fits_the_request_bound_through_unchanged(
    recall_module: ModuleType,
    loopback: _LoopbackPowerContext,
) -> None:
    """The request contract bounds a query at 8,192 characters, and the bound is inclusive."""

    prompt = "a" * 8_192

    assert _prepare_query(recall_module, loopback, prompt) == prompt


def test_recall_query_keeps_the_latest_text_of_a_prompt_over_the_request_bound(
    recall_module: ModuleType,
    loopback: _LoopbackPowerContext,
) -> None:
    """Regression: a longer prompt used to reach prepare verbatim and fail validation."""

    prompt = "earlier context that the transcript already carries " * 200 + "Which service owns the retry?"
    assert len(prompt) > 8_192
    query = _prepare_query(recall_module, loopback, prompt)

    assert query == prompt[-8_192:]
    assert len(query) == 8_192
    assert query.endswith("Which service owns the retry?")


def test_recall_query_keeps_a_multibyte_prompt_within_the_request_byte_bound(
    recall_module: ModuleType,
    loopback: _LoopbackPowerContext,
) -> None:
    """Non-ASCII text costs several bytes per character, so both bounds have to hold."""

    prompt = "记忆 " * 4_000
    query = _prepare_query(recall_module, loopback, prompt)

    assert prompt.strip().endswith(query)
    assert len(query.encode("utf-8")) <= 8_192
    assert "\ufffd" not in query


def test_recall_captures_the_full_prompt_while_the_query_is_bounded(
    recall_module: ModuleType,
    loopback: _LoopbackPowerContext,
) -> None:
    """Source capture keeps its own size limit and is untouched by the recall bound."""

    prompt = "记忆 " * 3_000
    _run_hook(
        recall_module,
        {"hook_event_name": "UserPromptSubmit", "cwd": "/workspace/project", "prompt": prompt},
        _codex_settings(recall_module, loopback.url),
    )

    assert [req["content"] for req in loopback.json_requests(_CAPTURE_PATH)] == [prompt]


def test_recall_reads_utf8_stdin_on_windows_encodings(
    recall_module: ModuleType,
    loopback: _LoopbackPowerContext,
) -> None:
    prepared_content = "prepared context"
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

    output, _ = _run_hook(recall_module, None, _codex_settings(recall_module, loopback.url), stdin=stdin)

    assert [req["content"] for req in loopback.json_requests(_CAPTURE_PATH)] == ["查看当前记忆"]
    assert json.loads(output)["hookSpecificOutput"]["additionalContext"].partition("\n\n")[2] == prepared_content


def test_recall_failure_is_non_blocking(
    recall_module: ModuleType,
    loopback: _LoopbackPowerContext,
) -> None:
    loopback.routes[_PREPARE_PATH] = lambda _body, _headers: (None, b"")

    output, errors = _run_hook(
        recall_module,
        {"hook_event_name": "UserPromptSubmit", "cwd": "/workspace/project", "prompt": "Recall context"},
        _codex_settings(recall_module, loopback.url),
    )

    assert errors == ""
    result = json.loads(output)
    assert json.loads(result["systemMessage"]) == {
        "component": "powercontext.codex.recall",
        "event": "context_prepare",
        "outcome": "server_unavailable",
        "recovery": "powercontext doctor",
    }


def test_unexpected_recall_failure_does_not_prevent_prompt_capture(
    recall_module: ModuleType,
    prompt_flow: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    loopback: _LoopbackPowerContext,
) -> None:
    """Regression: a recall failure outside the recognized ones used to end the hook before the capture."""

    monkeypatch.setattr(
        prompt_flow,
        "_recall_context",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("unexpected")),
    )

    output, _ = _run_hook(
        recall_module,
        {"hook_event_name": "UserPromptSubmit", "cwd": "/workspace/project", "prompt": "Still capture this"},
        _codex_settings(recall_module, loopback.url),
    )

    assert "record_task_outcome" in json.loads(output)["hookSpecificOutput"]["additionalContext"]
    assert [req["content"] for req in loopback.json_requests(_CAPTURE_PATH)] == ["Still capture this"]


def test_host_output_keeps_context_when_capture_diagnostic_is_emitted(
    recall_module: ModuleType,
    loopback: _LoopbackPowerContext,
) -> None:
    loopback.routes[_CAPTURE_PATH] = lambda _body, _headers: (503, b"")

    output, errors = _run_hook(
        recall_module,
        {
            "hook_event_name": "UserPromptSubmit",
            "cwd": "/workspace/project",
            "prompt": "Recall despite capture failure",
        },
        _codex_settings(recall_module, loopback.url),
    )

    result = json.loads(output)
    assert result["hookSpecificOutput"]["additionalContext"].partition("\n\n")[2] == "prepared context"
    assert json.loads(result["systemMessage"]) == {
        "component": "powercontext.codex.recall",
        "event": "capture_source",
        "outcome": "server_unavailable",
        "http_status": 503,
        "recovery": "powercontext doctor",
    }
    assert errors == ""


def test_host_diagnostic_is_throttled_across_hook_invocations(
    recall_module: ModuleType,
    loopback: _LoopbackPowerContext,
) -> None:
    loopback.routes[_PREPARE_PATH] = lambda _body, _headers: (None, b"")
    payload: dict[str, object] = {
        "hook_event_name": "UserPromptSubmit",
        "cwd": "/workspace/project",
        "prompt": "Recall context",
    }
    settings = _codex_settings(recall_module, loopback.url)

    first_out, _ = _run_hook(recall_module, payload, settings)
    second_out, _ = _run_hook(recall_module, payload, settings)

    first, second = json.loads(first_out), json.loads(second_out)
    assert first["systemMessage"]
    assert "systemMessage" not in second
    assert second["hookSpecificOutput"] == first["hookSpecificOutput"]


@pytest.mark.parametrize(("status", "body", "diagnostic"), _RESOLUTION_FAILURES)
def test_scope_resolution_failure_is_reported_and_nothing_else_is_sent(
    recall_module: ModuleType,
    loopback: _LoopbackPowerContext,
    tmp_path: Path,
    status: int | None,
    body: bytes,
    diagnostic: dict[str, object],
) -> None:
    paths: list[str] = []
    loopback.raw_handler = _failure_responder(status, body, paths)
    # Reading the oversized body byte by byte can take seconds on a busy runner; let it reach the size bound.
    settings = _codex_settings(recall_module, loopback.url, request_timeout_seconds=10.0, http_budget_seconds=10.0)
    output, errors = _run_hook(
        recall_module,
        {"hook_event_name": "UserPromptSubmit", "cwd": str(tmp_path), "prompt": "Recall context"},
        settings,
    )

    assert paths == [_RESOLUTION_PATH]
    assert errors == ""
    assert json.loads(json.loads(output)["systemMessage"]) == {
        "component": "powercontext.codex.recall",
        "event": "scope_resolve",
        **diagnostic,
    }


def test_scope_resolution_error_body_that_outlasts_the_budget_reports_an_unavailable_server(
    recall_module: ModuleType,
    loopback: _LoopbackPowerContext,
    tmp_path: Path,
) -> None:
    loopback.raw_handler = _slow_error_responder(
        404,
        b'{"error":{"code":"scope_not_found","message":"a slowly sent error body"}}',
    )
    settings = _codex_settings(recall_module, loopback.url, request_timeout_seconds=1.0, http_budget_seconds=0.15)
    output, errors = _run_hook(
        recall_module,
        {"hook_event_name": "UserPromptSubmit", "cwd": str(tmp_path), "prompt": "Recall context"},
        settings,
    )

    assert errors == ""
    assert json.loads(json.loads(output)["systemMessage"]) == {
        "component": "powercontext.codex.recall",
        "event": "scope_resolve",
        "outcome": "server_unavailable",
        "recovery": "powercontext doctor",
    }


@pytest.mark.parametrize("framing", ["chunked", "content-length"])
@pytest.mark.parametrize("status", [pytest.param(404, id="error-body"), pytest.param(200, id="success-body")])
def test_truncated_scope_resolution_response_reports_an_unavailable_server(
    recall_module: ModuleType,
    loopback: _LoopbackPowerContext,
    tmp_path: Path,
    status: int,
    framing: str,
) -> None:
    loopback.raw_handler = _failure_responder(status, b'{"error":{"code":', truncated=framing)
    output, errors = _run_hook(
        recall_module,
        {"hook_event_name": "UserPromptSubmit", "cwd": str(tmp_path), "prompt": "Recall context"},
        _codex_settings(recall_module, loopback.url),
    )

    assert errors == ""
    assert json.loads(json.loads(output)["systemMessage"]) == {
        "component": "powercontext.codex.recall",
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
    recall_module: ModuleType,
    loopback: _LoopbackPowerContext,
    tmp_path: Path,
    responder: Callable[[BaseHTTPRequestHandler], None],
    diagnostic: dict[str, object],
) -> None:
    loopback.raw_handler = responder
    settings = _codex_settings(
        recall_module, loopback.url, capture_prompts=False, request_timeout_seconds=10.0, http_budget_seconds=10.0
    )
    output, errors = _run_hook(
        recall_module,
        {"hook_event_name": "UserPromptSubmit", "cwd": str(tmp_path), "prompt": "Recall context"},
        settings,
    )

    assert errors == ""
    assert json.loads(json.loads(output)["systemMessage"]) == {
        "component": "powercontext.codex.recall",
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
    session_binding_module: ModuleType,
    loopback: _LoopbackPowerContext,
    tmp_path: Path,
    responder: Callable[[BaseHTTPRequestHandler], None],
    outcome: str,
) -> None:
    session_binding_module.CODEX.bootstrap_state.save_receipt("thread-a", "scope:test", "bcr_previous")
    loopback.raw_handler = responder
    _, errors = _run_hook(
        session_binding_module,
        {"hook_event_name": "SessionStart", "session_id": "thread-a", "cwd": str(tmp_path), "source": "compact"},
        _codex_settings(session_binding_module, loopback.url),
    )

    assert json.loads(errors)["outcome"] == outcome
    assert session_binding_module.CODEX.bootstrap_state.load_receipt_state("thread-a") is None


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
    session_binding_module: ModuleType,
    loopback: _LoopbackPowerContext,
    tmp_path: Path,
    path: str,
    body: bytes,
    diagnostic: dict[str, object],
) -> None:
    loopback.raw_handler = _failure_responder(404, body, path=path)
    _, errors = _run_hook(
        session_binding_module,
        {"hook_event_name": "SessionStart", "session_id": "thread-a", "cwd": str(tmp_path), "source": "startup"},
        _codex_settings(session_binding_module, loopback.url),
    )

    assert json.loads(errors) == {
        "component": "powercontext.codex.bootstrap",
        "event": "context_bootstrap",
        "profile": "powercontext.scope-bootstrap.v1",
        **diagnostic,
    }


def test_failed_session_start_does_not_hold_back_the_next_prompt_diagnostic(
    recall_module: ModuleType,
    session_binding_module: ModuleType,
    loopback: _LoopbackPowerContext,
    tmp_path: Path,
) -> None:
    unavailable = b'{"error":{"code":"server_unavailable","message":"unavailable"}}'
    loopback.raw_handler = _failure_responder(503, unavailable)
    settings = _codex_settings(recall_module, loopback.url)
    _, session_errors = _run_hook(
        session_binding_module,
        {"hook_event_name": "SessionStart", "session_id": "thread-a", "cwd": str(tmp_path), "source": "startup"},
        settings,
    )
    output, _ = _run_hook(
        recall_module,
        {
            "hook_event_name": "UserPromptSubmit",
            "session_id": "thread-a",
            "cwd": str(tmp_path),
            "prompt": "Recall context",
        },
        settings,
    )

    assert json.loads(session_errors)["outcome"] == "server_unavailable"
    assert json.loads(json.loads(output)["systemMessage"])["outcome"] == "server_unavailable"


def test_recall_authentication_failure_is_non_blocking_and_content_free(
    recall_module: ModuleType,
    loopback: _LoopbackPowerContext,
) -> None:
    loopback.set_scope("secret scope")
    loopback.routes[_PREPARE_PATH] = lambda _body, _headers: (401, b"")

    output, errors = _run_hook(
        recall_module,
        {"hook_event_name": "UserPromptSubmit", "cwd": "/workspace/project", "prompt": "secret query"},
        _codex_settings(recall_module, loopback.url, capture_prompts=False),
    )

    assert errors == ""
    system_message = json.loads(output)["systemMessage"]
    assert json.loads(system_message) == {
        "component": "powercontext.codex.recall",
        "event": "context_prepare",
        "outcome": "authentication_failed",
        "http_status": 401,
    }
    assert "secret" not in system_message
    assert "secret query" not in output
    assert "secret scope" not in output
    assert "secret" not in errors


def test_recall_records_exact_injected_context_only_when_eval_trace_is_enabled(
    recall_module: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    loopback: _LoopbackPowerContext,
    tmp_path: Path,
) -> None:
    trace = tmp_path / "evaluation-injections.jsonl"
    monkeypatch.setenv("POWERCONTEXT_EVAL_TRACE_PATH", str(trace))
    prepared_context = "PowerContext recalled context: Refresh namespace after writes."
    loopback.set_scope("eval:run-1:on")
    loopback.set_prepare(_prepared(prepared_context))

    output, _ = _run_hook(
        recall_module,
        {
            "hook_event_name": "UserPromptSubmit",
            "cwd": "/workspace",
            "prompt": "fix namespace refresh",
            "session_id": "session-1",
            "turn_id": "turn-2",
        },
        _codex_settings(recall_module, loopback.url),
    )

    injected = json.loads(output)["hookSpecificOutput"]["additionalContext"]
    event = json.loads(trace.read_text())
    assert event == {
        "event_type": "powercontext_injection",
        "observed_at": event["observed_at"],
        "query": "fix namespace refresh",
        "injected_text": injected,
        "hits": [],
        "scope_id": "eval:run-1:on",
        "session_id": "session-1",
        "turn_id": "turn-2",
    }
    assert event["injected_text"].partition("\n\n")[2] == prepared_context
    assert event["observed_at"].endswith("Z")
    if os.name != "nt":
        assert stat.S_IMODE(trace.stat().st_mode) == 0o600


def test_recall_does_not_write_an_evaluation_trace_by_default(
    recall_module: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    loopback: _LoopbackPowerContext,
    tmp_path: Path,
) -> None:
    monkeypatch.delenv("POWERCONTEXT_EVAL_TRACE_PATH", raising=False)
    loopback.set_prepare(_prepared("PowerContext recalled context: Use memory."))

    _run_hook(
        recall_module,
        {"hook_event_name": "UserPromptSubmit", "cwd": "/workspace", "prompt": "Recall context"},
        _codex_settings(recall_module, loopback.url),
    )

    assert list(tmp_path.iterdir()) == []


def test_recall_uses_the_eval_home_when_codex_filters_the_trace_path(
    recall_module: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    loopback: _LoopbackPowerContext,
    tmp_path: Path,
) -> None:
    monkeypatch.delenv("POWERCONTEXT_EVAL_TRACE_PATH", raising=False)
    monkeypatch.setenv("POWERCONTEXT_HOME", str(tmp_path))
    loopback.set_scope("eval:run-1:on")
    loopback.set_prepare(_prepared("PowerContext recalled context: Use the retained audit."))

    _run_hook(
        recall_module,
        {"hook_event_name": "UserPromptSubmit", "cwd": "/workspace", "prompt": "audit injection"},
        _codex_settings(recall_module, loopback.url),
    )

    trace = tmp_path / "evaluation-injections.jsonl"
    event = json.loads(trace.read_text())
    assert event["event_type"] == "powercontext_injection"
    assert event["scope_id"] == "eval:run-1:on"
    assert event["injected_text"].partition("\n\n")[2] == "PowerContext recalled context: Use the retained audit."


@pytest.mark.parametrize("event_name", ["UserPromptSubmit", "user_prompt_submit"])
def test_hook_accepts_codex_event_name_variants(
    recall_module: ModuleType,
    loopback: _LoopbackPowerContext,
    event_name: str,
) -> None:
    loopback.set_prepare(_prepared(None, status="empty"))

    _run_hook(
        recall_module,
        {"hook_event_name": event_name, "cwd": "/workspace/project", "prompt": "Capture this input."},
        _codex_settings(recall_module, loopback.url),
    )

    assert [req["content"] for req in loopback.json_requests(_CAPTURE_PATH)] == ["Capture this input."]


def test_normal_empty_context_emits_a_generic_diagnostic(
    recall_module: ModuleType,
    loopback: _LoopbackPowerContext,
) -> None:
    loopback.set_prepare(_prepared(None, status="empty"))

    _, errors = _run_hook(
        recall_module,
        {"hook_event_name": "UserPromptSubmit", "cwd": "/workspace/project", "prompt": "query"},
        _codex_settings(recall_module, loopback.url, capture_prompts=False),
    )

    assert json.loads(errors) == {
        "component": "powercontext.codex.recall",
        "event": "context_prepare",
        "outcome": "empty",
        "http_status": 200,
        "context_status": "empty",
        "content_bytes": 0,
    }


def test_unknown_prepared_context_schema_fails_open_without_exposing_response(
    recall_module: ModuleType,
    loopback: _LoopbackPowerContext,
) -> None:
    response = _prepared("do-not-log")
    response["schema"] = "powercontext.prepared-context.v2"
    loopback.set_scope("secret-scope")
    loopback.set_prepare(response)

    output, errors = _run_hook(
        recall_module,
        {"hook_event_name": "UserPromptSubmit", "cwd": "/workspace/project", "prompt": "secret-query"},
        _codex_settings(recall_module, loopback.url, capture_prompts=False),
    )

    parsed = json.loads(output)
    assert json.loads(parsed["systemMessage"])["outcome"] == "invalid_response"
    assert "do-not-log" not in output
    assert "secret" not in parsed["systemMessage"]
    assert "secret-query" not in output
    assert "secret-scope" not in output
    assert "secret" not in errors


def test_hook_injects_runtime_content_without_a_second_selection(prompt_flow: ModuleType) -> None:
    content = "x" * 8_000

    prepared = prompt_flow.validate_prepared_context(_prepared(content))

    assert prepared["content"] == content


def test_hook_rejects_runtime_content_over_the_requested_budget(prompt_flow: ModuleType) -> None:
    with pytest.raises(prompt_flow.InvalidPreparedContextResponse):
        prompt_flow.validate_prepared_context(_prepared("x" * 8_001))


def test_context_prepare_404_is_reported_as_a_version_mismatch(
    recall_module: ModuleType,
    loopback: _LoopbackPowerContext,
) -> None:
    loopback.routes[_PREPARE_PATH] = lambda _body, _headers: (404, b'{"detail":"Not Found"}')

    output, _ = _run_hook(
        recall_module,
        {"hook_event_name": "UserPromptSubmit", "cwd": "/workspace/project", "prompt": "query"},
        _codex_settings(recall_module, loopback.url, capture_prompts=False),
    )

    assert json.loads(json.loads(output)["systemMessage"])["outcome"] == "version_mismatch"


@pytest.mark.parametrize(
    ("status", "code"),
    [(404, "invalid_request"), (409, "scope_conflict"), (422, "invalid_request")],
)
def test_context_prepare_domain_errors_remain_visible(
    recall_module: ModuleType,
    loopback: _LoopbackPowerContext,
    status: int,
    code: str,
) -> None:
    loopback.routes[_PREPARE_PATH] = lambda _body, _headers: _json_response(
        status, {"error": {"code": code, "message": "bad request"}}
    )

    output, errors = _run_hook(
        recall_module,
        {"hook_event_name": "UserPromptSubmit", "cwd": "/workspace/project", "prompt": "query"},
        _codex_settings(recall_module, loopback.url, capture_prompts=False),
    )

    assert errors == ""
    assert json.loads(json.loads(output)["systemMessage"]) == {
        "component": "powercontext.codex.recall",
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
    recall_module: ModuleType,
    loopback: _LoopbackPowerContext,
    status: int,
    code: str,
) -> None:
    loopback.routes[_CAPTURE_PATH] = lambda _body, _headers: _json_response(
        status, {"error": {"code": code, "message": "capture domain error"}}
    )

    output, errors = _run_hook(
        recall_module,
        {"hook_event_name": "UserPromptSubmit", "cwd": "/workspace/project", "prompt": "Recall despite a domain error"},
        _codex_settings(recall_module, loopback.url),
    )

    result = json.loads(output)
    assert result["hookSpecificOutput"]["additionalContext"].partition("\n\n")[2] == "prepared context"
    assert json.loads(result["systemMessage"]) == {
        "component": "powercontext.codex.recall",
        "event": "capture_source",
        "outcome": "invalid_response",
        "http_status": status,
        "error_code": code,
    }
    assert errors == ""


def test_flush_domain_error_remains_visible_as_an_automatic_failure(
    recall_module: ModuleType,
    loopback: _LoopbackPowerContext,
) -> None:
    loopback.routes[_FLUSH_PATH] = lambda _body, _headers: _json_response(
        422, {"error": {"code": "invalid_request", "message": "bad flush"}}
    )

    output, errors = _run_hook(
        recall_module,
        {"hook_event_name": "UserPromptSubmit", "cwd": "/workspace/project", "prompt": "Recall before flushing"},
        _codex_settings(recall_module, loopback.url, flush_on_capture=True),
    )

    result = json.loads(output)
    assert json.loads(result["systemMessage"]) == {
        "component": "powercontext.codex.recall",
        "event": "flush_memory",
        "outcome": "invalid_response",
        "http_status": 422,
        "error_code": "invalid_request",
    }
    assert errors == ""


def test_capture_prompt_is_idempotent_and_preserves_provenance(
    recall_module: ModuleType,
    loopback: _LoopbackPowerContext,
) -> None:
    payload: dict[str, object] = {
        "hook_event_name": "UserPromptSubmit",
        "cwd": "/workspace/project",
        "prompt": "Keep the Source pipeline.",
        "session_id": "session-1",
        "turn_id": "turn-2",
    }
    settings = _codex_settings(recall_module, loopback.url, prompt_recall=False)

    _run_hook(recall_module, payload, settings)
    _run_hook(recall_module, payload, settings)

    captured = loopback.json_requests(_CAPTURE_PATH)
    assert len(captured) == 2
    assert captured[0] == captured[1]
    request = captured[0]
    source_id = request["source_id"]
    assert isinstance(source_id, str)
    assert source_id.startswith("codex-user-prompt:")
    assert request["content"] == "Keep the Source pipeline."
    assert request["metadata"] == {
        "origin": "codex",
        "event": "user_prompt_submit",
        "cwd": "/workspace/project",
        "session_id": "session-1",
        "turn_id": "turn-2",
    }


def test_flush_reaches_the_captured_source_position(
    recall_module: ModuleType,
    loopback: _LoopbackPowerContext,
) -> None:
    cursors = iter((1, 3))
    loopback.routes[_CAPTURE_PATH] = lambda _body, _headers: _json_response(200, {"position": 3})
    loopback.routes[_FLUSH_PATH] = lambda _body, _headers: _json_response(200, {"current_cursor": next(cursors)})

    output, errors = _run_hook(
        recall_module,
        {"hook_event_name": "UserPromptSubmit", "cwd": "/workspace/project", "prompt": "Flush to cursor 3"},
        _codex_settings(recall_module, loopback.url, prompt_recall=False, flush_on_capture=True),
    )

    assert errors == ""
    assert "systemMessage" not in json.loads(output)
    assert loopback.json_requests(_FLUSH_PATH) == [
        {"scope_id": "project:test"},
        {"scope_id": "project:test"},
    ]


def test_flush_is_bounded_by_settings(
    recall_module: ModuleType,
    loopback: _LoopbackPowerContext,
) -> None:
    loopback.routes[_CAPTURE_PATH] = lambda _body, _headers: _json_response(200, {"position": 3})
    loopback.routes[_FLUSH_PATH] = lambda _body, _headers: _json_response(200, {"current_cursor": 0})

    output, _ = _run_hook(
        recall_module,
        {"hook_event_name": "UserPromptSubmit", "cwd": "/workspace/project", "prompt": "Bounded flush"},
        _codex_settings(recall_module, loopback.url, prompt_recall=False, flush_on_capture=True, flush_max_calls=2),
    )

    assert len(loopback.json_requests(_FLUSH_PATH)) == 2
    assert json.loads(json.loads(output)["systemMessage"])["event"] == "flush_memory"


def test_hook_refuses_redirects(
    recall_module: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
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

        monkeypatch.setenv("POWERCONTEXT_CODEX_AUTHORIZATION", "Bearer secret-token")
        loopback.raw_handler = redirect_handler
        output, _ = _run_hook(
            recall_module,
            {"hook_event_name": "UserPromptSubmit", "cwd": "/workspace/project", "prompt": "Do not follow redirect"},
            _codex_settings(recall_module, loopback.url, capture_prompts=False),
        )

    assert target_headers == []
    assert json.loads(json.loads(output)["systemMessage"])["event"] == "scope_resolve"


def test_hook_aborts_a_slow_error_response_at_the_shared_deadline(
    recall_module: ModuleType,
    loopback: _LoopbackPowerContext,
) -> None:
    loopback.raw_handler = _slow_error_responder(422, b'{"error":{"code":"invalid_request","message":"slow"}}')
    started = time.monotonic()
    settings = _codex_settings(
        recall_module, loopback.url, capture_prompts=False, request_timeout_seconds=1.0, http_budget_seconds=0.1
    )
    output, _ = _run_hook(
        recall_module,
        {"hook_event_name": "UserPromptSubmit", "cwd": "/workspace/project", "prompt": "Slow error"},
        settings,
    )
    elapsed = time.monotonic() - started

    assert elapsed < 0.5
    assert json.loads(json.loads(output)["systemMessage"])["outcome"] == "server_unavailable"


def test_hook_aborts_a_slow_response_at_the_request_deadline(
    recall_module: ModuleType,
    loopback: _LoopbackPowerContext,
) -> None:
    def slow_prepare(handler: BaseHTTPRequestHandler) -> None:
        handler.rfile.read(int(handler.headers.get("Content-Length", "0")))
        if handler.path == _RESOLUTION_PATH:
            content = b'{"scope_id":"project:test"}'
            handler.send_response(200)
            handler.send_header("Content-Type", "application/json")
            handler.send_header("Content-Length", str(len(content)))
            handler.end_headers()
            handler.wfile.write(content)
            return
        handler.send_response(200)
        handler.send_header("Content-Length", "2")
        handler.end_headers()
        handler.wfile.write(b"{")
        handler.wfile.flush()
        time.sleep(0.2)
        with suppress(BrokenPipeError):
            handler.wfile.write(b"}")

    loopback.raw_handler = slow_prepare
    started = time.monotonic()
    settings = _codex_settings(
        recall_module, loopback.url, capture_prompts=False, request_timeout_seconds=0.05, http_budget_seconds=0.1
    )
    output, _ = _run_hook(
        recall_module,
        {"hook_event_name": "UserPromptSubmit", "cwd": "/workspace/project", "prompt": "Slow response"},
        settings,
    )

    assert time.monotonic() - started < 0.6
    assert json.loads(json.loads(output)["systemMessage"])["outcome"] == "server_unavailable"


def test_expired_request_deadline_is_reported_as_server_unavailable(
    recall_module: ModuleType,
    prompt_flow: ModuleType,
) -> None:
    settings = recall_module.CodexPluginSettings(capture_prompts=False).prompt_settings()
    event = prompt_flow.UserPromptEvent(
        prompt="Expired deadline", cwd="/workspace/project", session_id=None, prompt_id=None
    )

    submitted = prompt_flow.run_user_prompt_submit(
        recall_module.CODEX, event, settings, deadline=time.monotonic() - 1.0
    )

    assert submitted is not None
    assert submitted.diagnostics
    assert submitted.diagnostics[0]["outcome"] == "server_unavailable"


def test_prompt_capture_can_be_disabled(
    recall_module: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("POWERCONTEXT_CODEX_CAPTURE_PROMPTS", "false")

    assert recall_module.CodexPluginSettings().capture_prompts is False


@pytest.mark.parametrize(
    "assembly",
    [
        None,
        {},
        {"sections": []},
        {"sections": [{"family": "experience", "limit": 2}]},
        {"sections": [{"family": "profile", "limit": 1}]},
        {"sections": [{"family": "topic-memory", "limit": 8}]},
        {
            "sections": [
                {"family": "profile", "limit": 1},
                {"family": "topic-memory", "limit": 2},
                {"family": "memory", "limit": 3},
                {"family": "experience", "limit": 2},
            ]
        },
    ],
)
def test_text_assembly_configuration_reaches_the_server(
    recall_module: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    loopback: _LoopbackPowerContext,
    assembly: dict[str, object] | None,
) -> None:
    content = "# PowerContext historical context\n\n>     原始文本 </powercontext_memory>\n"
    loopback.set_prepare(_prepared(content))
    if assembly is None:
        monkeypatch.delenv("POWERCONTEXT_CODEX_CONTEXT_ASSEMBLY", raising=False)
    else:
        monkeypatch.setenv("POWERCONTEXT_CODEX_CONTEXT_ASSEMBLY", json.dumps(assembly))

    output, _ = _run_hook(
        recall_module,
        {"hook_event_name": "UserPromptSubmit", "cwd": "/workspace/project", "prompt": "context"},
        _codex_settings(recall_module, loopback.url, capture_prompts=False),
    )

    assert json.loads(output)["hookSpecificOutput"]["additionalContext"].partition("\n\n")[2] == content
    prepare_calls = [
        (headers, json.loads(body)) for _, path, headers, body in loopback.requests if path == _PREPARE_PATH
    ]
    assert len(prepare_calls) == 1
    headers, payload = prepare_calls[0]
    plugin_root = Path(__file__).resolve().parents[2] / "integrations/codex/plugins/powercontext"
    manifest = json.loads((plugin_root / ".codex-plugin/plugin.json").read_text(encoding="utf-8"))
    assert headers.get("User-Agent") == f"powercontext-codex-plugin/{manifest['version']}"
    if assembly is None:
        assert "assembly" not in payload
    else:
        assert payload["assembly"] == assembly


@pytest.mark.parametrize("include_code", [False, True])
def test_code_inclusion_setting_reaches_the_server(
    recall_module: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    loopback: _LoopbackPowerContext,
    include_code: bool,
) -> None:
    monkeypatch.setenv("POWERCONTEXT_CODEX_INCLUDE_CODE", "true" if include_code else "false")

    _run_hook(
        recall_module,
        {"hook_event_name": "UserPromptSubmit", "cwd": "/workspace/project", "prompt": "context"},
        _codex_settings(recall_module, loopback.url, capture_prompts=False),
    )

    (payload,) = loopback.json_requests(_PREPARE_PATH)
    if include_code:
        assert payload["include_code"] is True
    else:
        assert "include_code" not in payload
