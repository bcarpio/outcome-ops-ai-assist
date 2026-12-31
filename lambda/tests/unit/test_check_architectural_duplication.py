# Copyright 2025-2026 OutcomeOps
# SPDX-License-Identifier: Apache-2.0

# === Legacy dict -> unified Response adapter (ADR-035 fallout) ===
from types import SimpleNamespace
from shared.model_client_types import StopReason
class _LegacyDictResponse:
    def __init__(self, d):
        content = d.get("output", {}).get("message", {}).get("content", [])
        self.text = content[0].get("text", "") if content else ""
        self.content_blocks = [{"text": self.text}] if self.text else []
        usage = d.get("usage", {})
        self.usage = SimpleNamespace(input_tokens=usage.get("inputTokens", 0), output_tokens=usage.get("outputTokens", 0))
        self.stop_reason = StopReason.END_TURN
        self.tool_calls = None
        self.raw = d
"""
Unit tests for architectural_duplication check handler.

Tests cover:
- GitHub token retrieval from SSM
- PR diff fetching from GitHub API
- File diff extraction from full PR diff
- Knowledge base querying via Lambda
- Claude PR summarization
- Claude similarity analysis
- Main handler orchestration
"""

import json
import pytest
import sys
import os
import importlib.util
from unittest.mock import Mock, patch, MagicMock
from moto import mock_aws
import boto3
import requests
from botocore.exceptions import ClientError
from types import ModuleType

# First, load bedrock_utils module (dependency for architectural_duplication)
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

# Load the architectural_duplication handler module as part of check_handlers package
handler_path = os.path.join(
    os.path.dirname(__file__),
    '../../process-pr-check/check_handlers/architectural_duplication.py'
)
spec = importlib.util.spec_from_file_location(
    "check_handlers.architectural_duplication",
    handler_path,
    submodule_search_locations=[os.path.dirname(handler_path)]
)
handler_module = importlib.util.module_from_spec(spec)
handler_module.__package__ = "check_handlers"
sys.modules['check_handlers.architectural_duplication'] = handler_module
sys.modules['architectural_duplication_handler'] = handler_module
spec.loader.exec_module(handler_module)

# Import functions from loaded module
get_github_token = handler_module.get_github_token
fetch_pr_file_diff = handler_module.fetch_pr_file_diff
extract_file_diff_from_full_diff = handler_module.extract_file_diff_from_full_diff
query_knowledge_base = handler_module.query_knowledge_base
summarize_pr_with_claude = handler_module.summarize_pr_with_claude
extract_functional_keywords = handler_module.extract_functional_keywords
analyze_similarity_with_claude = handler_module.analyze_similarity_with_claude
check_architectural_duplication = handler_module.check_architectural_duplication


class TestGetGitHubToken:
    """Test GitHub token retrieval from SSM"""

    @mock_aws()
    @patch('architectural_duplication_handler.ssm_client')
    def test_get_github_token_success(self, mock_ssm):
        """Test: Successfully retrieve GitHub token from SSM"""
        # Arrange
        mock_ssm.get_parameter.return_value = {
            "Parameter": {"Value": "ghp_test_token_12345"}
        }

        # Act
        token = get_github_token("/dev/app/github/token")

        # Assert
        assert token == "ghp_test_token_12345"
        mock_ssm.get_parameter.assert_called_once_with(
            Name="/dev/app/github/token",
            WithDecryption=True
        )

    @mock_aws()
    @patch('architectural_duplication_handler.ssm_client')
    def test_get_github_token_not_found(self, mock_ssm):
        """Test: SSM parameter not found"""
        # Arrange
        mock_ssm.get_parameter.side_effect = ClientError(
            {"Error": {"Code": "ParameterNotFound"}}, "get_parameter"
        )

        # Act & Assert
        with pytest.raises(ClientError):
            get_github_token("/dev/app/nonexistent")


class TestFetchPrFileDiff:
    """Test GitHub PR diff fetching"""

    @patch('architectural_duplication_handler.requests.get')
    def test_fetch_pr_file_diff_success(self, mock_get):
        """Test: Successfully fetch file diff from GitHub"""
        # Arrange
        mock_response = Mock()
        mock_response.text = """diff --git a/lambda/test/handler.py b/lambda/test/handler.py
index abc123..def456 100644
--- a/lambda/test/handler.py
+++ b/lambda/test/handler.py
@@ -1,3 +1,5 @@
+def new_function():
+    pass
 def old_function():
     pass"""
        mock_response.raise_for_status = Mock()
        mock_get.return_value = mock_response

        # Act
        diff = fetch_pr_file_diff("owner/repo", 123, "lambda/test/handler.py", "token")

        # Assert
        assert "new_function" in diff
        assert "lambda/test/handler.py" in diff


class TestExtractFileDiff:
    """Test extracting specific file diff from full PR diff"""

    def test_extract_file_diff_single_file(self):
        """Test: Extract diff for a single file"""
        # Arrange
        full_diff = """diff --git a/file1.py b/file1.py
+line1 in file1
diff --git a/file2.py b/file2.py
+line2 in file2"""

        # Act
        result = extract_file_diff_from_full_diff(full_diff, "file1.py")

        # Assert
        assert "file1.py" in result
        assert "line1 in file1" in result
        assert "line2 in file2" not in result


class TestQueryKnowledgeBase:
    """Test knowledge base querying via Lambda"""

    @mock_aws()
    @patch('architectural_duplication_handler.lambda_client')
    def test_query_knowledge_base_success(self, mock_lambda):
        """Test: Successfully query knowledge base (raw mode)"""
        # Arrange - raw mode returns results array, not answer
        mock_response = {
            "Payload": Mock(read=Mock(return_value=json.dumps({
                "statusCode": 200,
                "body": json.dumps({
                    "results": [
                        {
                            "source": "repo/handler.py",
                            "text": "Related functionality found in repo/handler",
                            "score": 0.95
                        }
                    ]
                })
            }).encode()))
        }
        mock_lambda.invoke.return_value = mock_response

        # Act
        result = query_knowledge_base("query-kb", "search for similar handlers", 20)

        # Assert - answer is now formatted from raw results
        assert "Related functionality" in result["answer"]
        assert "repo/handler.py" in result["sources"]
        mock_lambda.invoke.assert_called_once()


class TestSummarizePrWithClaude:
    """Test Claude PR summarization"""

    @patch.object(bedrock_module, 'invoke_model')
    def test_summarize_pr_with_claude_success(self, mock_invoke):
        """Test: Claude successfully summarizes PR"""
        # Arrange
        mock_invoke.return_value = _LegacyDictResponse({
            "output": {
                "message": {
                    "content": [{
                        "text": "This PR adds a Lambda handler that processes GitHub webhook events."
                    }]
                }
            },
            "usage": {"inputTokens": 100, "outputTokens": 50}
        })

        file_diffs = {
            "lambda/hello/handler.py": "+def handler(event, context): pass"
        }
        usage_tracker = bedrock_module.UsageTracker()

        # Act
        result = summarize_pr_with_claude(
            "owner/repo",
            ["lambda/hello/handler.py"],
            file_diffs,
            usage_tracker
        )

        # Assert
        assert "Lambda handler" in result
        assert "GitHub webhook" in result
        assert usage_tracker.total_tokens > 0

    @patch.object(bedrock_module, 'invoke_model')
    def test_summarize_pr_with_claude_bedrock_error(self, mock_invoke):
        """Test: Bedrock API error"""
        # Arrange
        mock_invoke.side_effect = ClientError(
            {"Error": {"Code": "ThrottlingException", "Message": "Rate exceeded"}},
            "converse"
        )
        usage_tracker = bedrock_module.UsageTracker()

        # Act & Assert
        with pytest.raises(Exception):
            summarize_pr_with_claude("owner/repo", ["lambda/hello/handler.py"], {}, usage_tracker)


class TestExtractFunctionalKeywords:
    """Test functional keyword extraction for multi-query KB search"""

    @patch.object(bedrock_module, 'invoke_model')
    def test_extract_functional_keywords_success(self, mock_invoke):
        """Test: Claude successfully extracts search queries"""
        # Arrange
        mock_invoke.return_value = _LegacyDictResponse({
            "output": {
                "message": {
                    "content": [{
                        "text": '["list documents handler", "document listing service", "retrieve recent docs"]'
                    }]
                }
            },
            "usage": {"inputTokens": 100, "outputTokens": 50}
        })

        file_diffs = {
            "lambda/list-docs/handler.py": "+def handler(event, context): pass"
        }
        usage_tracker = bedrock_module.UsageTracker()

        # Act
        result = extract_functional_keywords(
            "Lists recently ingested documents",
            file_diffs,
            usage_tracker
        )

        # Assert
        assert isinstance(result, list)
        assert len(result) == 3
        assert "list documents handler" in result
        assert usage_tracker.total_tokens > 0

    @patch.object(bedrock_module, 'invoke_model')
    def test_extract_functional_keywords_invalid_json_fallback(self, mock_invoke):
        """Test: Falls back to summary when JSON parsing fails"""
        # Arrange
        mock_invoke.return_value = _LegacyDictResponse({
            "output": {
                "message": {
                    "content": [{
                        "text": "not valid json"
                    }]
                }
            },
            "usage": {"inputTokens": 100, "outputTokens": 50}
        })
        usage_tracker = bedrock_module.UsageTracker()

        # Act
        result = extract_functional_keywords(
            "Lists recently ingested documents",
            {},
            usage_tracker
        )

        # Assert
        assert result == ["Lists recently ingested documents"]

    @patch.object(bedrock_module, 'invoke_model')
    def test_extract_functional_keywords_limits_to_five(self, mock_invoke):
        """Test: Limits results to 5 queries max"""
        # Arrange
        mock_invoke.return_value = _LegacyDictResponse({
            "output": {
                "message": {
                    "content": [{
                        "text": '["q1", "q2", "q3", "q4", "q5", "q6", "q7"]'
                    }]
                }
            },
            "usage": {"inputTokens": 100, "outputTokens": 50}
        })
        usage_tracker = bedrock_module.UsageTracker()

        # Act
        result = extract_functional_keywords("Summary", {}, usage_tracker)

        # Assert
        assert len(result) == 5


class TestAnalyzeSimilarityWithClaude:
    """Test Claude similarity analysis"""

    @patch.object(bedrock_module, 'invoke_model')
    def test_analyze_similarity_has_similar(self, mock_invoke):
        """Test: Claude finds similar functionality"""
        # Arrange
        mock_invoke.return_value = _LegacyDictResponse({
            "output": {
                "message": {
                    "content": [{
                        "text": ('{"hasSimilar": true, "findings": [{'
                                 '"changed_file": "lambda/hello/handler.py", '
                                 '"existing_ref": "repo/handler.py", '
                                 '"message": "same webhook processing - candidate for shared library"}]}')
                    }]
                }
            },
            "usage": {"inputTokens": 100, "outputTokens": 50}
        })
        usage_tracker = bedrock_module.UsageTracker()

        # Act
        result = analyze_similarity_with_claude(
            "PR adds webhook handler",
            "KB contains: repo/handler.py handles webhooks",
            ["lambda/hello/handler.py"],
            usage_tracker
        )

        # Assert -- structured findings carry changed_file for anchoring.
        assert result["hasSimilar"] is True
        assert result["parse_failed"] is False
        assert len(result["findings"]) == 1
        assert result["findings"][0]["changed_file"] == "lambda/hello/handler.py"
        assert "webhook" in result["findings"][0]["message"]
        assert usage_tracker.total_tokens > 0

    @patch.object(bedrock_module, 'invoke_model')
    def test_analyze_similarity_drops_unstructured_findings(self, mock_invoke):
        """A finding missing changed_file (or not a dict) is dropped."""
        mock_invoke.return_value = _LegacyDictResponse({
            "output": {
                "message": {
                    "content": [{
                        "text": ('{"hasSimilar": true, "findings": ['
                                 '"a bare string", '
                                 '{"existing_ref": "repo/x.py", "message": "no changed_file"}]}')
                    }]
                }
            },
            "usage": {"inputTokens": 10, "outputTokens": 5}
        })
        usage_tracker = bedrock_module.UsageTracker()
        result = analyze_similarity_with_claude(
            "PR", "KB", ["lambda/hello/handler.py"], usage_tracker)
        assert result["parse_failed"] is False
        assert result["findings"] == []  # both dropped

    @patch.object(bedrock_module, 'invoke_model')
    def test_analyze_similarity_no_similar(self, mock_invoke):
        """Test: Claude finds no similar functionality"""
        # Arrange
        mock_invoke.return_value = _LegacyDictResponse({
            "output": {
                "message": {
                    "content": [{
                        "text": '{"hasSimilar": false, "findings": []}'
                    }]
                }
            },
            "usage": {"inputTokens": 100, "outputTokens": 50}
        })
        usage_tracker = bedrock_module.UsageTracker()

        # Act
        result = analyze_similarity_with_claude(
            "PR adds unique functionality",
            "KB contains unrelated code",
            ["lambda/hello/handler.py"],
            usage_tracker
        )

        # Assert
        assert result["hasSimilar"] is False
        assert result["findings"] == []

    @patch.object(bedrock_module, 'invoke_model')
    def test_analyze_similarity_invalid_json(self, mock_invoke):
        """Test: Handle invalid JSON response (fallback parsing)"""
        # Arrange
        mock_invoke.return_value = _LegacyDictResponse({
            "output": {
                "message": {
                    "content": [{
                        "text": "not valid json at all"
                    }]
                }
            },
            "usage": {"inputTokens": 100, "outputTokens": 50}
        })
        usage_tracker = bedrock_module.UsageTracker()

        # Act
        result = analyze_similarity_with_claude("PR summary", "KB context", ["lambda/hello/handler.py"], usage_tracker)

        # Assert -- fail CLOSED: no findings, parse_failed flagged (never a
        # silent "unique"). The caller turns parse_failed into a WARN.
        assert "hasSimilar" in result
        assert result["hasSimilar"] is False
        assert result["findings"] == []
        assert result["parse_failed"] is True


class TestCheckArchitecturalDuplication:
    """Test main check_architectural_duplication handler"""

    def test_check_architectural_duplication_no_handlers(self):
        """Test: No handler files changed"""
        # Arrange
        changed_files = ["README.md", "terraform/main.tf"]

        # Act
        result = check_architectural_duplication(
            "ARCHITECTURAL_DUPLICATION",
            123,
            "owner/repo",
            changed_files,
            "query-kb-lambda",
            "/dev/github/token"
        )

        # Assert: triggered but nothing to read is NOT_EVALUATED, never PASS
        assert result["checkType"] == "ARCHITECTURAL_DUPLICATION"
        assert result["status"] == "NOT_EVALUATED"
        assert result["message"] == "Not evaluated: no entry points changed"
        assert result["details"] == []

    @patch('architectural_duplication_handler.get_github_token')
    @patch('architectural_duplication_handler.fetch_pr_file_diff')
    @patch('architectural_duplication_handler.summarize_pr_with_claude')
    @patch('architectural_duplication_handler.query_knowledge_base')
    @patch('architectural_duplication_handler.analyze_similarity_with_claude')
    def test_check_architectural_duplication_similar_found(
        self, mock_analyze, mock_query_kb, mock_summarize, mock_fetch, mock_token
    ):
        """Test: Similar functionality identified"""
        # Arrange
        mock_token.return_value = "token"
        mock_fetch.return_value = "+new code"
        mock_summarize.return_value = "This PR adds webhook processing"
        mock_query_kb.return_value = {
            "answer": "Found similar handlers",
            "sources": ["repo/handler.py"]
        }
        mock_analyze.return_value = {
            "hasSimilar": True,
            "findings": [{
                "changed_file": "lambda/hello/handler.py",
                "existing_ref": "repo/handler.py",
                "message": "similar webhook processing - candidate for shared library",
            }],
            "parse_failed": False,
        }

        # Act -- anchors supplied so the finding posts inline too.
        result = check_architectural_duplication(
            "ARCHITECTURAL_DUPLICATION",
            123,
            "owner/repo",
            ["lambda/hello/handler.py"],
            "query-kb-lambda",
            "/dev/github/token",
            anchors={"lambda/hello/handler.py": [5, 9]},
        )

        # Assert
        assert result["checkType"] == "ARCHITECTURAL_DUPLICATION"
        assert result["status"] == "WARN"
        assert "Similar implementations found" in result["message"]
        assert any("webhook" in str(detail) for detail in result["details"])
        # One inline finding, anchored on the changed file's first added line.
        assert len(result["findings"]) == 1
        f = result["findings"][0]
        assert f["path"] == "lambda/hello/handler.py"
        assert f["line"] == 5
        assert f["severity"] == "info"
        assert "repo/handler.py" in f["message"]

    @patch('architectural_duplication_handler.get_github_token')
    @patch('architectural_duplication_handler.fetch_pr_file_diff')
    @patch('architectural_duplication_handler.summarize_pr_with_claude')
    @patch('architectural_duplication_handler.query_knowledge_base')
    @patch('architectural_duplication_handler.analyze_similarity_with_claude')
    def test_parse_failed_fails_closed_to_warn(
        self, mock_analyze, mock_query_kb, mock_summarize, mock_fetch, mock_token
    ):
        """parse_failed -> WARN manual review, never a silent PASS/unique."""
        mock_token.return_value = "token"
        mock_fetch.return_value = "+new code"
        mock_summarize.return_value = "This PR does something"
        mock_query_kb.return_value = {"answer": "x", "sources": ["repo/h.py"]}
        mock_analyze.return_value = {
            "hasSimilar": False, "findings": [], "parse_failed": True}

        result = check_architectural_duplication(
            "ARCHITECTURAL_DUPLICATION", 123, "owner/repo",
            ["lambda/hello/handler.py"], "query-kb-lambda", "/dev/github/token")

        assert result["status"] == "WARN"
        assert "manual review" in result["message"].lower()
        assert not result.get("findings")  # no inline findings on a parse failure

    @patch('architectural_duplication_handler.get_github_token')
    @patch('architectural_duplication_handler.fetch_pr_file_diff')
    @patch('architectural_duplication_handler.summarize_pr_with_claude')
    @patch('architectural_duplication_handler.query_knowledge_base')
    @patch('architectural_duplication_handler.analyze_similarity_with_claude')
    def test_finding_without_anchor_stays_summary_only(
        self, mock_analyze, mock_query_kb, mock_summarize, mock_fetch, mock_token
    ):
        """A changed_file absent from anchors gets no inline Finding (ADR-031:
        never fabricate a line) but still appears in the summary details."""
        mock_token.return_value = "token"
        mock_fetch.return_value = "+new code"
        mock_summarize.return_value = "This PR adds webhook processing"
        mock_query_kb.return_value = {"answer": "x", "sources": ["repo/h.py"]}
        mock_analyze.return_value = {
            "hasSimilar": True,
            "findings": [{
                "changed_file": "lambda/hello/handler.py",
                "existing_ref": "repo/h.py",
                "message": "same webhook processing",
            }],
            "parse_failed": False,
        }

        # No anchors -> no safe line -> summary only.
        result = check_architectural_duplication(
            "ARCHITECTURAL_DUPLICATION", 123, "owner/repo",
            ["lambda/hello/handler.py"], "query-kb-lambda", "/dev/github/token",
            anchors={})

        assert result["status"] == "WARN"
        assert result.get("findings") == []  # nothing anchored
        assert any("webhook" in str(d) for d in result["details"])  # still in summary

    @patch('architectural_duplication_handler.get_github_token')
    @patch('architectural_duplication_handler.fetch_pr_file_diff')
    @patch('architectural_duplication_handler.summarize_pr_with_claude')
    @patch('architectural_duplication_handler.query_knowledge_base')
    @patch('architectural_duplication_handler.analyze_similarity_with_claude')
    def test_check_architectural_duplication_no_similar(
        self, mock_analyze, mock_query_kb, mock_summarize, mock_fetch, mock_token
    ):
        """Test: No similar functionality identified"""
        # Arrange
        mock_token.return_value = "token"
        mock_fetch.return_value = "+new code"
        mock_summarize.return_value = "This PR adds unique functionality"
        mock_query_kb.return_value = {
            "answer": "No related code found",
            "sources": []
        }
        mock_analyze.return_value = {
            "hasSimilar": False,
            "findings": []
        }

        # Act
        result = check_architectural_duplication(
            "ARCHITECTURAL_DUPLICATION",
            123,
            "owner/repo",
            ["lambda/hello/handler.py"],
            "query-kb-lambda",
            "/dev/github/token"
        )

        # Assert
        assert result["checkType"] == "ARCHITECTURAL_DUPLICATION"
        assert result["status"] == "PASS"
        assert "No related functionality" in result["message"]

    @patch('architectural_duplication_handler.get_github_token')
    def test_check_architectural_duplication_error(self, mock_token):
        """Test: Error during analysis (fallback to WARN)"""
        # Arrange
        mock_token.side_effect = Exception("API error")

        # Act
        result = check_architectural_duplication(
            "ARCHITECTURAL_DUPLICATION",
            123,
            "owner/repo",
            ["lambda/hello/handler.py"],
            "query-kb-lambda",
            "/dev/github/token"
        )

        # Assert
        assert result["checkType"] == "ARCHITECTURAL_DUPLICATION"
        assert result["status"] == "WARN"
        assert "check failed" in result["message"]
        assert any("Error:" in detail for detail in result["details"])


class TestSelfReferenceFilter:
    """A PR's own changed file is not a duplicate of itself."""

    @pytest.mark.parametrize("ref,expected", [
        ("bcarpio/outcome-ops-ai-assist/lambda/process-pr-check/handler.py", True),
        ("outcome-ops-ai-assist/lambda/process-pr-check/handler.py", True),
        ("other-owner/outcome-ops-ai-assist/lambda/process-pr-check/handler.py", True),
        ("lambda/process-pr-check/handler.py", True),
        ("`bcarpio/outcome-ops-ai-assist/lambda/process-pr-check/handler.py`", True),
        # A differently named repo (even a renamed copy) is a real match.
        ("bcarpio/outcome-ops-ai-assist-private/lambda/process-pr-check/handler.py", False),
        # Same repo, a file this PR does not change: a real in-repo duplicate.
        ("bcarpio/outcome-ops-ai-assist/lambda/analyze-pr/handler.py", False),
        ("", False),
    ])
    def test_is_self_reference(self, ref, expected):
        assert handler_module._is_self_reference(
            ref, "bcarpio/outcome-ops-ai-assist",
            ["lambda/process-pr-check/handler.py"],
        ) is expected

    def test_deep_slug_repository(self):
        assert handler_module._is_self_reference(
            "org/project/repo/src/app.py", "org/project/repo", ["src/app.py"])

    @patch('architectural_duplication_handler.get_github_token')
    @patch('architectural_duplication_handler.fetch_pr_file_diff')
    @patch('architectural_duplication_handler.summarize_pr_with_claude')
    @patch('architectural_duplication_handler.query_knowledge_base')
    @patch('architectural_duplication_handler.analyze_similarity_with_claude')
    def test_self_matches_dropped_others_kept(
        self, mock_analyze, mock_query_kb, mock_summarize, mock_fetch, mock_token
    ):
        mock_token.return_value = "token"
        mock_fetch.return_value = "+new code"
        mock_summarize.return_value = "PR-check worker"
        mock_query_kb.return_value = {"answer": "ctx", "sources": ["x"]}
        mock_analyze.return_value = {
            "hasSimilar": True,
            "findings": [
                {"changed_file": "lambda/process-pr-check/handler.py",
                 "existing_ref": "bcarpio/outcome-ops-ai-assist/lambda/process-pr-check/handler.py",
                 "message": "itself"},
                {"changed_file": "lambda/process-pr-check/handler.py",
                 "existing_ref": "bcarpio/other-repo/worker.py",
                 "message": "real duplicate"},
            ],
            "parse_failed": False,
        }

        result = check_architectural_duplication(
            "ARCHITECTURAL_DUPLICATION", 1, "bcarpio/outcome-ops-ai-assist",
            ["lambda/process-pr-check/handler.py"], "qkb", "/dev/github/token",
            anchors={"lambda/process-pr-check/handler.py": [3]},
        )

        assert result["status"] == "WARN"
        text = "\n".join(result["details"])
        assert "other-repo" in text and "itself" not in text
        assert len(result["findings"]) == 1

    @patch('architectural_duplication_handler.get_github_token')
    @patch('architectural_duplication_handler.fetch_pr_file_diff')
    @patch('architectural_duplication_handler.summarize_pr_with_claude')
    @patch('architectural_duplication_handler.query_knowledge_base')
    @patch('architectural_duplication_handler.analyze_similarity_with_claude')
    def test_only_self_matches_passes(
        self, mock_analyze, mock_query_kb, mock_summarize, mock_fetch, mock_token
    ):
        mock_token.return_value = "token"
        mock_fetch.return_value = "+new code"
        mock_summarize.return_value = "PR-check worker"
        mock_query_kb.return_value = {"answer": "ctx", "sources": ["x"]}
        mock_analyze.return_value = {
            "hasSimilar": True,
            "findings": [
                {"changed_file": "lambda/process-pr-check/handler.py",
                 "existing_ref": "bcarpio/outcome-ops-ai-assist/lambda/process-pr-check/handler.py",
                 "message": "itself"},
            ],
            "parse_failed": False,
        }

        result = check_architectural_duplication(
            "ARCHITECTURAL_DUPLICATION", 1, "bcarpio/outcome-ops-ai-assist",
            ["lambda/process-pr-check/handler.py"], "qkb", "/dev/github/token",
        )

        assert result["status"] == "PASS"


# --- Provider passthrough to the scope resolver (ADR-052 provider parity) ---

from contextlib import ExitStack  # noqa: E402


@pytest.mark.parametrize("provider,repository,ado_kwargs", [
    ("gitlab", "group/sub/project", {}),
    ("azure_devops", "org/project/repo",
     {"ado_org": "org", "ado_project": "project", "ado_repo": "repo"}),
])
def test_arch_dup_passes_provider_to_scope_resolvers(provider, repository, ado_kwargs):
    with ExitStack() as stack:
        stack.enter_context(patch(
            'shared.pr_metadata.fetch_pr_metadata',
            return_value=MagicMock(base_sha="b", head_sha="h"),
        ))
        if provider == "gitlab":
            stack.enter_context(patch('check_handlers.gitlab_context.get_gitlab_token', return_value="gl"))
            stack.enter_context(patch('check_handlers.gitlab_context.get_gitlab_base_url', return_value="https://gl"))
        else:
            stack.enter_context(patch('check_handlers.ado_context.refresh_ado_token', return_value="ado"))
        scope = stack.enter_context(patch(
            'shared.pr_check_scope.resolve_pr_check_workspace_scope', return_value=["ws-a", "ws-b"],
        ))
        owners = stack.enter_context(patch(
            'shared.pr_check_scope.find_workspaces_for_repo', return_value=["ws-a"],
        ))
        stack.enter_context(patch.object(handler_module, '_fetch_arch_dup_file_diff', return_value="+x"))
        summarize = stack.enter_context(patch.object(handler_module, 'summarize_pr_with_claude', return_value="does x"))
        stack.enter_context(patch.object(handler_module, 'extract_functional_keywords', return_value=["x"]))
        kb = stack.enter_context(patch.object(
            handler_module, 'query_knowledge_base', return_value={"answer": "", "sources": []},
        ))
        stack.enter_context(patch.object(
            handler_module, 'analyze_similarity_with_claude',
            return_value={"hasSimilar": False, "findings": []},
        ))
        result = check_architectural_duplication(
            "ARCHITECTURAL_DUPLICATION", 1, repository, ["lambda/x/handler.py"], "qkb", "/p",
            provider=provider, connection_id="c", **ado_kwargs,
        )

    assert result["status"] == "PASS"
    scope.assert_called_once_with(
        check_type="ARCHITECTURAL_DUPLICATION", repo_name=repository, provider=provider,
    )
    owners.assert_called_once_with(repository, provider=provider)
    assert kb.call_args.kwargs["workspace_ids"] == ["ws-a", "ws-b"]
    assert summarize.call_args.kwargs["workspace_id"] == "ws-a"


class TestPolyglotEntryPoints:
    """Entry points in every language are evaluated and every code-map doc
    type is searched (ADR-064)."""

    def _run(self, changed_files, fetch=None, **kwargs):
        with ExitStack() as stack:
            stack.enter_context(patch.object(handler_module, 'get_github_token', return_value="tok"))
            fetch_mock = stack.enter_context(patch.object(
                handler_module, 'fetch_pr_file_diff',
                side_effect=fetch or (lambda repo, pr, path, tok: f"diff --git a/{path} b/{path}\n+x"),
            ))
            stack.enter_context(patch(
                'shared.pr_check_scope.resolve_pr_check_workspace_scope', return_value=None,
            ))
            stack.enter_context(patch(
                'shared.pr_check_scope.find_workspaces_for_repo', return_value=[],
            ))
            summarize = stack.enter_context(patch.object(
                handler_module, 'summarize_pr_with_claude', return_value="manages orders",
            ))
            stack.enter_context(patch.object(
                handler_module, 'extract_functional_keywords', return_value=["order management"],
            ))
            kb = stack.enter_context(patch.object(
                handler_module, 'query_knowledge_base', return_value={"answer": "", "sources": []},
            ))
            analyze = stack.enter_context(patch.object(
                handler_module, 'analyze_similarity_with_claude',
                return_value={"hasSimilar": False, "findings": []},
            ))
            result = check_architectural_duplication(
                "ARCHITECTURAL_DUPLICATION", 7, "owner/repo", changed_files,
                "qkb", "/p", **kwargs,
            )
        return result, {"summarize": summarize, "kb": kb, "analyze": analyze, "fetch": fetch_mock}

    def test_java_controller_searches_every_code_map_type(self):
        path = "src/main/java/com/acme/orders/OrderController.java"
        result, m = self._run([path, "README.md"])

        assert result["status"] == "PASS"
        assert result["message"] == "No related functionality identified"
        assert m["summarize"].call_args.args[1] == [path]
        doc_types = m["kb"].call_args.kwargs["doc_types"]
        assert "source-module-summary" in doc_types
        assert "csharp-project-summary" in doc_types
        assert "handler-group-summary" in doc_types
        assert "code-map" in doc_types
        assert m["analyze"].call_args.args[2] == [path]

    @pytest.mark.parametrize("path", [
        "cmd/api/main.go",
        "src/Orders.Api/Controllers/OrdersController.cs",
        "src/routes/orders.ts",
        "lambda/hello/handler.py",
    ])
    def test_entry_point_in_each_language_is_evaluated(self, path):
        result, m = self._run([path])

        assert result["status"] == "PASS"
        assert "changed files evaluated" not in result["message"]
        m["summarize"].assert_called_once()
        assert m["summarize"].call_args.args[1] == [path]
        m["kb"].assert_called_once()

    def test_service_module_only_is_not_evaluated(self):
        result, m = self._run(["src/main/java/com/acme/orders/OrderService.java"])

        assert result["status"] == "NOT_EVALUATED"
        assert result["message"] == "Not evaluated: no entry points changed"
        m["summarize"].assert_not_called()
        m["kb"].assert_not_called()

    def test_test_files_are_not_entry_points(self):
        result, m = self._run([
            "lambda/tests/unit/test_handler.py",
            "src/test/java/com/acme/OrderControllerTest.java",
        ])

        assert result["status"] == "NOT_EVALUATED"
        m["summarize"].assert_not_called()

    def test_cap_marks_extra_entry_points_unread(self, monkeypatch):
        monkeypatch.setenv("PR_CHECK_MAX_FILES_PER_CHECK", "1")
        first, second = "cmd/api/main.go", "src/routes/orders.ts"
        result, m = self._run([first, second])

        assert result["status"] == "PASS"
        assert result["message"] == (
            "No related functionality identified (1 of 2 changed files evaluated)"
        )
        assert f"- `{second}`: not evaluated (over the per-check file limit of 1)" in result["details"]
        assert m["summarize"].call_args.args[1] == [first]
        assert m["fetch"].call_count == 1

    def test_all_diffs_unavailable_is_not_evaluated(self):
        def boom(repo, pr, path, tok):
            raise Exception("GitHub API error: 502")

        paths = ["cmd/api/main.go", "src/routes/orders.ts"]
        result, m = self._run(paths, fetch=boom)

        assert result["status"] == "NOT_EVALUATED"
        assert result["message"] == "Not evaluated: diff unavailable"
        assert result["details"] == [
            f"- `{p}`: not evaluated (diff unavailable)" for p in paths
        ]
        m["summarize"].assert_not_called()
        m["kb"].assert_not_called()

    def test_all_unread_mixed_reasons_summarised(self, monkeypatch):
        monkeypatch.setenv("PR_CHECK_MAX_FILES_PER_CHECK", "1")

        def boom(repo, pr, path, tok):
            raise Exception("GitHub API error: 502")

        result, _ = self._run(["cmd/api/main.go", "src/routes/orders.ts"], fetch=boom)

        assert result["status"] == "NOT_EVALUATED"
        assert result["message"] == (
            "Not evaluated: diff unavailable; over the per-check file limit of 1"
        )
        assert len(result["details"]) == 2

    def test_partial_diff_unavailable_counts_unread(self):
        good, bad = "cmd/api/main.go", "src/routes/orders.ts"

        def fetch(repo, pr, path, tok):
            if path == bad:
                raise Exception("GitHub API error: 404")
            return f"diff --git a/{path} b/{path}\n+x"

        result, m = self._run([good, bad], fetch=fetch)

        assert result["status"] == "PASS"
        assert result["message"].endswith("(1 of 2 changed files evaluated)")
        assert f"- `{bad}`: not evaluated (diff unavailable)" in result["details"]
        assert m["summarize"].call_args.args[1] == [good]
        assert bad not in m["summarize"].call_args.args[2]

    def test_unread_clause_on_warn_and_parse_failed(self, monkeypatch):
        monkeypatch.setenv("PR_CHECK_MAX_FILES_PER_CHECK", "1")
        paths = ["cmd/api/main.go", "src/routes/orders.ts"]
        for analysis, expected in [
            ({"hasSimilar": True, "findings": [{
                "changed_file": paths[0], "existing_ref": "other-team/billing/cmd/api/main.go",
                "message": "same order management"}]},
             "Similar implementations found across repos (1 of 2 changed files evaluated)"),
            ({"hasSimilar": False, "findings": [], "parse_failed": True},
             "Similarity analysis incomplete - manual review required (1 of 2 changed files evaluated)"),
        ]:
            with patch.object(handler_module, 'analyze_similarity_with_claude', return_value=analysis):
                with ExitStack() as stack:
                    stack.enter_context(patch.object(handler_module, 'get_github_token', return_value="t"))
                    stack.enter_context(patch.object(handler_module, 'fetch_pr_file_diff', return_value="+x"))
                    stack.enter_context(patch('shared.pr_check_scope.resolve_pr_check_workspace_scope', return_value=None))
                    stack.enter_context(patch('shared.pr_check_scope.find_workspaces_for_repo', return_value=[]))
                    stack.enter_context(patch.object(handler_module, 'summarize_pr_with_claude', return_value="s"))
                    stack.enter_context(patch.object(handler_module, 'extract_functional_keywords', return_value=["q"]))
                    stack.enter_context(patch.object(handler_module, 'query_knowledge_base', return_value={"answer": "", "sources": []}))
                    result = check_architectural_duplication(
                        "ARCHITECTURAL_DUPLICATION", 7, "owner/repo", paths, "qkb", "/p",
                    )
            assert result["status"] == "WARN"
            assert result["message"] == expected
            assert f"- `{paths[1]}`: not evaluated (over the per-check file limit of 1)" in result["details"]

    def test_classifier_config_exclude_patterns_respected(self):
        result, m = self._run(
            ["generated/cmd/api/main.go"],
            classifier_config={"exclude_patterns": ["generated/*"]},
        )

        assert result["status"] == "NOT_EVALUATED"
        m["summarize"].assert_not_called()


def test_prompts_do_not_assume_lambda():
    usage = handler_module.UsageTracker()
    with patch.object(handler_module, 'call_bedrock', return_value=("summary", {})) as cb:
        summarize_pr_with_claude("owner/repo", ["cmd/api/main.go"], {"cmd/api/main.go": "+x"}, usage)
    prompt = cb.call_args.kwargs["prompt"]
    assert "entry point" in prompt.lower()
    assert "You are analyzing a GitHub pull request" not in prompt
    assert "ENTRY POINTS CHANGED (handler, controller, endpoint): cmd/api/main.go" in prompt
