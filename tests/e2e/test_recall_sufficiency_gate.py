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

"""Black-box HTTP E2E acceptance for the recall-sufficiency gate.

In-process runtime seam coverage lives in ``tests/builtin/runtime/test_recall_sufficiency_gate.py``;
this suite exercises only the public HTTP Server contract (``/v1/scopes``, ``/v1/memory/remember``,
``/v1/context/prepare``) with zero mocks and zero private runtime access.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from fastapi.testclient import TestClient

from powercontext.builtin.persistence.sqlite import SQLiteConfig
from powercontext.builtin.runtime import RuntimeConfig
from powercontext.server.factory import create_server_app
from powercontext.server.settings import McpConfig, ServerSettings


@contextmanager
def _http_server(db_path: Path, *, recall_gate_enabled: bool) -> Iterator[TestClient]:
    app = create_server_app(
        settings=ServerSettings(
            database=SQLiteConfig(url=f"sqlite+aiosqlite:///{db_path}"),
            mcp=McpConfig(enabled=False),
            runtime=RuntimeConfig(
                recall_gate_enabled=recall_gate_enabled,
                recall_gate_min_top_gap=0.0,
            ),
        )
    )
    with TestClient(app) as client:
        yield client


def test_http_prepare_matches_on_sufficient_query_and_expands_borderline_recall(tmp_path: Path) -> None:
    db_path = tmp_path / "recall-gate-e2e.db"
    query = "alpha beta gamma"

    with _http_server(db_path, recall_gate_enabled=False) as disabled:
        sufficient_scope = disabled.post(
            "/v1/scopes",
            json={"title": "Sufficient", "summary": "All three query terms present", "idempotency_key": "suff"},
        )
        assert sufficient_scope.status_code == 201, sufficient_scope.text
        sufficient_id = sufficient_scope.json()["scope_id"]
        for index in range(8):
            remembered = disabled.post(
                "/v1/memory/remember",
                json={"scope_id": sufficient_id, "kind": "fact", "text": f"alpha beta gamma memory {index}"},
            )
            assert remembered.status_code == 200, remembered.text

        borderline_scope = disabled.post(
            "/v1/scopes",
            json={"title": "Borderline", "summary": "One of three query terms", "idempotency_key": "border"},
        )
        assert borderline_scope.status_code == 201, borderline_scope.text
        borderline_id = borderline_scope.json()["scope_id"]
        remembered = disabled.post(
            "/v1/memory/remember",
            json={"scope_id": borderline_id, "kind": "fact", "text": "alpha solo marker"},
        )
        assert remembered.status_code == 200, remembered.text

        empty_scope = disabled.post(
            "/v1/scopes",
            json={"title": "Empty", "summary": "No memories", "idempotency_key": "empty"},
        )
        assert empty_scope.status_code == 201, empty_scope.text
        empty_id = empty_scope.json()["scope_id"]

        disabled_sufficient = disabled.post(
            "/v1/context/prepare",
            json={"scope_id": sufficient_id, "query": query, "include_receipt": True},
        )
        assert disabled_sufficient.status_code == 200, disabled_sufficient.text
        disabled_sufficient_body = disabled_sufficient.json()
        assert disabled_sufficient_body["status"] == "ready"

        disabled_borderline = disabled.post(
            "/v1/context/prepare",
            json={"scope_id": borderline_id, "query": query, "include_receipt": True},
        )
        assert disabled_borderline.status_code == 200, disabled_borderline.text
        assert disabled_borderline.json()["status"] == "empty"

    with _http_server(db_path, recall_gate_enabled=True) as enabled:
        enabled_sufficient = enabled.post(
            "/v1/context/prepare",
            json={"scope_id": sufficient_id, "query": query, "include_receipt": True},
        )
        assert enabled_sufficient.status_code == 200, enabled_sufficient.text
        enabled_sufficient_body = enabled_sufficient.json()
        assert enabled_sufficient_body["status"] == "ready"
        assert enabled_sufficient_body["content"] == disabled_sufficient_body["content"]
        assert enabled_sufficient_body["content_bytes"] == disabled_sufficient_body["content_bytes"]
        assert len(enabled_sufficient_body["receipt"]["retrieval"]["rounds"]) == 1

        enabled_borderline = enabled.post(
            "/v1/context/prepare",
            json={"scope_id": borderline_id, "query": query, "include_receipt": True},
        )
        assert enabled_borderline.status_code == 200, enabled_borderline.text
        enabled_borderline_body = enabled_borderline.json()
        assert enabled_borderline_body["status"] == "ready"
        assert "alpha solo marker" in enabled_borderline_body["content"]
        assert len(enabled_borderline_body["receipt"]["retrieval"]["rounds"]) == 2
        assert enabled_borderline_body["receipt"]["selected"]

        enabled_empty = enabled.post(
            "/v1/context/prepare",
            json={"scope_id": empty_id, "query": query, "include_receipt": True},
        )
        assert enabled_empty.status_code == 200, enabled_empty.text
        enabled_empty_body = enabled_empty.json()
        assert enabled_empty_body["status"] == "empty"
        assert enabled_empty_body["receipt"]["selected"] == []
