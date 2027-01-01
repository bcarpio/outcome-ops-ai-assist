# Copyright 2025-2026 OutcomeOps
# SPDX-License-Identifier: Apache-2.0
"""
Unit tests for breaking_changes check handler.

Tests cover:
- Vector search querying via Lambda
- Handler name extraction from file paths
- Change type detection
- Handler summary filtering
- Confidence calculation
- Tailored query creation
- Main handler orchestration
"""

import json
import pytest
import sys
import os
import importlib.util
from unittest.mock import Mock, patch
from moto import mock_aws
import boto3
from botocore.exceptions import ClientError
from types import ModuleType, SimpleNamespace

# First, load bedrock_utils module (dependency for breaking_changes)
bedrock_utils_path = os.path.join(
    os.path.dirname(__file__),
    '../../process-pr-check/check_handlers/bedrock_utils.py'
)
bedrock_spec = importlib.util.spec_from_file_location("bedrock_utils", bedrock_utils_path)
bedrock_module = importlib.util.module_from_spec(bedrock_spec)
bedrock_spec.loader.exec_module(bedrock_module)

# Create a fake check_handlers package that contains bedrock_utils
check_handlers_package = ModuleType("check_handlers")
check_handlers_package.__path__ = [os.path.dirname(bedrock_utils_path)]
check_handlers_package.bedrock_utils = bedrock_module
sys.modules['check_handlers'] = check_handlers_package
sys.modules['check_handlers.bedrock_utils'] = bedrock_module

# Load the breaking_changes handler module as part of check_handlers package
handler_path = os.path.join(
    os.path.dirname(__file__),
    '../../process-pr-check/check_handlers/breaking_changes.py'
)
spec = importlib.util.spec_from_file_location(
    "check_handlers.breaking_changes",
    handler_path,
    submodule_search_locations=[os.path.dirname(handler_path)]
)
handler_module = importlib.util.module_from_spec(spec)
handler_module.__package__ = "check_handlers"
sys.modules['check_handlers.breaking_changes'] = handler_module
sys.modules['breaking_changes_handler'] = handler_module
spec.loader.exec_module(handler_module)

# The symbol-graph extractor ships inside process-pr-check at the zip root as
# package ``extractor``; its source lives under process-batch-summary.
# APPENDED (not inserted first) so process-batch-summary/handler.py never
# shadows another Lambda's ``handler`` module.
_EXTRACTOR_PARENT = os.path.abspath(
    os.path.join(os.path.dirname(__file__), "..", "..", "process-batch-summary"))
if _EXTRACTOR_PARENT not in sys.path:
    sys.path.append(_EXTRACTOR_PARENT)

# Import classes and functions from loaded module
KbVectorResult = handler_module.KbVectorResult
Dependency = handler_module.Dependency
query_vector_search = handler_module.query_vector_search
extract_handler_name = handler_module.extract_handler_name
detect_change_type = handler_module.detect_change_type
filter_handler_summaries = handler_module.filter_handler_summaries
calculate_confidence = handler_module.calculate_confidence
create_tailored_query = handler_module.create_tailored_query
check_breaking_changes = handler_module.check_breaking_changes
symbol_graph_consumers = handler_module.symbol_graph_consumers
_plane1_file_scope = handler_module._plane1_file_scope
_classify_contract_change = handler_module._classify_contract_change
_head_signatures = handler_module._head_signatures


class TestKbVectorResult:
    """Test KbVectorResult data class"""

    def test_kb_vector_result_initialization(self):
        """Test: KbVectorResult initializes correctly"""
        # Act
        result = KbVectorResult(0.95, "handler text", "repo/handler.py")

        # Assert
        assert result.score == 0.95
        assert result.text == "handler text"
        assert result.source == "repo/handler.py"


class TestDependency:
    """Test Dependency data class"""

    def test_dependency_initialization(self):
        """Test: Dependency initializes correctly"""
        # Act
        dep = Dependency("hello", "Consumes hello events", "HIGH", "repo/consumer.py")

        # Assert
        assert dep.handler_name == "hello"
        assert dep.description == "Consumes hello events"
        assert dep.confidence == "HIGH"
        assert dep.source == "repo/consumer.py"


class TestQueryVectorSearch:
    """Test vector search querying via Lambda"""

    @mock_aws()
    @patch('breaking_changes_handler.lambda_client')
    def test_query_vector_search_success(self, mock_lambda):
        """Test: Successfully query vector search via query-kb raw mode"""
        # Arrange: query-kb returns an API-Gateway-style envelope whose body is
        # the raw ranked results (the standalone vector-query Lambda was folded
        # into query-kb, so there is no separate function to invoke).
        mock_response = {
            "Payload": Mock(read=Mock(return_value=json.dumps({
                "statusCode": 200,
                "body": json.dumps({
                    "results": [
                        {"score": 0.95, "text": "handler text", "source": "repo/handler.py"}
                    ]
                }),
            }).encode()))
        }
        mock_lambda.invoke.return_value = mock_response

        # Act
        results = query_vector_search("query-kb", "search query", 5, workspace_ids=["ws-1"])

        # Assert: parsed out of the envelope body
        assert len(results) == 1
        assert results[0].score == 0.95
        assert results[0].text == "handler text"
        assert results[0].source == "repo/handler.py"

        # Assert: invoked query-kb directly (not a removed vector-query) in raw mode,
        # scoped to the resolved workspace(s) and to the entry-point and
        # infrastructure summary types of every language.
        _, kwargs = mock_lambda.invoke.call_args
        assert kwargs["FunctionName"] == "query-kb"
        sent = json.loads(kwargs["Payload"])
        assert sent["raw"] is True
        assert sent["topK"] == 5
        assert sent["workspaceIds"] == ["ws-1"]
        assert sent["docTypes"] == [
            "handler-group-summary", "source-module-summary",
            "csharp-project-summary", "api-routes-summary",
            "infrastructure-summary", "kubernetes-summary",
        ]
        # No vector type in the result -> doc_type stays None.
        assert results[0].doc_type is None

    @mock_aws()
    @patch('breaking_changes_handler.lambda_client')
    def test_query_vector_search_lambda_error(self, mock_lambda):
        """Test: Lambda invocation fails"""
        # Arrange
        mock_lambda.invoke.side_effect = ClientError(
            {"Error": {"Code": "ServiceException", "Message": "Service error"}},
            "invoke"
        )

        # Act & Assert
        with pytest.raises(ClientError):
            query_vector_search("query-kb", "search query", 5, workspace_ids=["ws-1"])

    @mock_aws()
    @patch('breaking_changes_handler.lambda_client')
    def test_query_vector_search_non_200_raises(self, mock_lambda):
        """Test: a non-200 envelope from query-kb raw mode raises"""
        # Arrange
        mock_response = {
            "Payload": Mock(read=Mock(return_value=json.dumps({
                "statusCode": 500,
                "body": json.dumps({"error": "boom"}),
            }).encode()))
        }
        mock_lambda.invoke.return_value = mock_response

        # Act & Assert
        with pytest.raises(RuntimeError):
            query_vector_search("query-kb", "search query", 5, workspace_ids=["ws-1"])

    @mock_aws()
    @patch('breaking_changes_handler.lambda_client')
    def test_query_vector_search_fails_closed_without_scope(self, mock_lambda):
        """Security: None/empty scope must NOT issue an unscoped cross-workspace query"""
        # Act: no scope (resolution failed) and empty scope (unmapped repo)
        none_results = query_vector_search("query-kb", "search query", 5, workspace_ids=None)
        empty_results = query_vector_search("query-kb", "search query", 5, workspace_ids=[])

        # Assert: zero results and query-kb was never invoked (fail closed)
        assert none_results == []
        assert empty_results == []
        mock_lambda.invoke.assert_not_called()

    @mock_aws()
    @patch('breaking_changes_handler.lambda_client')
    def test_query_vector_search_function_error_preserves_cause(self, mock_lambda):
        """Robustness: a Lambda FunctionError surfaces its payload, not 'Unknown error'"""
        # Arrange: unhandled exception in query-kb -> FunctionError + error payload
        mock_lambda.invoke.return_value = {
            "FunctionError": "Unhandled",
            "Payload": Mock(read=Mock(return_value=json.dumps({
                "errorType": "KeyError",
                "errorMessage": "'results'",
            }).encode())),
        }

        # Act & Assert: the cause ('results') is preserved in the exception
        with pytest.raises(RuntimeError, match="results"):
            query_vector_search("query-kb", "search query", 5, workspace_ids=["ws-1"])


class TestExtractHandlerName:
    """Test handler name extraction from file paths"""

    def test_extract_handler_name_lambda(self):
        """Test: Extract handler name from Lambda file path"""
        # Arrange
        file_path = "lambda/hello/handler.py"

        # Act
        result = extract_handler_name(file_path)

        # Assert
        assert result == "hello"

    def test_extract_handler_name_lambda_with_dash(self):
        """Test: Extract handler name with dashes"""
        # Arrange
        file_path = "lambda/analyze-pr/handler.py"

        # Act
        result = extract_handler_name(file_path)

        # Assert
        assert result == "analyze-pr"

    def test_extract_handler_name_terraform(self):
        """Test: Extract name from Terraform file"""
        # Arrange
        file_path = "terraform/lambda.tf"

        # Act
        result = extract_handler_name(file_path)

        # Assert
        assert result == "lambda"


class TestDetectChangeType:
    """Test change type detection"""

    def test_detect_change_type_infra(self):
        """Test: Detect infrastructure change"""
        # Arrange
        file_path = "terraform/lambda.tf"

        # Act
        result = detect_change_type(file_path)

        # Assert
        assert result == "infra"

    def test_detect_change_type_logic(self):
        """Test: Detect logic change"""
        # Arrange
        file_path = "lambda/hello/handler.py"

        # Act
        result = detect_change_type(file_path)

        # Assert
        assert result == "logic"

    def test_detect_change_type_schema(self):
        """Test: Detect schema change"""
        # Arrange
        file_path = "lambda/hello/schema.py"

        # Act
        result = detect_change_type(file_path)

        # Assert
        assert result == "schema"


class TestFilterHandlerSummaries:
    """Test filtering of handler summaries"""

    def test_filter_handler_summaries_keeps_handlers(self):
        """Test: Keep handler-group-summary results"""
        # Arrange
        results = [
            KbVectorResult(0.95, "text", "handler-group-summary: hello"),
            KbVectorResult(0.90, "text", "handler-group-summary: world")
        ]

        # Act
        filtered = filter_handler_summaries(results)

        # Assert
        assert len(filtered) == 2

    def test_filter_handler_summaries_removes_code_maps(self):
        """Test: Remove code-map results"""
        # Arrange
        results = [
            KbVectorResult(0.95, "text", "handler-group-summary: hello"),
            KbVectorResult(0.90, "text", "code-map: architecture")
        ]

        # Act
        filtered = filter_handler_summaries(results)

        # Assert
        assert len(filtered) == 1
        assert "hello" in filtered[0].source

    def test_filter_handler_summaries_removes_repo_overviews(self):
        """Test: Remove repo-overview results"""
        # Arrange
        results = [
            KbVectorResult(0.95, "text", "handler-group-summary: hello"),
            KbVectorResult(0.90, "text", "repo-overview: project")
        ]

        # Act
        filtered = filter_handler_summaries(results)

        # Assert
        assert len(filtered) == 1
        assert "hello" in filtered[0].source


class TestCalculateConfidence:
    """Test confidence calculation"""

    def test_calculate_confidence_high_with_queue(self):
        """Test: HIGH confidence with handler name + queue"""
        # Arrange
        handler_name = "hello"
        text = "This handler processes messages from the hello-queue using SQS"

        # Act
        result = calculate_confidence(handler_name, text)

        # Assert
        assert result == "HIGH"

    def test_calculate_confidence_high_with_invoke(self):
        """Test: HIGH confidence with handler name + invoke"""
        # Arrange
        handler_name = "hello"
        text = "This service invokes the hello Lambda function"

        # Act
        result = calculate_confidence(handler_name, text)

        # Assert
        assert result == "HIGH"

    def test_calculate_confidence_medium(self):
        """Test: MEDIUM confidence with generic dependency"""
        # Arrange
        handler_name = "hello"
        text = "This handler depends on hello for processing"

        # Act
        result = calculate_confidence(handler_name, text)

        # Assert
        assert result == "MEDIUM"

    def test_calculate_confidence_low(self):
        """Test: LOW confidence with vague reference"""
        # Arrange
        handler_name = "hello"
        text = "Some unrelated text without specific references"

        # Act
        result = calculate_confidence(handler_name, text)

        # Assert
        assert result == "LOW"


class TestCreateTailoredQuery:
    """Test tailored query creation"""

    def test_create_tailored_query_schema(self):
        """Test: Create schema change query"""
        # Act
        result = create_tailored_query("hello", "schema")

        # Assert
        assert "consume" in result
        assert "hello" in result
        assert "schema" in result

    def test_create_tailored_query_logic(self):
        """Test: Create logic change query"""
        # Act
        result = create_tailored_query("hello", "logic")

        # Assert
        assert "invoke" in result or "depend" in result
        assert "hello" in result

    def test_create_tailored_query_infra(self):
        """Test: Create infrastructure change query"""
        # Act
        result = create_tailored_query("hello", "infra")

        # Assert
        assert "depend" in result
        assert "hello" in result
        assert "infrastructure" in result


class TestCheckBreakingChanges:
    """Test main check_breaking_changes handler"""

    def test_check_breaking_changes_no_relevant_files(self):
        """Test: No relevant files changed"""
        # Arrange
        changed_files = ["README.md", "docs/guide.md"]

        # Act
        result = check_breaking_changes(
            "BREAKING_CHANGES",
            123,
            "owner/repo",
            changed_files,
            "query-kb-lambda"
        )

        # Assert
        assert result["checkType"] == "BREAKING_CHANGES"
        assert result["status"] == "PASS"
        assert "No schema, logic, or infrastructure changes" in result["message"]

    @patch('breaking_changes_handler.query_vector_search')
    def test_check_breaking_changes_high_confidence_found(self, mock_query):
        """Test: HIGH confidence dependencies found"""
        # Arrange
        mock_query.return_value = [
            KbVectorResult(
                0.95,
                "This handler processes messages from the hello queue using SQS",
                "handler-group-summary: consumer"
            )
        ]

        # Act
        result = check_breaking_changes(
            "BREAKING_CHANGES",
            123,
            "owner/repo",
            ["lambda/hello/handler.py"],
            "query-kb-lambda"
        )

        # Assert
        assert result["checkType"] == "BREAKING_CHANGES"
        assert result["status"] == "WARN"
        assert "consumer(s) detected" in result["message"]

    @patch('breaking_changes_handler.query_vector_search')
    def test_heuristic_findings_anchor_at_first_added_line(self, mock_query):
        """With a full added-line list, the heuristic anchors at the file's
        first added line and emits one finding per (file, handler)."""
        mock_query.return_value = [
            KbVectorResult(
                0.95,
                "This handler processes messages from the hello queue using SQS",
                "handler-group-summary: consumer"),
        ]
        result = check_breaking_changes(
            "BREAKING_CHANGES", 123, "owner/repo",
            ["lambda/hello/handler.py"], "query-kb-lambda",
            anchors={"lambda/hello/handler.py": [12, 30, 45]})
        findings = result["findings"]
        assert len(findings) == 1  # one per (file, handler), not per consumer
        f = findings[0]
        assert f["path"] == "lambda/hello/handler.py"
        assert f["line"] == 12  # first added line, not 30/45
        assert "consumer(s)" in f["message"]

    @patch('breaking_changes_handler.query_vector_search')
    def test_check_breaking_changes_no_high_confidence(self, mock_query):
        """Test: No HIGH confidence dependencies found"""
        # Arrange
        mock_query.return_value = [
            KbVectorResult(
                0.80,
                "Some unrelated text",
                "handler-group-summary: other"
            )
        ]

        # Act
        result = check_breaking_changes(
            "BREAKING_CHANGES",
            123,
            "owner/repo",
            ["lambda/hello/handler.py"],
            "query-kb-lambda"
        )

        # Assert
        assert result["checkType"] == "BREAKING_CHANGES"
        # No workspace scope, so plane 1 did not run: the heuristic alone
        # never claims safety (ADR-054).
        assert result["status"] == "PASS"
        assert result["message"] == (
            "No consumers found by the low-confidence heuristic "
            "(no symbol-graph coverage for these files)")

    @patch('breaking_changes_handler.query_vector_search')
    def test_check_breaking_changes_infra_only_skipped(self, mock_query):
        """Test: Infrastructure-only changes skip KB query"""
        # Arrange
        # Should not call query_vector_search for infra-only changes

        # Act
        result = check_breaking_changes(
            "BREAKING_CHANGES",
            123,
            "owner/repo",
            ["terraform/lambda.tf"],
            "query-kb-lambda"
        )

        # Assert
        assert result["checkType"] == "BREAKING_CHANGES"
        assert result["status"] == "PASS"
        mock_query.assert_not_called()

    @patch('breaking_changes_handler.query_vector_search')
    def test_check_breaking_changes_query_error(self, mock_query):
        """Test: KB query error handled gracefully"""
        # Arrange
        mock_query.side_effect = Exception("KB error")

        # Act
        result = check_breaking_changes(
            "BREAKING_CHANGES",
            123,
            "owner/repo",
            ["lambda/hello/handler.py"],
            "query-kb-lambda"
        )

        # Assert
        # No workspace scope, so plane 1 did not run either: nothing was read,
        # which is NOT_EVALUATED, never PASS (ADR-054).
        assert result["checkType"] == "BREAKING_CHANGES"
        assert result["status"] == "NOT_EVALUATED"
        assert result["message"] == "Not evaluated: analysis failed"


def _blk(removed=(), after=None, head=None):
    """Duck-typed shared.pr_diff.ChangeBlock test fixture."""
    return SimpleNamespace(
        removed_base_lines=tuple(removed),
        insert_after_base_line=after,
        head_anchor=head,
    )


class TestSymbolGraphConsumers:
    """Plane 1 (ADR-054): code-symbol consumer detection via the symbol graph."""

    class _FakeSGR:
        """Minimal stand-in for shared.symbol_graph_reader (injected via reader=).

        ``at_line`` is returned for every line; ``by_line`` (line -> sid or
        None) overrides it with per-line resolution. ``definitions_result``
        lists the sites that define a symbol; ``definitions_exc`` makes
        ``definitions`` raise.
        """

        class SymbolGraphUnavailable(Exception):
            pass

        def __init__(self, at_line=None, callers_result=None,
                     importers_result=None, raise_exc=None, by_line=None,
                     definitions_result=None, definitions_exc=None):
            self._at_line = at_line
            self._by_line = by_line
            self._callers = callers_result or SimpleNamespace(sites=[], complete=True)
            self._importers = importers_result or SimpleNamespace(sites=[], complete=True)
            self._definitions = definitions_result or SimpleNamespace(sites=[], complete=True)
            self._definitions_exc = definitions_exc
            self._raise = raise_exc
            self.lines_queried = []
            self.index_loads = []

        def file_symbol_index(self, ws, repo, file_path):
            """One index per (ws, file); .at() delegates to symbol_at_line's
            fake rules so line expectations stay in one place."""
            if self._raise:
                raise self._raise
            self.index_loads.append((ws, file_path))
            fake = self
            return SimpleNamespace(
                at=lambda line: fake.symbol_at_line(ws, repo, file_path, line))

        def symbol_at_line(self, ws, repo, file_path, line):
            if self._raise:
                raise self._raise
            self.lines_queried.append(line)
            if self._by_line is not None:
                sid = self._by_line.get(line)
                return SimpleNamespace(target_symbol_id=sid) if sid else None
            return self._at_line

        def callers(self, ws, sid):
            return self._callers

        def importers(self, ws, sid):
            return self._importers

        def definitions(self, ws, sid):
            if self._definitions_exc:
                raise self._definitions_exc
            return self._definitions

    def test_file_index_loaded_once_per_workspace_and_file(self):
        """Many changed lines in one file cost one defines read per
        workspace, not one per line."""
        reader = self._FakeSGR(by_line={})
        blocks = {"lambda/shared/x.py": [
            _blk(removed=(3, 4, 5)), _blk(removed=(20,)), _blk(after=30)]}
        symbol_graph_consumers(["ws-a", "ws-b"], "repo", blocks, reader=reader)
        assert sorted(reader.index_loads) == [
            ("ws-a", "lambda/shared/x.py"), ("ws-b", "lambda/shared/x.py")]
        assert len(reader.lines_queried) > 2

    def test_callers_and_importers_become_consumers(self):
        """A changed symbol's external callers + importers are reported."""
        fake = self._FakeSGR(
            at_line=SimpleNamespace(target_symbol_id="pkg.mod::func"),
            callers_result=SimpleNamespace(
                sites=[SimpleNamespace(repo="other-repo",
                                       file_path="lambda/x/handler.py",
                                       line=42, source_symbol_id="x::f")],
                complete=True),
            importers_result=SimpleNamespace(
                sites=[SimpleNamespace(repo="other-repo",
                                       file_path="lambda/y/handler.py",
                                       line=7, source_symbol_id="y::g")],
                complete=True),
        )
        consumers, undetermined = symbol_graph_consumers(
            ["ws1"], "myrepo", {"lambda/myrepo/handler.py": [_blk(removed=(10, 11), head=10)]}, reader=fake)

        assert undetermined == []
        assert sorted(c["relation"] for c in consumers) == ["caller", "importer"]
        assert {c["consumer_file"] for c in consumers} == {
            "lambda/x/handler.py", "lambda/y/handler.py"}
        assert all(c["changed_symbol_id"] == "pkg.mod::func" for c in consumers)

    def test_importer_in_a_calling_file_is_reported_once_as_caller(self):
        """A file that calls the symbol also imports it; report that file once
        (as the caller), not twice. An import-only file is still reported."""
        fake = self._FakeSGR(
            at_line=SimpleNamespace(target_symbol_id="pkg.mod::func"),
            callers_result=SimpleNamespace(
                sites=[SimpleNamespace(repo="other-repo",
                                       file_path="lambda/x/handler.py",
                                       line=42, source_symbol_id="x::f")],
                complete=True),
            importers_result=SimpleNamespace(
                sites=[SimpleNamespace(repo="other-repo",
                                       file_path="lambda/x/handler.py",
                                       line=3, source_symbol_id="x"),
                       SimpleNamespace(repo="other-repo",
                                       file_path="lambda/y/reexport.py",
                                       line=5, source_symbol_id="y")],
                complete=True),
        )
        consumers, _ = symbol_graph_consumers(
            ["ws1"], "myrepo",
            {"lambda/shared/mod.py": [_blk(removed=(10,), head=10)]},
            reader=fake)

        assert sorted((c["relation"], c["consumer_file"]) for c in consumers) == [
            ("caller", "lambda/x/handler.py"),
            ("importer", "lambda/y/reexport.py"),
        ]

    def test_distinct_symbols_get_their_own_changed_line(self):
        """Two changed lines resolving different symbols -> each consumer finding
        carries the line that resolved its symbol (not the file's first line)."""
        outer = self

        class _MultiSymSGR(outer._FakeSGR):
            def symbol_at_line(self, ws, repo, file_path, line):
                return SimpleNamespace(target_symbol_id=f"pkg::sym{line}")

            def callers(self, ws, sid):
                return SimpleNamespace(
                    sites=[SimpleNamespace(repo="other", file_path=f"c/{sid}.py",
                                           line=1, source_symbol_id="x")],
                    complete=True)

            def importers(self, ws, sid):
                return SimpleNamespace(sites=[], complete=True)

        consumers, undetermined = symbol_graph_consumers(
            ["ws1"], "myrepo", {"f.py": [_blk(removed=(10,), head=10),
                                     _blk(removed=(20,), head=20)]}, reader=_MultiSymSGR())
        assert undetermined == []
        by_line = {c["changed_line"]: c["changed_symbol_id"] for c in consumers}
        assert by_line == {10: "pkg::sym10", 20: "pkg::sym20"}

    def test_cross_workspace_consumer_found_via_scope_fanout(self):
        """ADR-056: a consumer whose caller edge lives in a DIFFERENT workspace
        than the changed symbol is found by querying every workspace in scope,
        not just the symbol's defining workspace."""
        outer = self

        class _XwsSGR(outer._FakeSGR):
            def symbol_at_line(self, ws, repo, file_path, line):
                # The changed symbol resolves only in the producer workspace.
                if ws == "ws-prod":
                    return SimpleNamespace(
                        target_symbol_id="shared_lib.math::add")
                return None

            def callers(self, ws, sid):
                # The cross-workspace consumer's edge lives in ws-consumer only.
                if ws == "ws-consumer":
                    return SimpleNamespace(
                        sites=[SimpleNamespace(
                            repo="eng-consumer", file_path="app/service.py",
                            line=17, source_symbol_id="app.service::process")],
                        complete=True)
                return SimpleNamespace(sites=[], complete=True)

            def importers(self, ws, sid):
                return SimpleNamespace(sites=[], complete=True)

        consumers, undetermined = symbol_graph_consumers(
            ["ws-prod", "ws-consumer"], "shared-lib",
            {"shared_lib/math.py": [_blk(removed=(4,), head=4)]}, reader=_XwsSGR())
        assert undetermined == []
        assert len(consumers) == 1
        assert consumers[0]["consumer_repo"] == "eng-consumer"
        assert consumers[0]["relation"] == "caller"
        assert consumers[0]["changed_symbol_id"] == "shared_lib.math::add"

    def test_self_references_excluded(self):
        """A caller inside the changed file itself is not a breaking consumer."""
        fake = self._FakeSGR(
            at_line=SimpleNamespace(target_symbol_id="pkg.mod::func"),
            callers_result=SimpleNamespace(
                sites=[
                    SimpleNamespace(repo="myrepo",
                                    file_path="lambda/myrepo/handler.py",
                                    line=99, source_symbol_id="self::caller"),
                    SimpleNamespace(repo="other-repo",
                                    file_path="lambda/x/handler.py",
                                    line=42, source_symbol_id="x::f"),
                ], complete=True),
        )
        consumers, undetermined = symbol_graph_consumers(
            ["ws1"], "myrepo", {"lambda/myrepo/handler.py": [_blk(removed=(10,), head=10)]}, reader=fake)
        assert undetermined == []
        assert len(consumers) == 1
        assert consumers[0]["consumer_repo"] == "other-repo"

    def test_test_file_consumers_excluded(self):
        """A consumer in a test file is expected-breakage, not a production
        signal -- filtered from the WARN. Only the production caller remains."""
        fake = self._FakeSGR(
            at_line=SimpleNamespace(target_symbol_id="go:binding::Default"),
            callers_result=SimpleNamespace(
                sites=[
                    SimpleNamespace(repo="gin-app",
                                    file_path="binding/binding_test.go",
                                    line=158, source_symbol_id="t::TestBindingDefault"),
                    SimpleNamespace(repo="gin-app",
                                    file_path="context.go",
                                    line=780, source_symbol_id="go:context.go::Context::Bind"),
                ], complete=True),
        )
        consumers, undetermined = symbol_graph_consumers(
            ["ws1"], "gin", {"binding/binding.go": [_blk(removed=(95,), head=95)]}, reader=fake)
        assert undetermined == []
        assert len(consumers) == 1
        assert consumers[0]["consumer_file"] == "context.go"

    def test_no_symbol_resolved_is_not_undetermined(self):
        """No enclosing symbol (comment/whitespace) -> no consumers, NOT fail-closed."""
        fake = self._FakeSGR(at_line=None)
        consumers, undetermined = symbol_graph_consumers(
            ["ws1"], "myrepo", {"lambda/myrepo/handler.py": [_blk(removed=(3,), head=3)]}, reader=fake)
        assert consumers == []
        assert undetermined == []

    def test_graph_unavailable_fails_closed(self):
        """Graph unavailable -> file undetermined (manual review), never silent safe."""
        fake = self._FakeSGR(raise_exc=self._FakeSGR.SymbolGraphUnavailable("down"))
        consumers, undetermined = symbol_graph_consumers(
            ["ws1"], "myrepo", {"lambda/myrepo/handler.py": [_blk(removed=(10,), head=10)]}, reader=fake)
        assert consumers == []
        assert undetermined == ["lambda/myrepo/handler.py"]

    def test_reader_error_fails_closed(self):
        """Any reader error -> fail closed to undetermined."""
        fake = self._FakeSGR(raise_exc=RuntimeError("boom"))
        consumers, undetermined = symbol_graph_consumers(
            ["ws1"], "myrepo", {"lambda/myrepo/handler.py": [_blk(removed=(10,), head=10)]}, reader=fake)
        assert consumers == []
        assert undetermined == ["lambda/myrepo/handler.py"]


    @staticmethod
    def _caller_site(repo, file_path, line=1):
        return SimpleNamespace(repo=repo, file_path=file_path, line=line,
                               source_symbol_id="x::caller")

    def _one_caller_reader(self, by_line, caller_repo="other-repo"):
        return self._FakeSGR(
            by_line=by_line,
            callers_result=SimpleNamespace(
                sites=[self._caller_site(caller_repo, "app/use.py", 9)],
                complete=True),
        )

    def test_replacement_block_resolves_base_line_not_head_line(self):
        """The graph reflects the base branch: a replacement block resolves its
        REMOVED BASE line, and the HEAD line number is only the anchor."""
        fake = self._one_caller_reader({40: "pkg::changed", 55: "pkg::unrelated"})
        consumers, undetermined = symbol_graph_consumers(
            ["ws1"], "myrepo",
            {"mod.py": [_blk(removed=(40,), head=55)]}, reader=fake)
        assert undetermined == []
        assert fake.lines_queried == [40]
        assert {c["changed_symbol_id"] for c in consumers} == {"pkg::changed"}
        assert consumers[0]["changed_line"] == 55

    def test_pure_insertion_inside_function_flags_it(self):
        """Insertion after BASE line L where L and L + 1 resolve to the SAME
        symbol is inside that symbol's body -> the symbol is changed."""
        fake = self._one_caller_reader({12: "pkg::f", 13: "pkg::f"})
        consumers, undetermined = symbol_graph_consumers(
            ["ws1"], "myrepo",
            {"mod.py": [_blk(after=12, head=14)]}, reader=fake)
        assert undetermined == []
        assert [c["changed_symbol_id"] for c in consumers] == ["pkg::f"]
        assert consumers[0]["changed_line"] == 14

    def test_pure_insertion_between_functions_flags_nothing(self):
        """L and L + 1 resolve to different symbols (insertion between two
        functions) -> no changed symbol, not undetermined."""
        fake = self._one_caller_reader({12: "pkg::f", 13: "pkg::g"})
        consumers, undetermined = symbol_graph_consumers(
            ["ws1"], "myrepo",
            {"mod.py": [_blk(after=12, head=14)]}, reader=fake)
        assert consumers == []
        assert undetermined == []

    def test_pure_insertion_missing_side_flags_nothing(self):
        """One side unresolved (e.g. end of file) -> skip the block."""
        fake = self._one_caller_reader({12: "pkg::f"})
        consumers, undetermined = symbol_graph_consumers(
            ["ws1"], "myrepo",
            {"mod.py": [_blk(after=12, head=14)]}, reader=fake)
        assert consumers == []
        assert undetermined == []

    def test_insertion_at_top_of_file_flags_nothing(self):
        """insert_after_base_line=0 (top of file) never resolves a symbol."""
        fake = self._one_caller_reader({0: "pkg::f", 1: "pkg::f"})
        consumers, undetermined = symbol_graph_consumers(
            ["ws1"], "myrepo",
            {"mod.py": [_blk(after=0, head=1)]}, reader=fake)
        assert consumers == []
        assert undetermined == []
        assert fake.lines_queried == []

    def test_other_repo_defining_own_copy_is_dropped(self):
        """A caller in another repo that also DEFINES the sid calls its own
        copy (ids are not repo-qualified) -> dropped. A caller in a repo that
        does not define it is kept; a same-repo caller in another file is
        dropped (same deploy)."""
        fake = self._FakeSGR(
            at_line=SimpleNamespace(target_symbol_id="pkg.mod::func"),
            callers_result=SimpleNamespace(sites=[
                self._caller_site("fork-repo", "pkg/user.py", 3),
                self._caller_site("consumer-repo", "app/use.py", 4),
                self._caller_site("myrepo", "pkg/other.py", 5),
            ], complete=True),
            definitions_result=SimpleNamespace(sites=[
                self._caller_site("myrepo", "pkg/mod.py", 1),
                self._caller_site("fork-repo", "pkg/mod.py", 1),
            ], complete=True),
        )
        consumers, undetermined = symbol_graph_consumers(
            ["ws1"], "myrepo", {"pkg/mod.py": [_blk(removed=(1,), head=1)]},
            reader=fake)
        assert undetermined == []
        assert {c["consumer_repo"] for c in consumers} == {"consumer-repo"}

    def test_defining_repos_cached_per_symbol(self):
        """definitions() is queried once per (sid, ws) for the whole run."""
        calls = []
        fake = self._FakeSGR(
            at_line=SimpleNamespace(target_symbol_id="pkg::f"),
            callers_result=SimpleNamespace(sites=[
                self._caller_site("a", "x.py"), self._caller_site("b", "y.py"),
            ], complete=True),
        )
        orig = fake.definitions

        def _counting(ws, sid):
            calls.append((ws, sid))
            return orig(ws, sid)

        fake.definitions = _counting
        consumers, _ = symbol_graph_consumers(
            ["ws1", "ws2"], "myrepo",
            {"m1.py": [_blk(removed=(1,), head=1)],
             "m2.py": [_blk(removed=(1,), head=1)]}, reader=fake)
        assert sorted(calls) == [("ws1", "pkg::f"), ("ws2", "pkg::f")]
        assert {c["consumer_repo"] for c in consumers} == {"a", "b"}

    def test_definitions_error_fails_closed(self):
        """definitions() raising -> the file is undetermined (manual review)."""
        fake = self._FakeSGR(
            at_line=SimpleNamespace(target_symbol_id="pkg::f"),
            callers_result=SimpleNamespace(
                sites=[self._caller_site("other-repo", "app/use.py")],
                complete=True),
            definitions_exc=self._FakeSGR.SymbolGraphUnavailable("down"),
        )
        consumers, undetermined = symbol_graph_consumers(
            ["ws1"], "myrepo", {"mod.py": [_blk(removed=(1,), head=1)]},
            reader=fake)
        assert consumers == []
        assert undetermined == ["mod.py"]

    def test_deletion_only_block_falls_back_to_first_added_line(self):
        """A block with no HEAD anchor uses the file's first added line."""
        fake = self._one_caller_reader({7: "pkg::f"})
        consumers, _ = symbol_graph_consumers(
            ["ws1"], "myrepo", {"mod.py": [_blk(removed=(7,))]},
            first_added_by_file={"mod.py": 30}, reader=fake)
        assert consumers[0]["changed_line"] == 30

    def test_deletion_only_file_has_no_anchor(self):
        """No HEAD anchor and no added line in the file -> changed_line None."""
        fake = self._one_caller_reader({7: "pkg::f"})
        consumers, _ = symbol_graph_consumers(
            ["ws1"], "myrepo", {"mod.py": [_blk(removed=(7,))]}, reader=fake)
        assert len(consumers) == 1
        assert consumers[0]["changed_line"] is None

    def test_first_non_none_anchor_kept_per_symbol(self):
        """Two blocks in the same symbol: the first anchor seen is kept."""
        fake = self._one_caller_reader({7: "pkg::f", 9: "pkg::f"})
        consumers, _ = symbol_graph_consumers(
            ["ws1"], "myrepo",
            {"mod.py": [_blk(removed=(7,)), _blk(removed=(9,), head=11),
                        _blk(removed=(9,), head=20)]}, reader=fake)
        assert consumers[0]["changed_line"] == 11


class TestPlane1FileScope:
    """Plane-1 file scope is language- and repo-agnostic: keyed on source-code
    extension (any symbol-graph language), not a lambda/*.py path."""

    def test_includes_shared_and_non_handler_modules(self):
        """shared/*.py and non-handler lambda modules are in plane-1 scope --
        exactly the high-fan-out code the handler-only heuristic missed."""
        changed = [
            "lambda/shared/pr_metadata.py",
            "lambda/shared/model_client.py",
            "lambda/process-pr-check/check_handlers/breaking_changes.py",
            "lambda/analyze-pr/diff_symbol_resolver.py",
        ]
        assert _plane1_file_scope(changed) == changed

    def test_includes_handler_py(self):
        """handler.py is still Python -> stays in plane-1 scope (handlers can be
        imported too; widening is additive, not a swap)."""
        assert _plane1_file_scope(["lambda/hello/handler.py"]) == [
            "lambda/hello/handler.py"
        ]

    def test_includes_all_symbol_graph_languages_any_path(self):
        """A changed source file of ANY symbol-graph language is in scope,
        regardless of repo layout (Go/C#/TS/TSX/Java/ABAP, not under lambda/)."""
        changed = [
            "binding/binding.go",                         # Go, repo root pkg
            "src/ClientApp/ViewModels/CatalogItemViewModel.cs",  # C#
            "src/utils/accept.ts",                        # TS
            "ui/src/App.tsx",                             # TSX
            "src/main/java/com/acme/Widget.java",         # Java
            "src/zcl_thing.abap",                         # ABAP
        ]
        assert _plane1_file_scope(changed) == changed

    def test_excludes_tests_all_conventions(self):
        """Test modules carry no production consumers and are excluded across
        per-language conventions (dir-based and co-located)."""
        assert _plane1_file_scope([
            "lambda/tests/unit/test_check_breaking_changes.py",
            "lambda/shared/tests/test_pr_metadata.py",
            "binding/form_mapping_test.go",               # Go co-located
            "src/utils/accept.test.ts",                   # TS co-located
            "src/router/trie.spec.ts",
            "tests/Basket.UnitTests/BasketServiceTests.cs",  # C#
            "src/test/java/com/acme/WidgetTest.java",
        ]) == []

    def test_excludes_non_code(self):
        """Terraform, config, docs and other non-code files carry no resolvable
        symbol and are not plane-1 targets."""
        assert _plane1_file_scope([
            "terraform/lambda.tf",
            "lambda/hello/config.yaml",
            "go.mod",
            "package.json",
            "README.md",
        ]) == []


class TestPlane1ScopeWidening:
    """a shared/*.py-only PR now reaches plane 1 instead of an early
    PASS, and its real cross-file consumers surface as line-anchored WARN
    findings. Scope resolution is patched and the symbol-graph reader is
    injected, so no live AWS is touched."""

    def _reader_with_caller(self, consumer_file):
        return TestSymbolGraphConsumers._FakeSGR(
            at_line=SimpleNamespace(target_symbol_id="python:lambda.shared.pr_metadata::fetch_pr_metadata"),
            callers_result=SimpleNamespace(
                sites=[SimpleNamespace(
                    repo="outcome-ops-ai-assist",
                    file_path=consumer_file, line=88,
                    source_symbol_id="python:lambda.process-pr-check.handler::run")],
                complete=True),
        )

    @patch('shared.pr_check_scope.resolve_pr_check_workspace_scope',
           return_value=["ws-eng"])
    def test_shared_only_pr_same_repo_consumer_is_pass(self, _mock_scope):
        """shared/*.py change whose only graph consumer is in the SAME repo ->
        PASS: same-repo code deploys together, so no contract can break.
        Plane 1 still ran (the early-exit PASS would not say 'Scanned')."""
        reader = self._reader_with_caller("lambda/process-pr-check/handler.py")
        result = check_breaking_changes(
            "BREAKING_CHANGES", 123, "bcarpio/outcome-ops-ai-assist",
            ["lambda/shared/pr_metadata.py"], "query-kb-lambda",
            anchors={"lambda/shared/pr_metadata.py": [10, 25]},
            change_blocks={"lambda/shared/pr_metadata.py": [
                _blk(removed=(10,), head=10), _blk(removed=(25,), head=25)]},
            reader=reader,
        )
        assert result["status"] == "PASS"
        assert result["findings"] == []
        assert any("Scanned 1 code module" in d for d in result["details"])
        assert not any("process-pr-check/handler.py" in d for d in result["details"])

    @patch('shared.pr_check_scope.resolve_pr_check_workspace_scope',
           return_value=["ws-eng"])
    def test_shared_only_pr_no_consumers_is_pass(self, _mock_scope):
        """shared/*.py change with NO graph consumers -> genuine PASS (true safe),
        not an early-exit PASS: plane 1 actually ran."""
        reader = TestSymbolGraphConsumers._FakeSGR(
            at_line=SimpleNamespace(target_symbol_id="python:lambda.shared.x::y"),
        )  # empty callers + importers
        result = check_breaking_changes(
            "BREAKING_CHANGES", 123, "bcarpio/outcome-ops-ai-assist",
            ["lambda/shared/x.py"], "query-kb-lambda",
            anchors={"lambda/shared/x.py": [5]},
            change_blocks={"lambda/shared/x.py": [_blk(removed=(5,), head=5)]},
            reader=reader,
        )
        assert result["status"] == "PASS"
        assert result["findings"] == []
        assert any("Scanned 1 code module" in d for d in result["details"])

    @patch('shared.pr_check_scope.resolve_pr_check_workspace_scope',
           return_value=["ws-eng"])
    def test_shared_only_graph_unavailable_fails_closed(self, _mock_scope):
        """Graph unavailable on a shared-only PR -> WARN (manual review), never a
        silent safe PASS (ADR-054 fail-closed)."""
        reader = TestSymbolGraphConsumers._FakeSGR(
            raise_exc=TestSymbolGraphConsumers._FakeSGR.SymbolGraphUnavailable("down"))
        result = check_breaking_changes(
            "BREAKING_CHANGES", 123, "bcarpio/outcome-ops-ai-assist",
            ["lambda/shared/x.py"], "query-kb-lambda",
            anchors={"lambda/shared/x.py": [5]},
            change_blocks={"lambda/shared/x.py": [_blk(removed=(5,), head=5)]},
            reader=reader,
        )
        assert result["status"] == "WARN"
        assert any("manual review" in d.lower() for d in result["details"])

    def test_handler_only_pr_without_anchors_unchanged(self):
        """Regression: a handler.py-only PR with no anchors and no resolved
        workspace scope keeps the heuristic path and does not invoke plane 1."""
        with patch('breaking_changes_handler.query_vector_search', return_value=[]):
            result = check_breaking_changes(
                "BREAKING_CHANGES", 123, "owner/repo",
                ["lambda/hello/handler.py"], "query-kb-lambda",
            )
        assert result["status"] == "PASS"
        assert result["findings"] == []

    @patch('shared.pr_check_scope.resolve_pr_check_workspace_scope',
           return_value=["ws-eng"])
    def test_no_change_blocks_fails_closed(self, _mock_scope):
        """change_blocks=None with plane-1 files -> every plane-1 file is a
        manual-review WARN, never silently skipped."""
        reader = TestSymbolGraphConsumers._FakeSGR(
            at_line=SimpleNamespace(target_symbol_id="pkg::f"))
        result = check_breaking_changes(
            "BREAKING_CHANGES", 123, "bcarpio/outcome-ops-ai-assist",
            ["lambda/shared/x.py", "lambda/shared/y.py"], "query-kb-lambda",
            anchors={"lambda/shared/x.py": [5]},
            change_blocks=None, reader=reader,
        )
        assert result["status"] == "WARN"
        assert result["findings"] == []
        assert reader.lines_queried == []
        text = "\n".join(result["details"])
        assert "lambda/shared/x.py" in text and "lambda/shared/y.py" in text
        assert "manual review" in text.lower()

    @patch('shared.pr_check_scope.resolve_pr_check_workspace_scope',
           return_value=["ws-eng"])
    def test_file_missing_from_change_blocks_fails_closed(self, _mock_scope):
        """A plane-1 file the worker could not diff (absent from
        change_blocks) is a manual-review WARN, never treated as unchanged."""
        reader = TestSymbolGraphConsumers._FakeSGR(
            at_line=SimpleNamespace(target_symbol_id="pkg::f"))
        result = check_breaking_changes(
            "BREAKING_CHANGES", 123, "bcarpio/outcome-ops-ai-assist",
            ["lambda/shared/x.py", "lambda/shared/y.py"], "query-kb-lambda",
            anchors={},
            change_blocks={"lambda/shared/x.py": []},
            reader=reader,
        )
        assert result["status"] == "WARN"
        text = "\n".join(result["details"])
        assert "lambda/shared/y.py" in text
        assert "lambda/shared/x.py" not in text.split("Could not determine")[-1]
        assert "manual review" in text.lower()

    @patch('shared.pr_check_scope.resolve_pr_check_workspace_scope',
           return_value=["ws-eng"])
    def test_deletion_only_consumer_in_details_without_finding(self, _mock_scope):
        """Deletion-only block in a file with no added lines: the consumer is
        listed in details, but no Finding is emitted (ADR-031)."""
        reader = TestSymbolGraphConsumers._FakeSGR(
            at_line=SimpleNamespace(target_symbol_id="pkg::gone"),
            callers_result=SimpleNamespace(sites=[SimpleNamespace(
                repo="consumer", file_path="app/use.py", line=3,
                source_symbol_id="x")], complete=True),
        )
        result = check_breaking_changes(
            "BREAKING_CHANGES", 123, "bcarpio/outcome-ops-ai-assist",
            ["lambda/shared/x.py"], "query-kb-lambda",
            anchors={},
            change_blocks={"lambda/shared/x.py": [_blk(removed=(8, 9))]},
            reader=reader,
        )
        assert result["status"] == "WARN"
        assert result["findings"] == []
        assert any("consumer/app/use.py:3" in d for d in result["details"])

    @patch('shared.pr_check_scope.resolve_pr_check_workspace_scope',
           return_value=["ws-eng"])
    def test_plane1_warn_drops_plane2_pass_text(self, _mock_scope):
        """With a plane-1 contract change on a handler PR whose plane 2 found
        nothing, the plane-2 'safe' lines are removed; the Modified line stays."""
        reader = TestSymbolGraphConsumers._FakeSGR(
            at_line=SimpleNamespace(
                target_symbol_id="python:lambda.hello.handler::handler"),
            callers_result=SimpleNamespace(sites=[SimpleNamespace(
                repo="consumer", file_path="app/use.py", line=3,
                source_symbol_id="x")], complete=True),
            definitions_result=SimpleNamespace(sites=[SimpleNamespace(
                repo="outcome-ops-ai-assist", file_path="lambda/hello/handler.py",
                line=1, source_symbol_id="m",
                signature={"params": [{"name": "event"}, {"name": "context"}]})],
                complete=True),
        )
        with patch('breaking_changes_handler.query_vector_search', return_value=[]):
            result = check_breaking_changes(
                "BREAKING_CHANGES", 123, "bcarpio/outcome-ops-ai-assist",
                ["lambda/hello/handler.py"], "query-kb-lambda",
                anchors={"lambda/hello/handler.py": [4]},
                change_blocks={"lambda/hello/handler.py": [_blk(removed=(4,), head=4)]},
                head_texts={"lambda/hello/handler.py":
                            "def handler(event):\n    return 1\n"},
                reader=reader,
            )
        assert result["status"] == "WARN"
        details = result["details"]
        assert "Changes appear safe to merge." not in details
        assert "No direct consumers detected in knowledge base." not in details
        assert "These may be new handlers, internal-only, or not yet documented." not in details
        assert any(d.startswith("Modified 1 file(s)") for d in details)
        assert len(result["findings"]) == 1

    @patch('shared.pr_check_scope.resolve_pr_check_workspace_scope',
           return_value=["ws-eng"])
    def test_plane1_no_consumers_keeps_plane2_pass_text(self, _mock_scope):
        """No plane-1 signal -> the plane-2 PASS wording is untouched."""
        reader = TestSymbolGraphConsumers._FakeSGR(at_line=None)
        with patch('breaking_changes_handler.query_vector_search', return_value=[]):
            result = check_breaking_changes(
                "BREAKING_CHANGES", 123, "bcarpio/outcome-ops-ai-assist",
                ["lambda/hello/handler.py"], "query-kb-lambda",
                anchors={"lambda/hello/handler.py": [4]},
                change_blocks={"lambda/hello/handler.py": [_blk(removed=(4,), head=4)]},
                reader=reader,
            )
        assert result["status"] == "PASS"
        assert result["message"] == "No dependencies found - safe to modify"
        assert "Changes appear safe to merge." in result["details"]


class TestSymbolGraphConsumersCrossRepo:
    """Same-repo consumers are dropped; each cross-repo consumer carries the
    changed file's base signature from the graph's defines row."""

    def _reader(self, callers, importers=(), definitions=()):
        return TestSymbolGraphConsumers._FakeSGR(
            at_line=SimpleNamespace(target_symbol_id="pkg.mod::func"),
            callers_result=SimpleNamespace(sites=list(callers), complete=True),
            importers_result=SimpleNamespace(sites=list(importers), complete=True),
            definitions_result=SimpleNamespace(sites=list(definitions), complete=True),
        )

    @staticmethod
    def _site(repo, file_path, line=1, signature=None):
        return SimpleNamespace(repo=repo, file_path=file_path, line=line,
                               source_symbol_id="s", signature=signature)

    def test_same_repo_caller_and_importer_not_reported(self):
        reader = self._reader(
            callers=[self._site("myrepo", "pkg/other.py", 5)],
            importers=[self._site("myrepo", "pkg/third.py", 2)],
        )
        consumers, undetermined = symbol_graph_consumers(
            ["ws1"], "myrepo", {"pkg/mod.py": [_blk(removed=(1,), head=1)]},
            reader=reader)
        assert consumers == []
        assert undetermined == []

    def test_base_signature_taken_from_changed_file_defines_row(self):
        sig = {"params": [{"name": "a", "type": "int"}], "returns": "str"}
        reader = self._reader(
            callers=[self._site("other", "app/use.py", 4)],
            definitions=[
                self._site("myrepo", "pkg/mod.py", 1, signature=sig),
                self._site("myrepo", "pkg/elsewhere.py", 1,
                           signature={"params": []}),
            ],
        )
        consumers, _ = symbol_graph_consumers(
            ["ws1"], "myrepo", {"pkg/mod.py": [_blk(removed=(1,), head=1)]},
            reader=reader)
        assert len(consumers) == 1
        assert consumers[0]["base_signature"] == sig

    def test_base_signature_none_when_ambiguous_or_missing(self):
        reader = self._reader(
            callers=[self._site("other", "app/use.py", 4)],
            definitions=[
                self._site("myrepo", "pkg/mod.py", 1, signature={"params": []}),
                self._site("myrepo", "pkg/mod.py", 9,
                           signature={"params": [{"name": "x"}]}),
            ],
        )
        consumers, _ = symbol_graph_consumers(
            ["ws1"], "myrepo", {"pkg/mod.py": [_blk(removed=(1,), head=1)]},
            reader=reader)
        assert consumers[0]["base_signature"] is None

        reader = self._reader(callers=[self._site("other", "app/use.py", 4)])
        consumers, _ = symbol_graph_consumers(
            ["ws1"], "myrepo", {"pkg/mod.py": [_blk(removed=(1,), head=1)]},
            reader=reader)
        assert consumers[0]["base_signature"] is None


class TestClassifyContractChange:
    """Pure classification of a changed symbol's contract move."""

    SID = "python:pkg.mod::func"
    BASE = {"params": [{"name": "a", "type": "int"}, {"name": "b"}],
            "returns": "str"}

    @staticmethod
    def _sig(params, returns=None):
        return SimpleNamespace(
            params=tuple(SimpleNamespace(name=n, type=t) for n, t in params),
            returns=returns)

    def test_head_unparsed_is_unknown(self):
        assert _classify_contract_change(self.SID, self.BASE, None) == "unknown"

    def test_symbol_absent_at_head_is_removed(self):
        assert _classify_contract_change(
            self.SID, self.BASE, {"python:pkg.mod::other": None}) == "removed"

    def test_removed_even_without_base_signature(self):
        assert _classify_contract_change(self.SID, None, {}) == "removed"

    def test_equal_signatures_is_body(self):
        head = {self.SID: self._sig([("a", "int"), ("b", None)], "str")}
        assert _classify_contract_change(self.SID, self.BASE, head) == "body"

    def test_param_added_is_signature(self):
        head = {self.SID: self._sig([("a", "int"), ("b", None), ("c", None)], "str")}
        assert _classify_contract_change(self.SID, self.BASE, head) == "signature"

    def test_param_renamed_is_signature(self):
        head = {self.SID: self._sig([("a", "int"), ("bb", None)], "str")}
        assert _classify_contract_change(self.SID, self.BASE, head) == "signature"

    def test_param_type_change_is_signature(self):
        head = {self.SID: self._sig([("a", "float"), ("b", None)], "str")}
        assert _classify_contract_change(self.SID, self.BASE, head) == "signature"

    def test_param_reorder_is_signature(self):
        head = {self.SID: self._sig([("b", None), ("a", "int")], "str")}
        assert _classify_contract_change(self.SID, self.BASE, head) == "signature"

    def test_return_type_only_change_is_signature(self):
        head = {self.SID: self._sig([("a", "int"), ("b", None)], "bytes")}
        assert _classify_contract_change(self.SID, self.BASE, head) == "signature"

    def test_return_type_dropped_is_signature(self):
        head = {self.SID: self._sig([("a", "int"), ("b", None)])}
        assert _classify_contract_change(self.SID, self.BASE, head) == "signature"

    def test_base_signature_none_is_unknown(self):
        head = {self.SID: self._sig([("a", None)])}
        assert _classify_contract_change(self.SID, None, head) == "unknown"

    def test_head_signature_none_is_unknown(self):
        assert _classify_contract_change(
            self.SID, self.BASE, {self.SID: None}) == "unknown"

    def test_malformed_base_is_unknown(self):
        head = {self.SID: self._sig([("a", None)])}
        assert _classify_contract_change(
            self.SID, {"params": "nope"}, head) == "unknown"
        assert _classify_contract_change(
            self.SID, {"params": [{"type": "int"}]}, head) == "unknown"

    def test_head_in_graph_dict_shape_compares(self):
        head = {self.SID: {"params": [{"name": "a", "type": "int"},
                                      {"name": "b"}], "returns": "str"}}
        assert _classify_contract_change(self.SID, self.BASE, head) == "body"

    def test_head_object_without_params_is_unknown(self):
        head = {self.SID: SimpleNamespace(returns="str")}
        assert _classify_contract_change(self.SID, self.BASE, head) == "unknown"


class TestHeadSignatures:
    """Head-side parse through the bundled symbol-graph extractor."""

    def test_python_head_signatures(self):
        out = _head_signatures(
            "lambda/shared/m.py",
            "def f(a: int, b) -> str:\n    return 1\n\nclass C:\n    pass\n")
        assert set(out) == {"python:lambda.shared.m::f", "python:lambda.shared.m::C"}
        sig = out["python:lambda.shared.m::f"]
        assert [(p.name, p.type) for p in sig.params] == [("a", "int"), ("b", None)]
        assert sig.returns == "str"
        assert out["python:lambda.shared.m::C"] is None

    def test_no_head_text_is_none(self):
        assert _head_signatures("lambda/shared/m.py", None) is None

    def test_unknown_language_is_none(self):
        assert _head_signatures("lambda/shared/m.rb", "def f; end") is None

    def test_excluded_path_is_none(self):
        assert _head_signatures("node_modules/x/m.py", "def f():\n    pass\n") is None

    def test_extractor_raising_is_none(self):
        import extractor
        with patch.object(extractor, "extract_facts_from_bytes",
                          side_effect=RuntimeError("parse boom")):
            assert _head_signatures("lambda/shared/m.py", "def f(): pass\n") is None

    def test_missing_extractor_package_is_none(self):
        with patch.dict(sys.modules, {"extractor": None}):
            assert _head_signatures("lambda/shared/m.py", "def f(): pass\n") is None

    def test_conflicting_duplicate_definitions_map_to_none(self):
        import extractor
        sid = "python:lambda.shared.m::f"
        facts = [
            SimpleNamespace(kind="defines", target_symbol_id=sid,
                            signature=SimpleNamespace(params=(), returns=None)),
            SimpleNamespace(kind="calls", target_symbol_id="x", signature=None),
            SimpleNamespace(kind="defines", target_symbol_id=sid,
                            signature=SimpleNamespace(
                                params=(SimpleNamespace(name="a", type=None),),
                                returns=None)),
        ]
        with patch.object(extractor, "extract_facts_from_bytes",
                          return_value=iter(facts)):
            out = _head_signatures("lambda/shared/m.py", "irrelevant")
        assert out == {sid: None}


class TestPlane1ContractVerdict:
    """check_breaking_changes plane-1 verdict: cross-repo consumers WARN only
    on a removed symbol or a changed signature; body-only is listed; anything
    that cannot be compared fails closed to manual review."""

    PATH = "lambda/shared/pr_metadata.py"
    SID = "python:lambda.shared.pr_metadata::fetch_pr_metadata"
    BASE_SIG = {"params": [{"name": "provider"}, {"name": "pr_number"}]}

    def _reader(self, base_signature=BASE_SIG, consumer_repo="eng-consumer"):
        return TestSymbolGraphConsumers._FakeSGR(
            at_line=SimpleNamespace(target_symbol_id=self.SID),
            callers_result=SimpleNamespace(sites=[SimpleNamespace(
                repo=consumer_repo, file_path="app/service.py", line=17,
                source_symbol_id="app.service::process")], complete=True),
            definitions_result=SimpleNamespace(sites=[SimpleNamespace(
                repo="outcome-ops-ai-assist", file_path=self.PATH, line=10,
                source_symbol_id="m", signature=base_signature)], complete=True),
        )

    def _run(self, reader, head_texts):
        path = self.PATH
        with patch('shared.pr_check_scope.resolve_pr_check_workspace_scope',
                   return_value=["ws-eng"]) as mock_scope:
            result = check_breaking_changes(
                "BREAKING_CHANGES", 123, "bcarpio/outcome-ops-ai-assist",
                [path], "query-kb-lambda",
                anchors={path: [10]},
                change_blocks={path: [_blk(removed=(10,), head=10)]},
                head_texts=head_texts, provider="gitlab", reader=reader,
            )
        return result, mock_scope

    def test_scope_resolved_with_provider(self):
        _, mock_scope = self._run(self._reader(), {})
        assert mock_scope.call_args.kwargs["provider"] == "gitlab"

    def test_signature_change_warns_with_anchored_finding(self):
        head = "def fetch_pr_metadata(provider, pr_number, extra):\n    return 1\n"
        result, _ = self._run(self._reader(), {self.PATH: head})
        assert result["status"] == "WARN"
        assert result["message"] == (
            "Contract change with consumers in other repos (symbol graph)")
        assert len(result["findings"]) == 1
        f = result["findings"][0]
        assert f["path"] == self.PATH and f["line"] == 10
        assert "changed signature" in f["message"]
        assert "eng-consumer/app/service.py:17" in f["message"]

    def test_two_consumers_of_one_symbol_share_one_classification(self):
        reader = self._reader()
        reader._callers = SimpleNamespace(sites=[
            SimpleNamespace(repo="eng-consumer", file_path="app/a.py", line=1,
                            source_symbol_id="a"),
            SimpleNamespace(repo="ops-consumer", file_path="app/b.py", line=2,
                            source_symbol_id="b"),
        ], complete=True)
        head = "def fetch_pr_metadata(provider):\n    return 1\n"
        with patch.object(handler_module, "_head_signatures",
                          wraps=handler_module._head_signatures) as spy:
            result, _ = self._run(reader, {self.PATH: head})
        assert spy.call_count == 1
        assert result["status"] == "WARN"
        assert len(result["findings"]) == 2

    def test_removed_symbol_warns(self):
        head = "def renamed(provider, pr_number):\n    return 1\n"
        result, _ = self._run(self._reader(), {self.PATH: head})
        assert result["status"] == "WARN"
        assert len(result["findings"]) == 1
        assert "removed or renamed" in result["findings"][0]["message"]

    def test_body_only_change_passes_and_lists_consumer(self):
        head = "def fetch_pr_metadata(provider, pr_number):\n    return 2\n"
        result, _ = self._run(self._reader(), {self.PATH: head})
        assert result["status"] == "PASS"
        assert result["findings"] == []
        assert result["message"] == "No contract changes for consumers in other repos"
        assert any(
            "Behaviour changed (signature unchanged); consumers in eng-consumer: "
            "app/service.py:17" in d for d in result["details"])

    def test_base_signature_none_warns_manual_review(self):
        head = "def fetch_pr_metadata(provider, pr_number):\n    return 2\n"
        result, _ = self._run(self._reader(base_signature=None), {self.PATH: head})
        assert result["status"] == "WARN"
        assert result["message"] == (
            f"Could not compare signature for {self.SID} - manual review")
        assert result["findings"] == []
        assert any("eng-consumer/app/service.py:17" in d for d in result["details"])

    def test_no_head_text_warns_manual_review(self):
        result, _ = self._run(self._reader(), {})
        assert result["status"] == "WARN"
        assert "manual review" in result["message"]
        assert result["findings"] == []

    def test_head_texts_none_warns_manual_review(self):
        result, _ = self._run(self._reader(), None)
        assert result["status"] == "WARN"
        assert "manual review" in result["message"]

    def test_unknown_language_warns_manual_review(self):
        # Every plane-1 extension has an extractor today, so make the language
        # lookup miss to exercise the "no extractor for the language" branch.
        import extractor
        with patch.object(extractor, "language_for_path", return_value=None):
            result, _ = self._run(
                self._reader(),
                {self.PATH: "def fetch_pr_metadata(provider, pr_number):\n  pass\n"})
        assert result["status"] == "WARN"
        assert "manual review" in result["message"]

    def test_extractor_raises_warns_manual_review(self):
        import extractor
        with patch.object(extractor, "extract_facts_from_bytes",
                          side_effect=RuntimeError("boom")):
            result, _ = self._run(
                self._reader(), {self.PATH: "def fetch_pr_metadata(a):\n  pass\n"})
        assert result["status"] == "WARN"
        assert "manual review" in result["message"]

    def test_same_repo_consumer_with_signature_change_passes(self):
        head = "def fetch_pr_metadata(provider):\n    return 1\n"
        result, _ = self._run(
            self._reader(consumer_repo="outcome-ops-ai-assist"), {self.PATH: head})
        assert result["status"] == "PASS"
        assert result["findings"] == []

    def test_body_only_with_undetermined_file_keeps_manual_review_message(self):
        """Body-only on one file must not mask a fail-closed file's message."""
        head = "def fetch_pr_metadata(provider, pr_number):\n    return 2\n"
        with patch('shared.pr_check_scope.resolve_pr_check_workspace_scope',
                   return_value=["ws-eng"]):
            result = check_breaking_changes(
                "BREAKING_CHANGES", 123, "bcarpio/outcome-ops-ai-assist",
                [self.PATH, "lambda/shared/other.py"], "query-kb-lambda",
                anchors={self.PATH: [10]},
                change_blocks={self.PATH: [_blk(removed=(10,), head=10)]},
                head_texts={self.PATH: head}, reader=self._reader(),
            )
        assert result["status"] == "WARN"
        assert result["message"] == (
            "Consumer analysis incomplete - manual review required")


class TestHeuristicDocTypesAreCodeMapLanes:
    def test_every_heuristic_doc_type_is_a_retrieval_lane(self):
        from shared.retrieval import CODE_MAP_TYPES
        assert set(handler_module.HEURISTIC_DOC_TYPES) <= set(CODE_MAP_TYPES)

    def test_kb_vector_result_carries_doc_type(self):
        r = KbVectorResult(0.5, "t", "Code map - repo", doc_type="source-module-summary")
        assert r.doc_type == "source-module-summary"


class TestEntryPointNameAnyLanguage:
    """extract_handler_name / detect_change_type classify by role, not by
    the lambda/*/handler.py path (ADR-064)."""

    @pytest.mark.parametrize("path,expected", [
        ("lambda/hello/handler.py", "hello"),
        ("cmd/orders/main.go", "orders"),
        ("src/main/java/com/acme/OrderController.java", "OrderController"),
        ("src/Orders.Api/Program.cs", "Orders.Api"),
        ("lambda/workspace-management/main.py", "workspace-management"),
        ("services/billing/index.ts", "billing"),
        ("terraform/lambda.tf", "lambda"),
        ("infra/network/vpc.tf", "vpc"),
        ("charts/app/templates/deployment.yaml", "deployment"),
        ("lambda/shared/pr_metadata.py", "pr_metadata"),
        ("Makefile", "Makefile"),
    ])
    def test_extract_handler_name(self, path, expected):
        assert extract_handler_name(path) == expected

    def test_generic_stem_without_parent_keeps_stem(self):
        assert extract_handler_name("main.py") == "main"

    @pytest.mark.parametrize("path,expected", [
        ("charts/app/templates/deployment.yaml", "infra"),
        ("charts/app/Chart.yaml", "infra"),
        ("k8s/service.yaml", "infra"),
        ("cloudformation/stack.yaml", "infra"),
        ("modules/vpc/main.tf", "infra"),
        ("src/main/java/com/acme/OrderController.java", "logic"),
        ("lambda/schema-registry/handler.py", "logic"),  # entry point beats the schema substring
        ("src/main/java/com/acme/model/Order.java", "schema"),
        ("app/models/order.rb", "schema"),
        ("lambda/shared/util.py", "logic"),
    ])
    def test_detect_change_type(self, path, expected):
        assert detect_change_type(path) == expected

    def test_classifier_config_infra_dir(self):
        """A non-Terraform infra tool owns its configured directory."""
        cfg = handler_module_cfg(infra_dir="cdk", infra_tool="cloudformation")
        assert detect_change_type("cdk/stack.json", cfg) == "infra"


def handler_module_cfg(**kw):
    from shared.source_files import ClassifierConfig
    return ClassifierConfig(**kw)


class TestFilterByDocType:
    def test_typed_heuristic_types_kept_despite_code_map_label(self):
        """query-kb labels handler-group / infrastructure summaries
        "Code map - <repo>"; typed results are filtered by type, not label."""
        results = [
            KbVectorResult(0.9, "t", "Code map - repo", doc_type="handler-group-summary"),
            KbVectorResult(0.9, "t", "source-module-summary - repo", doc_type="source-module-summary"),
            KbVectorResult(0.9, "t", "Code map - repo", doc_type="code-map"),
            KbVectorResult(0.9, "t", "repo-overview - repo", doc_type="repo-overview"),
            KbVectorResult(1.0, "t", "Symbol graph (structural facts)", doc_type="symbol-graph"),
        ]
        kept = filter_handler_summaries(results)
        assert [r.doc_type for r in kept] == [
            "handler-group-summary", "source-module-summary", "symbol-graph"]

    def test_empty_results(self):
        assert filter_handler_summaries([]) == []


class TestHeuristicPlaneAnyLanguage:
    """Heuristic plane scope by role (ADR-064): entry points in every language
    plus IaC in every tool; files neither plane reads are reported, and a
    check that read none is NOT_EVALUATED, never PASS (ADR-054)."""

    JAVA = "src/main/java/com/acme/OrderController.java"

    def _run(self, files, **kw):
        return check_breaking_changes(
            "BREAKING_CHANGES", 7, "acme/orders", files, "query-kb-lambda", **kw)

    @patch('shared.pr_check_scope.resolve_pr_check_workspace_scope',
           return_value=["ws-eng"])
    @patch('breaking_changes_handler.lambda_client')
    def test_java_controller_in_heuristic_scope_and_doc_types(self, mock_lambda, _scope):
        mock_lambda.invoke.return_value = {
            "Payload": Mock(read=Mock(return_value=json.dumps({
                "statusCode": 200,
                "body": json.dumps({"results": [{
                    "score": 0.9,
                    "text": "BillingService calls OrderController over HTTP",
                    "source": "source-module-summary - billing",
                    "type": "source-module-summary",
                }]}),
            }).encode()))
        }
        # reader=None with no change_blocks: plane 1 fails closed; patch it out
        # so only the heuristic is exercised here.
        with patch('breaking_changes_handler.symbol_graph_consumers',
                   return_value=([], [])):
            result = self._run([self.JAVA], anchors={self.JAVA: [4]},
                               change_blocks={self.JAVA: []})
        sent = json.loads(mock_lambda.invoke.call_args.kwargs["Payload"])
        assert "source-module-summary" in sent["docTypes"]
        assert "OrderController" in sent["query"]
        assert result["status"] == "WARN"
        assert "consumer(s) detected" in result["message"]
        assert result["findings"][0]["path"] == self.JAVA
        assert result["findings"][0]["line"] == 4

    @patch('breaking_changes_handler.query_vector_search')
    def test_helm_template_is_infra_and_skips_query(self, mock_query):
        result = self._run(["charts/app/templates/deployment.yaml"])
        mock_query.assert_not_called()
        assert result["status"] == "PASS"
        assert any("infra changes" in d for d in result["details"])

    def test_ruby_model_only_is_not_evaluated(self):
        result = self._run(["app/models/order.rb"])
        assert result["status"] == "NOT_EVALUATED"
        assert result["message"] == (
            "Not evaluated: no entry points changed; "
            "no symbol-graph extractor for Ruby")
        assert result["details"] == [
            "- `app/models/order.rb`: not evaluated (no entry points changed; "
            "no symbol-graph extractor for Ruby)"]
        assert result["findings"] == []

    def test_multiple_languages_named_in_summary(self):
        result = self._run(["app/models/order.rb", "src/lib/util.js", "README.md"])
        assert result["status"] == "NOT_EVALUATED"
        assert result["message"].endswith("no symbol-graph extractor for JavaScript, Ruby")
        assert len(result["details"]) == 2

    def test_docs_only_still_pass(self):
        result = self._run(["README.md", "docs/guide.md", "package.json"])
        assert result["status"] == "PASS"
        assert "No schema, logic, or infrastructure changes" in result["message"]

    @patch('breaking_changes_handler.query_vector_search', return_value=[])
    def test_partial_coverage_clause_and_details(self, _mock_query):
        result = self._run(["app/controllers/orders_controller.rb",
                            "app/models/order.rb", "terraform/main.tf"])
        assert result["status"] == "PASS"
        assert result["message"].endswith("(2 of 3 changed files evaluated)")
        assert ("- `app/models/order.rb`: not evaluated (no entry points changed; "
                "no symbol-graph extractor for Ruby)") in result["details"]

    @patch('breaking_changes_handler.query_vector_search',
           side_effect=RuntimeError("KB down"))
    def test_query_failure_without_plane1_is_not_evaluated(self, _mock_query, caplog):
        result = self._run(["app/controllers/orders_controller.rb"])
        assert result["status"] == "NOT_EVALUATED"
        assert result["message"] == "Not evaluated: analysis failed"
        assert result["details"] == [
            "- `app/controllers/orders_controller.rb`: not evaluated (analysis failed)"]
        assert "KB down" in caplog.text

    @patch('breaking_changes_handler.query_vector_search',
           side_effect=RuntimeError("KB down"))
    def test_query_failure_with_other_file_read_adds_clause(self, _mock_query):
        result = self._run(["app/controllers/orders_controller.rb", "k8s/svc.yaml"])
        assert result["status"] == "PASS"
        assert result["message"].endswith("(1 of 2 changed files evaluated)")
        assert ("- `app/controllers/orders_controller.rb`: not evaluated "
                "(analysis failed)") in result["details"]

    @patch('shared.pr_check_scope.resolve_pr_check_workspace_scope',
           return_value=["ws-eng"])
    @patch('breaking_changes_handler.query_vector_search',
           side_effect=RuntimeError("KB down"))
    def test_query_failure_on_plane1_file_counts_as_read(self, _mock_query, _scope):
        """With plane 1 running, handler.py is read by it, so a heuristic
        failure alone does not make it unread."""
        reader = TestSymbolGraphConsumers._FakeSGR(at_line=None)
        result = self._run(
            ["lambda/hello/handler.py"],
            anchors={"lambda/hello/handler.py": [4]},
            change_blocks={"lambda/hello/handler.py": [_blk(removed=(4,), head=4)]},
            reader=reader)
        assert result["status"] == "PASS"
        assert "evaluated)" not in result["message"]

    @patch('breaking_changes_handler.query_vector_search',
           side_effect=RuntimeError("KB down"))
    def test_query_failure_without_scope_on_plane1_file_is_unread(self, _mock_query):
        result = self._run(["lambda/hello/handler.py"])
        assert result["status"] == "NOT_EVALUATED"
        assert result["details"] == [
            "- `lambda/hello/handler.py`: not evaluated (analysis failed)"]

    def test_classifier_config_exclude_pattern(self):
        """An excluded path is not evaluable, so it is neither read nor
        reported."""
        result = self._run(["app/models/order.rb"],
                           classifier_config={"exclude_patterns": ["app/*"]})
        assert result["status"] == "PASS"

    def test_duplicate_paths_counted_once(self):
        result = self._run(["app/models/order.rb", "app/models/order.rb"])
        assert result["status"] == "NOT_EVALUATED"
        assert len(result["details"]) == 1

    def test_plane1_test_marker_file_reason(self):
        """A symbol-graph-language file plane 1 skips by its test markers but
        the classifier calls source gets the plain reason."""
        reason = handler_module._uncovered_reason(
            SimpleNamespace(path="lib/foo_test.go", language="go"))
        assert reason == "no entry points changed"
        assert handler_module._not_evaluated_summary(
            {"lib/foo_test.go": reason}) == "no entry points changed"


class TestHeuristicNeverClaimsSafety:
    """ADR-054: the low-confidence heuristic must never produce a "safe"
    verdict on its own."""

    @patch('breaking_changes_handler.query_vector_search')
    def test_infra_only_pass_is_heuristic_wording(self, _mock_query):
        result = check_breaking_changes(
            "BREAKING_CHANGES", 1, "acme/infra", ["terraform/lambda.tf"], "query-kb-lambda")
        assert result["status"] == "PASS"
        assert result["message"] == (
            "No consumers found by the low-confidence heuristic "
            "(no symbol-graph coverage for these files)")
        assert "Changes appear safe to merge." not in result["details"]
        assert handler_module._HEURISTIC_ONLY_DETAIL in result["details"]
        assert not any("safe to" in d for d in result["details"])

    @patch('shared.pr_check_scope.resolve_pr_check_workspace_scope',
           return_value=["ws-eng"])
    def test_plane1_ran_appends_heuristic_only_paths(self, _mock_scope):
        reader = TestSymbolGraphConsumers._FakeSGR(at_line=None)
        with patch('breaking_changes_handler.query_vector_search', return_value=[]):
            result = check_breaking_changes(
                "BREAKING_CHANGES", 123, "bcarpio/outcome-ops-ai-assist",
                ["lambda/hello/handler.py", "terraform/lambda.tf", "k8s/svc.yaml"],
                "query-kb-lambda",
                anchors={"lambda/hello/handler.py": [4]},
                change_blocks={"lambda/hello/handler.py": [_blk(removed=(4,), head=4)]},
                reader=reader,
            )
        assert result["status"] == "PASS"
        assert result["message"] == (
            "No dependencies found - safe to modify "
            "(heuristic only for: terraform/lambda.tf, k8s/svc.yaml)")

    @patch('breaking_changes_handler.query_vector_search', return_value=[])
    def test_heuristic_only_with_unread_keeps_count_clause(self, _mock_query):
        result = check_breaking_changes(
            "BREAKING_CHANGES", 1, "acme/app",
            ["app/controllers/orders_controller.rb", "app/models/order.rb"],
            "query-kb-lambda")
        assert result["status"] == "PASS"
        assert result["message"] == (
            "No consumers found by the low-confidence heuristic "
            "(no symbol-graph coverage for these files) (1 of 2 changed files evaluated)")


class TestPlane1UnavailableIsUnread:
    """Without a resolved workspace scope plane 1 cannot run: files only
    plane 1 would read are unread ("symbol graph unavailable")."""

    @pytest.mark.parametrize("scope", [None, []])
    def test_shared_only_failed_scope_is_not_evaluated(self, scope):
        files = ["lambda/shared/pr_metadata.py", "lambda/shared/util.py"]
        with patch('shared.pr_check_scope.resolve_pr_check_workspace_scope',
                   return_value=scope):
            result = check_breaking_changes(
                "BREAKING_CHANGES", 1, "acme/app", files, "query-kb-lambda")
        assert result["status"] == "NOT_EVALUATED"
        assert result["message"] == "Not evaluated: symbol graph unavailable"
        assert result["details"] == [
            "- `lambda/shared/pr_metadata.py`: not evaluated (symbol graph unavailable)",
            "- `lambda/shared/util.py`: not evaluated (symbol graph unavailable)",
        ]

    def test_scope_resolution_raises_is_not_evaluated(self):
        with patch('shared.pr_check_scope.resolve_pr_check_workspace_scope',
                   side_effect=RuntimeError("ddb down")):
            result = check_breaking_changes(
                "BREAKING_CHANGES", 1, "acme/app",
                ["lambda/shared/util.py"], "query-kb-lambda")
        assert result["status"] == "NOT_EVALUATED"
        assert result["message"] == "Not evaluated: symbol graph unavailable"

    @patch('breaking_changes_handler.query_vector_search', return_value=[])
    def test_mix_heuristic_read_some_failed_scope(self, _mock_query):
        files = ["lambda/hello/handler.py", "lambda/shared/util.py", "terraform/main.tf"]
        with patch('shared.pr_check_scope.resolve_pr_check_workspace_scope',
                   return_value=None):
            result = check_breaking_changes(
                "BREAKING_CHANGES", 1, "acme/app", files, "query-kb-lambda")
        assert result["status"] == "PASS"
        assert result["message"] == (
            "No consumers found by the low-confidence heuristic "
            "(no symbol-graph coverage for these files) (2 of 3 changed files evaluated)")
        assert result["details"][-1] == (
            "- `lambda/shared/util.py`: not evaluated (symbol graph unavailable)")
        assert not any("handler.py`: not evaluated" in d for d in result["details"])


# ---------------------------------------------------------------------------
# Live-fixture shapes: a new function appended after the LAST function of a
# file must not be reported as a change to that function (ADR-054 plane 1,
# new-definition rule). The graph's file index is start-line only, emulated
# here from a real extractor parse of the BASE text.
# ---------------------------------------------------------------------------

_FIXTURE_REPO = "polyglot-shared"
_CONSUMER_REPO = "polyglot-consumer"


def _writer_signature(sig):
    """The symbol-graph writer's stored shape for an extractor Signature."""
    if sig is None:
        return None
    return {
        "params": [{"name": p.name, **({"type": p.type} if p.type else {})}
                   for p in sig.params],
        **({"returns": sig.returns} if sig.returns else {}),
    }


def _base_graph_reader(path, base_text, with_signatures=True):
    """A fake reader whose defines rows are the extractor's parse of
    ``base_text``: ``at(line)`` follows the start-line-only rule, every
    symbol has one caller in another repo, and ``definitions`` returns the
    base row (with the writer-shaped signature unless disabled)."""
    import extractor

    language = extractor.language_for_path(path)
    defines = [f for f in extractor.extract_facts_from_bytes(
        path, language, base_text.encode("utf-8")) if f.kind == "defines"]
    ordered = sorted(defines, key=lambda f: (f.line, len(f.target_symbol_id)))
    n_lines = len(base_text.splitlines()) + 5

    by_line = {}
    for line in range(1, n_lines + 1):
        enclosing = [f for f in ordered if f.line <= line]
        if enclosing:
            by_line[line] = enclosing[-1].target_symbol_id

    rows = {
        f.target_symbol_id: SimpleNamespace(
            repo=_FIXTURE_REPO, file_path=path, line=f.line,
            source_symbol_id=f.source_symbol_id,
            signature=_writer_signature(f.signature) if with_signatures else None)
        for f in defines
    }

    class _Reader(TestSymbolGraphConsumers._FakeSGR):
        def callers(self, ws, sid):
            return SimpleNamespace(sites=[SimpleNamespace(
                repo=_CONSUMER_REPO, file_path="app/use.txt", line=7,
                source_symbol_id="app::main")], complete=True)

        def definitions(self, ws, sid):
            row = rows.get(sid)
            return SimpleNamespace(sites=[row] if row else [], complete=True)

    return _Reader(by_line=by_line)


def _blocks_for(path, base_text, head_text):
    from shared import pr_diff

    diff = pr_diff.compute_file_diff(
        base_text.encode("utf-8"), head_text.encode("utf-8"), path)
    return pr_diff.change_blocks(diff)


_JAVA_PATH = "src/main/java/com/acme/MathUtils.java"
_JAVA_BASE = """package com.acme;

public class MathUtils {
    public int add(int a, int b) {
        return a + b;
    }

    public int multiply(int a, int b) {
        return a * b;
    }
}
"""
_JAVA_HEAD = _JAVA_BASE.replace("""        return a * b;
    }
}
""", """        return a * b;
    }

    /** Integer division. */
    public int divide(int a, int b) {
        return a / b;
    }
}
""")

_GO_PATH = "mathx/mathx.go"
_GO_BASE = """package mathx

func Add(a, b int) int {
\treturn a + b
}

func Multiply(a, b int) int {
\treturn a * b
}
"""
_GO_HEAD = _GO_BASE + """
// Divide divides a by b.
func Divide(a, b int) int {
\treturn a / b
}

func Parse(s string) (int, error) {
\treturn 0, nil
}
"""

_TS_PATH = "src/mathx.ts"
_TS_BASE = """export function add(a: number, b: number): number {
  return a + b;
}

export function multiply(a: number, b: number): number {
  return a * b;
}
"""
_TS_HEAD = _TS_BASE + """
export function divide(a: number, b: number): number {
  return a / b;
}
"""

_CS_PATH = "src/Acme/MathUtils.cs"
_CS_BASE = """namespace Acme
{
    public class MathUtils
    {
        public int Add(int a, int b)
        {
            return a + b;
        }

        public int Multiply(int a, int b)
        {
            return a * b;
        }
    }
}
"""
_CS_HEAD = _CS_BASE.replace("""            return a * b;
        }
    }
""", """            return a * b;
        }

        public int Divide(int a, int b)
        {
            return a / b;
        }
    }
""")

_PY_PATH = "lambda/shared/mathx.py"
_PY_BASE = """def add(a, b):
    return a + b


def multiply(a, b):
    return a * b
"""
_PY_HEAD = _PY_BASE + """

@cached
def divide(a, b):
    return a / b
"""

_APPEND_FIXTURES = [
    pytest.param(_JAVA_PATH, _JAVA_BASE, _JAVA_HEAD, id="java"),
    pytest.param(_GO_PATH, _GO_BASE, _GO_HEAD, id="go"),
    pytest.param(_TS_PATH, _TS_BASE, _TS_HEAD, id="typescript"),
    pytest.param(_CS_PATH, _CS_BASE, _CS_HEAD, id="csharp"),
    pytest.param(_PY_PATH, _PY_BASE, _PY_HEAD, id="python"),
]


class TestNewDefinitionAfterLastSymbol:
    """New-definition rule: an insertion that starts a new definition is a new
    sibling, not a change to the symbol the start-line-only index returns."""

    @pytest.mark.parametrize("path,base,head", _APPEND_FIXTURES)
    def test_appended_function_is_not_a_change_to_the_last_one(self, path, base, head):
        blocks = _blocks_for(path, base, head)
        assert blocks and all(not b.removed_base_lines for b in blocks)
        consumers, undetermined = symbol_graph_consumers(
            ["ws1"], _FIXTURE_REPO, {path: blocks},
            reader=_base_graph_reader(path, base), head_texts={path: head})
        assert consumers == []
        assert undetermined == []

    @pytest.mark.parametrize("path,base,head", _APPEND_FIXTURES)
    def test_without_head_text_still_reports_the_last_symbol(self, path, base, head):
        """No head parse: fail toward reporting (today's behaviour)."""
        consumers, _ = symbol_graph_consumers(
            ["ws1"], _FIXTURE_REPO, {path: _blocks_for(path, base, head)},
            reader=_base_graph_reader(path, base))
        assert len({c["changed_symbol_id"] for c in consumers}) == 1

    def test_insertion_inside_last_body_still_flags_it(self):
        head = _GO_BASE.replace("\treturn a * b\n", "\tlog(a)\n\treturn a * b\n")
        consumers, _ = symbol_graph_consumers(
            ["ws1"], _FIXTURE_REPO, {_GO_PATH: _blocks_for(_GO_PATH, _GO_BASE, head)},
            reader=_base_graph_reader(_GO_PATH, _GO_BASE),
            head_texts={_GO_PATH: head})
        assert [c["changed_symbol_id"] for c in consumers] == ["go:mathx::Multiply"]

    def test_statement_before_new_definition_still_flags_enclosing(self):
        """A run that extends the previous body and then starts a new function
        may change the previous symbol: keep reporting it."""
        base = "def multiply(a, b):\n    return a * b\n"
        head = ("def multiply(a, b):\n    return a * b\n    audit(a)\n"
                "\ndef divide(a, b):\n    return a / b\n")
        consumers, _ = symbol_graph_consumers(
            ["ws1"], _FIXTURE_REPO, {_PY_PATH: _blocks_for(_PY_PATH, base, head)},
            reader=_base_graph_reader(_PY_PATH, base), head_texts={_PY_PATH: head})
        assert [c["changed_symbol_id"] for c in consumers] == [
            "python:lambda.shared.mathx::multiply"]

    def test_same_symbol_overload_is_still_a_change(self):
        """A new definition with the enclosing symbol's own id (overload) is
        not a new sibling: report it so the signature compare decides."""
        head = _JAVA_HEAD.replace("public int divide(", "public int multiply(")
        consumers, _ = symbol_graph_consumers(
            ["ws1"], _FIXTURE_REPO,
            {_JAVA_PATH: _blocks_for(_JAVA_PATH, _JAVA_BASE, head)},
            reader=_base_graph_reader(_JAVA_PATH, _JAVA_BASE),
            head_texts={_JAVA_PATH: head})
        assert [c["changed_symbol_id"] for c in consumers] == [
            "java:com.acme::MathUtils::multiply"]

    def test_head_parse_failure_still_flags(self):
        import extractor
        with patch.object(extractor, "extract_facts_from_bytes",
                          side_effect=RuntimeError("boom")):
            consumers, _ = symbol_graph_consumers(
                ["ws1"], _FIXTURE_REPO,
                {_GO_PATH: [_blk(after=9, head=10)]},
                reader=TestSymbolGraphConsumers._FakeSGR(
                    by_line={9: "go:mathx::Multiply", 10: "go:mathx::Multiply"},
                    callers_result=SimpleNamespace(sites=[SimpleNamespace(
                        repo="other", file_path="a.go", line=1,
                        source_symbol_id="x")], complete=True)),
                head_texts={_GO_PATH: _GO_HEAD})
        assert [c["changed_symbol_id"] for c in consumers] == ["go:mathx::Multiply"]

    def test_head_parsed_once_per_file(self):
        head = _GO_HEAD
        blocks = _blocks_for(_GO_PATH, _GO_BASE, head)
        with patch.object(handler_module, "_head_defines",
                          wraps=handler_module._head_defines) as spy:
            symbol_graph_consumers(
                ["ws1"], _FIXTURE_REPO, {_GO_PATH: blocks + blocks},
                reader=_base_graph_reader(_GO_PATH, _GO_BASE),
                head_texts={_GO_PATH: head})
        assert spy.call_count == 1

    def test_appended_java_method_end_to_end_passes_without_consumer_text(self):
        with patch('shared.pr_check_scope.resolve_pr_check_workspace_scope',
                   return_value=["ws1"]):
            result = check_breaking_changes(
                "BREAKING_CHANGES", 7, f"acme/{_FIXTURE_REPO}", [_JAVA_PATH],
                "query-kb-lambda",
                anchors={_JAVA_PATH: [12]},
                change_blocks={_JAVA_PATH: _blocks_for(_JAVA_PATH, _JAVA_BASE, _JAVA_HEAD)},
                head_texts={_JAVA_PATH: _JAVA_HEAD},
                reader=_base_graph_reader(_JAVA_PATH, _JAVA_BASE),
            )
        assert result["status"] == "PASS"
        assert result["findings"] == []
        assert not any("multiply" in d for d in result["details"])


class TestDefinesNewSiblingRule:
    """Edge cases of the pure new-definition predicate."""

    _defines_new_sibling = staticmethod(handler_module._defines_new_sibling)

    @staticmethod
    def _defs(*pairs):
        return lambda: [SimpleNamespace(line=l, target_symbol_id=s) for l, s in pairs]

    def test_missing_span_is_not_a_sibling(self):
        blk = SimpleNamespace(head_anchor=3)
        assert not self._defines_new_sibling(blk, "a", "x\n", self._defs((3, "b")))

    def test_inverted_span_is_not_a_sibling(self):
        blk = SimpleNamespace(head_anchor=4, head_last_added=3)
        assert not self._defines_new_sibling(blk, "a", "x\n", self._defs((3, "b")))

    def test_no_head_text_is_not_a_sibling(self):
        blk = SimpleNamespace(head_anchor=3, head_last_added=4)
        assert not self._defines_new_sibling(blk, "a", None, self._defs((3, "b")))

    def test_no_head_defines_is_not_a_sibling(self):
        blk = SimpleNamespace(head_anchor=1, head_last_added=2)
        assert not self._defines_new_sibling(blk, "a", "x\ny\n", lambda: None)
        assert not self._defines_new_sibling(blk, "a", "x\ny\n", lambda: [])

    def test_definition_outside_span_is_not_a_sibling(self):
        blk = SimpleNamespace(head_anchor=1, head_last_added=2)
        assert not self._defines_new_sibling(
            blk, "a", "x\ny\nz\n", self._defs((3, "b")))

    def test_lead_in_lines_before_definition(self):
        text = "}\n\n// doc\n[Attr]\n@Override\n# note\n * more\nfn b\n"
        blk = SimpleNamespace(head_anchor=1, head_last_added=8)
        assert self._defines_new_sibling(blk, "a", text, self._defs((8, "b")))


class TestPlane1ConsumerNeverNextToSafeText:
    """Any plane-1 consumer, including a body-only change that stays PASS,
    removes the plane-2 "no consumers / safe to merge" wording (ADR-054)."""

    PATH = "lambda/hello/handler.py"
    SID = "python:lambda.hello.handler::handler"

    def _reader(self):
        return TestSymbolGraphConsumers._FakeSGR(
            at_line=SimpleNamespace(target_symbol_id=self.SID),
            callers_result=SimpleNamespace(sites=[SimpleNamespace(
                repo="consumer", file_path="app/use.py", line=3,
                source_symbol_id="x")], complete=True),
            definitions_result=SimpleNamespace(sites=[SimpleNamespace(
                repo="outcome-ops-ai-assist", file_path=self.PATH, line=1,
                source_symbol_id="m",
                signature={"params": [{"name": "event"}, {"name": "context"}]})],
                complete=True),
        )

    @patch('shared.pr_check_scope.resolve_pr_check_workspace_scope',
           return_value=["ws-eng"])
    def test_body_only_consumer_drops_plane2_pass_lines(self, _mock_scope):
        with patch('breaking_changes_handler.query_vector_search', return_value=[]):
            result = check_breaking_changes(
                "BREAKING_CHANGES", 123, "bcarpio/outcome-ops-ai-assist",
                [self.PATH], "query-kb-lambda",
                anchors={self.PATH: [2]},
                change_blocks={self.PATH: [_blk(removed=(2,), head=2)]},
                head_texts={self.PATH:
                            "def handler(event, context):\n    return 2\n"},
                reader=self._reader(),
            )
        assert result["status"] == "PASS"
        details = result["details"]
        assert any("Behaviour changed (signature unchanged)" in d for d in details)
        for line in (
            "No direct consumers detected in knowledge base.",
            "These may be new handlers, internal-only, or not yet documented.",
            "Changes appear safe to merge.",
        ):
            assert line not in details
        assert not any("safe to merge" in d for d in details)
        assert any(d.startswith("Modified 1 file(s)") for d in details)


class TestGoContractCompare:
    """Go functions compare like every other language once the graph row
    carries the Go signature the extractor now writes."""

    def _run(self, head):
        with patch('shared.pr_check_scope.resolve_pr_check_workspace_scope',
                   return_value=["ws1"]):
            return check_breaking_changes(
                "BREAKING_CHANGES", 9, f"acme/{_FIXTURE_REPO}", [_GO_PATH],
                "query-kb-lambda",
                anchors={_GO_PATH: [3]},
                change_blocks={_GO_PATH: _blocks_for(_GO_PATH, _GO_BASE, head)},
                head_texts={_GO_PATH: head},
                reader=_base_graph_reader(_GO_PATH, _GO_BASE),
            )

    def test_go_head_signatures(self):
        out = _head_signatures(_GO_PATH, _GO_BASE)
        sig = out["go:mathx::Add"]
        assert [(p.name, p.type) for p in sig.params] == [("a", "int"), ("b", "int")]
        assert sig.returns == "int"

    def test_go_parameter_added_is_changed_signature(self):
        head = _GO_BASE.replace("func Add(a, b int) int", "func Add(a, b, factor int) int")
        result = self._run(head)
        assert result["status"] == "WARN"
        assert result["message"] == (
            "Contract change with consumers in other repos (symbol graph)")
        assert any("`go:mathx::Add` changed signature" in d for d in result["details"])
        assert not any("Could not compare" in d for d in result["details"])

    def test_go_result_change_is_changed_signature(self):
        head = _GO_BASE.replace("func Add(a, b int) int", "func Add(a, b int) int64")
        result = self._run(head)
        assert result["status"] == "WARN"
        assert any("`go:mathx::Add` changed signature" in d for d in result["details"])

    def test_go_body_only_change_compares_equal(self):
        head = _GO_BASE.replace("\treturn a * b\n", "\treturn b * a\n")
        result = self._run(head)
        assert result["status"] == "PASS"
        assert any(
            "`go:mathx::Multiply`: Behaviour changed (signature unchanged)" in d
            for d in result["details"])
        assert not any("Could not compare" in d for d in result["details"])

    def test_pre_signature_go_row_still_fails_closed(self):
        """A graph row ingested before Go signatures existed cannot compare."""
        head = _GO_BASE.replace("func Add(a, b int) int", "func Add(a, b, factor int) int")
        with patch('shared.pr_check_scope.resolve_pr_check_workspace_scope',
                   return_value=["ws1"]):
            result = check_breaking_changes(
                "BREAKING_CHANGES", 9, f"acme/{_FIXTURE_REPO}", [_GO_PATH],
                "query-kb-lambda",
                anchors={_GO_PATH: [3]},
                change_blocks={_GO_PATH: _blocks_for(_GO_PATH, _GO_BASE, head)},
                head_texts={_GO_PATH: head},
                reader=_base_graph_reader(_GO_PATH, _GO_BASE, with_signatures=False),
            )
        assert result["status"] == "WARN"
        assert result["message"] == (
            "Could not compare signature for go:mathx::Add - manual review")
