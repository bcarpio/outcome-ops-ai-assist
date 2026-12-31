# Copyright 2025-2026 OutcomeOps
# SPDX-License-Identifier: Apache-2.0
"""Workspace scope for the MCP search tools (ADR-037).

``query_knowledge_base``, ``get_coding_standards`` and ``search_hybrid``:

- An explicit ``workspace_id`` is searched only if the caller can read it
  (member, shared, or ``is_global``). Otherwise the tool returns an access
  error and never runs the search.
- With no ``workspace_id`` the search runs over the caller's own and shared
  workspaces plus every global workspace, so org-wide standards published in
  a global workspace reach every MCP search without a per-workspace grant.
"""

from __future__ import annotations

import importlib.util
import os
import sys
from pathlib import Path
from unittest.mock import patch

import boto3
import pytest
from botocore.exceptions import ClientError
from moto import mock_aws

_LAMBDA_ROOT = Path(__file__).resolve().parents[2]
if str(_LAMBDA_ROOT) not in sys.path:
    sys.path.insert(0, str(_LAMBDA_ROOT))

USER = "user@example.com"
OWN_WS = "ws-own"
GLOBAL_WS = "ws-global"
PRIVATE_WS = "ws-private"
TABLE = "test-scope-table"

os.environ["DYNAMODB_TABLE"] = TABLE
os.environ["S3_VECTORS_BUCKET"] = "test-vectors-bucket"
os.environ["S3_VECTORS_INDEX"] = "test-vectors-index"
os.environ["KB_BUCKET"] = "test-kb-bucket"
os.environ["ENVIRONMENT"] = "test"
os.environ["MCP_BASE_URL"] = "http://test-alb.example.com"


def _load_mcp_module():
    mod_name = "mcp_server_handler_search_scope"
    if mod_name in sys.modules:
        del sys.modules[mod_name]
    handler_path = os.path.join(
        os.path.dirname(__file__), "../../mcp-server/handler.py"
    )
    spec = importlib.util.spec_from_file_location(mod_name, handler_path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = module
    spec.loader.exec_module(module)
    return module


mcp_module = _load_mcp_module()


@pytest.fixture(autouse=True)
def _aws(monkeypatch):
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-west-2")
    monkeypatch.setenv("AWS_REGION", "us-west-2")
    boto3.DEFAULT_SESSION = None
    with mock_aws():
        yield
    boto3.DEFAULT_SESSION = None


@pytest.fixture(autouse=True)
def _fresh_cache():
    from shared import ws_cache

    ws_cache.clear()
    yield
    ws_cache.clear()


def _make_table(global_ids=()):
    """Workspaces table with the sparse GSI_is_global index."""
    ddb = boto3.resource("dynamodb", region_name="us-west-2")
    table = ddb.create_table(
        TableName=TABLE,
        KeySchema=[
            {"AttributeName": "PK", "KeyType": "HASH"},
            {"AttributeName": "SK", "KeyType": "RANGE"},
        ],
        AttributeDefinitions=[
            {"AttributeName": "PK", "AttributeType": "S"},
            {"AttributeName": "SK", "AttributeType": "S"},
            {"AttributeName": "is_global_flag", "AttributeType": "S"},
        ],
        GlobalSecondaryIndexes=[{
            "IndexName": "GSI_is_global",
            "KeySchema": [{"AttributeName": "is_global_flag", "KeyType": "HASH"}],
            "Projection": {"ProjectionType": "ALL"},
        }],
        BillingMode="PAY_PER_REQUEST",
    )
    for ws in (OWN_WS, PRIVATE_WS):
        table.put_item(Item={"PK": f"WS#{ws}", "SK": "METADATA", "is_global": False})
    for ws in global_ids:
        table.put_item(Item={
            "PK": f"WS#{ws}", "SK": "METADATA",
            "is_global": True, "is_global_flag": "1",
        })
    return table


def _members(ids):
    return patch.object(mcp_module, "get_user_workspace_ids", return_value=list(ids))


def _search():
    return patch.object(mcp_module, "search_knowledge_base", return_value=[])


class TestListGlobalWorkspaceIds:
    def test_reads_the_sparse_index(self):
        _make_table(global_ids=[GLOBAL_WS, "ws-global-2"])
        assert sorted(mcp_module.list_global_workspace_ids()) == [
            GLOBAL_WS, "ws-global-2",
        ]

    def test_no_globals(self):
        _make_table()
        assert mcp_module.list_global_workspace_ids() == []


class TestGetSearchWorkspaceIds:
    def test_adds_globals_after_own_scope_without_duplicates(self):
        _make_table(global_ids=[GLOBAL_WS, OWN_WS])
        with _members([OWN_WS]):
            ids = mcp_module.get_search_workspace_ids(USER)
        assert ids == [OWN_WS, GLOBAL_WS]

    def test_user_with_no_memberships_still_gets_globals(self):
        _make_table(global_ids=[GLOBAL_WS])
        with _members([]):
            assert mcp_module.get_search_workspace_ids(USER) == [GLOBAL_WS]

    def test_global_lookup_failure_falls_back_to_own_scope(self):
        err = ClientError({"Error": {"Code": "ResourceNotFoundException"}}, "Query")
        with _members([OWN_WS]), patch.object(
            mcp_module, "list_global_workspace_ids", side_effect=err
        ):
            assert mcp_module.get_search_workspace_ids(USER) == [OWN_WS]


@pytest.mark.parametrize(
    "call",
    [
        lambda p: mcp_module.handle_query_knowledge_base({"query": "q", **p}, USER),
        lambda p: mcp_module.handle_get_coding_standards({"topic": "t", **p}, USER),
    ],
    ids=["query_knowledge_base", "get_coding_standards"],
)
class TestSearchToolScope:
    def test_explicit_workspace_without_access_is_denied(self, call):
        _make_table(global_ids=[GLOBAL_WS])
        with _members([OWN_WS]), _search() as search:
            out = call({"workspace_id": PRIVATE_WS})
        assert out == {"error": "You do not have access to this workspace"}
        search.assert_not_called()

    def test_explicit_member_workspace_is_searched(self, call):
        _make_table()
        with _members([OWN_WS]), _search() as search:
            out = call({"workspace_id": OWN_WS})
        assert "text" in out
        assert search.call_args.kwargs["workspace_ids"] == [OWN_WS]

    def test_explicit_global_workspace_is_searched_without_membership(self, call):
        _make_table(global_ids=[GLOBAL_WS])
        with _members([OWN_WS]), _search() as search:
            call({"workspace_id": GLOBAL_WS})
        assert search.call_args.kwargs["workspace_ids"] == [GLOBAL_WS]

    def test_default_scope_includes_global_workspaces(self, call):
        _make_table(global_ids=[GLOBAL_WS])
        with _members([OWN_WS]), _search() as search:
            call({})
        assert search.call_args.kwargs["workspace_ids"] == [OWN_WS, GLOBAL_WS]


class TestSearchHybridScope:
    def test_default_scope_includes_global_workspaces(self):
        _make_table(global_ids=[GLOBAL_WS])
        with _members([OWN_WS]), _search() as search, patch(
            "shared.hybrid_augment.augment_with_symbol_graph", return_value={}
        ):
            mcp_module.handle_search_hybrid({"query": "q"}, USER)
        assert search.call_args.kwargs["workspace_ids"] == [OWN_WS, GLOBAL_WS]

    def test_explicit_workspace_without_access_is_denied(self):
        _make_table()
        with _members([OWN_WS]), _search() as search:
            out = mcp_module.handle_search_hybrid(
                {"query": "q", "workspace_id": PRIVATE_WS}, USER
            )
        assert out == {"error": "You do not have access to this workspace"}
        search.assert_not_called()
