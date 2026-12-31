# Copyright 2025-2026 OutcomeOps
# SPDX-License-Identifier: Apache-2.0
"""
Unit tests for test_coverage check handler.

Tests cover:
- No configuration found (per-file language defaults; NOT_EVALUATED when no entry point)
- Per-language defaults: C#, polyglot, unknown test convention (ADR-064)
- Python backend defaults
- Java backend defaults
- TypeScript backend defaults
- Explicit .outcomeops.yaml pattern overrides
- Handler with corresponding test file
- Handler missing test file
- Hyphen to underscore normalization
- ADR reference taken only from retrieved testing-ADR sources; "no standards" answers dropped
- New format: require_tests / exclude_from_tests
- Fetching all test files from repository
- Excluding files from test requirements (e.g., Spring Data repositories)
- Usage tracking for KB queries (local/global standards)
"""

import json
import pytest
from unittest.mock import patch, MagicMock
import sys
import os
import importlib.util
from types import ModuleType

# First, load bedrock_utils module (dependency for test_coverage)
bedrock_utils_path = os.path.join(
    os.path.dirname(__file__),
    '../../process-pr-check/check_handlers/bedrock_utils.py'
)
bedrock_spec = importlib.util.spec_from_file_location("bedrock_utils", bedrock_utils_path)
bedrock_module = importlib.util.module_from_spec(bedrock_spec)
bedrock_spec.loader.exec_module(bedrock_module)

# Create a fake check_handlers package that contains bedrock_utils
# This is needed because test_coverage.py uses relative import: from .bedrock_utils import ...
check_handlers_package = ModuleType("check_handlers")
check_handlers_package.__path__ = [os.path.dirname(bedrock_utils_path)]
check_handlers_package.bedrock_utils = bedrock_module
sys.modules['check_handlers'] = check_handlers_package
sys.modules['check_handlers.bedrock_utils'] = bedrock_module

# Load the test_coverage handler module as part of check_handlers package
handler_path = os.path.join(
    os.path.dirname(__file__),
    '../../process-pr-check/check_handlers/test_coverage.py'
)
spec = importlib.util.spec_from_file_location(
    "check_handlers.test_coverage",
    handler_path,
    submodule_search_locations=[os.path.dirname(handler_path)]
)
handler_module = importlib.util.module_from_spec(spec)
handler_module.__package__ = "check_handlers"
sys.modules['check_handlers.test_coverage'] = handler_module
sys.modules['test_coverage_handler'] = handler_module
spec.loader.exec_module(handler_module)

# Import functions from loaded module
check_test_coverage = handler_module.check_test_coverage
matches_pattern = handler_module.matches_pattern
normalize_name = handler_module.normalize_name
find_source_files = handler_module.find_source_files
find_test_files = handler_module.find_test_files
extract_name = handler_module.extract_name
BACKEND_DEFAULTS = handler_module.BACKEND_DEFAULTS
# New imports for enhanced testing config
TestRequirement = handler_module.TestRequirement
TestExclusion = handler_module.TestExclusion
TestingConfig = handler_module.TestingConfig
parse_testing_config = handler_module.parse_testing_config
is_file_excluded = handler_module.is_file_excluded
file_requires_tests = handler_module.file_requires_tests
fetch_repo_test_files = handler_module.fetch_repo_test_files


class TestPatternMatching:
    """Tests for pattern matching utilities"""

    def test_matches_simple_pattern(self):
        """Test simple glob pattern matching"""
        assert matches_pattern("lambda/hello/handler.py", ["lambda/*/handler.py"])
        assert not matches_pattern("src/hello/handler.py", ["lambda/*/handler.py"])

    def test_matches_double_star_pattern(self):
        """Test ** glob pattern matching"""
        assert matches_pattern("src/main/java/com/example/Service.java", ["src/main/java/**/*.java"])
        assert matches_pattern("src/components/Button.tsx", ["src/**/*.tsx"])

    def test_matches_test_patterns(self):
        """Test test file pattern matching"""
        assert matches_pattern("test_hello.py", ["**/test_*.py"])
        assert matches_pattern("lambda/tests/unit/test_hello.py", ["**/test_*.py"])
        assert matches_pattern("ServiceTest.java", ["**/*Test.java"])


class TestNormalization:
    """Tests for name normalization"""

    def test_normalize_hyphens_to_underscores(self):
        """Test hyphen to underscore conversion"""
        assert normalize_name("list-recent-docs") == "list_recent_docs"

    def test_normalize_lowercase(self):
        """Test lowercase conversion"""
        assert normalize_name("MyHandler") == "myhandler"

    def test_normalize_combined(self):
        """Test combined normalization"""
        assert normalize_name("My-Handler-Name") == "my_handler_name"


class TestNameExtraction:
    """Tests for source file name extraction"""

    def test_extract_python_lambda_handler_name(self):
        """Test extracting name from Python Lambda handler path"""
        name = extract_name("lambda/hello/handler.py", "python")
        assert name == "hello"

    def test_extract_python_hyphenated_handler_name(self):
        """Test extracting hyphenated name from Python Lambda handler"""
        name = extract_name("lambda/list-recent-docs/handler.py", "python")
        assert name == "list-recent-docs"

    def test_extract_java_class_name(self):
        """Test extracting name from Java class path"""
        name = extract_name("src/main/java/com/example/UserService.java", "java")
        assert name == "UserService"

    def test_extract_typescript_component_name(self):
        """Test extracting name from TypeScript component path"""
        name = extract_name("src/components/Button.tsx", "typescript")
        assert name == "Button"

    def test_extract_unknown_backend_fallback(self):
        """Test fallback for unknown backend"""
        name = extract_name("src/something/file.xyz", "unknown")
        assert name == "file"


class TestFindFiles:
    """Tests for finding source and test files"""

    def test_find_python_source_files(self):
        """Test finding Python Lambda handlers"""
        changed_files = [
            "lambda/hello/handler.py",
            "lambda/tests/unit/test_hello.py",
            "README.md"
        ]
        sources = find_source_files(
            changed_files,
            BACKEND_DEFAULTS["python"]["source_patterns"],
            BACKEND_DEFAULTS["python"]["exclude_patterns"]
        )
        assert sources == ["lambda/hello/handler.py"]

    def test_find_python_test_files(self):
        """Test finding Python test files"""
        changed_files = [
            "lambda/hello/handler.py",
            "lambda/tests/unit/test_hello.py",
            "tests/test_integration.py"
        ]
        tests = find_test_files(
            changed_files,
            BACKEND_DEFAULTS["python"]["test_patterns"]
        )
        assert "lambda/tests/unit/test_hello.py" in tests


class TestCheckTestCoverage:
    """Tests for the main check_test_coverage function"""

    @patch('test_coverage_handler.get_github_token')
    @patch('test_coverage_handler.fetch_outcomeops_yaml')
    @patch('test_coverage_handler.query_testing_standards')
    def test_no_config_skips_check(self, mock_kb, mock_yaml, mock_token):
        """No .outcomeops.yaml and no changed entry point: language defaults
        apply (ADR-064) but there is nothing to evaluate, so the check is
        NOT_EVALUATED (never PASS over files it did not check). The message
        must not embed its own emoji."""
        mock_token.return_value = "token"
        mock_yaml.return_value = None  # No config found
        mock_kb.return_value = ("", None, {})  # 3-tuple: (answer, adr_ref, usage)

        result = check_test_coverage(
            "TEST_COVERAGE", 123, "owner/repo",
            ["src/hello.py"],
            github_token_param="/test/token",
            query_kb_lambda_name="test-query-kb"
        )

        assert result["status"] == "NOT_EVALUATED"
        assert result["message"] == "Not evaluated: no entry points changed"
        # Message must NOT start with a status glyph -- the row's
        # emoji is supplied by format_check_comment.
        assert not result["message"].lstrip().startswith(("✅", "⚠️", "❌"))

    @patch('test_coverage_handler.get_github_token')
    @patch('test_coverage_handler.fetch_outcomeops_yaml')
    @patch('test_coverage_handler.query_testing_standards')
    def test_python_backend_defaults(self, mock_kb, mock_yaml, mock_token):
        """Test: Python backend uses correct default patterns"""
        mock_token.return_value = "token"
        mock_yaml.return_value = {"code_generation": {"backend": "python"}}
        mock_kb.return_value = ("", None, {})  # 3-tuple: (answer, adr_ref, usage)

        result = check_test_coverage(
            "TEST_COVERAGE", 123, "owner/repo",
            ["lambda/hello/handler.py", "lambda/tests/unit/test_hello.py"],
            github_token_param="/test/token",
            query_kb_lambda_name="test-query-kb"
        )

        assert result["status"] == "PASS"
        assert "All source files have test coverage" in result["message"]

    @patch('test_coverage_handler.get_github_token')
    @patch('test_coverage_handler.fetch_outcomeops_yaml')
    @patch('test_coverage_handler.query_testing_standards')
    def test_python_handler_missing_test(self, mock_kb, mock_yaml, mock_token):
        """Test: Python handler without test warns when no testing ADR is
        cited (only the language defaults expect the test)."""
        mock_token.return_value = "token"
        mock_yaml.return_value = {"code_generation": {"backend": "python"}}
        mock_kb.return_value = ("", None, {})  # 3-tuple: (answer, adr_ref, usage)

        result = check_test_coverage(
            "TEST_COVERAGE", 123, "owner/repo",
            ["lambda/new-handler/handler.py"],
            github_token_param="/test/token",
            query_kb_lambda_name="test-query-kb"
        )

        assert result["status"] == "WARN"
        assert result["message"] == (
            "1 source file(s) missing tests expected by Python default conventions"
        )
        assert len(result["details"]) >= 1
        assert "new-handler" in result["details"][0]

    @patch('test_coverage_handler.get_github_token')
    @patch('test_coverage_handler.fetch_outcomeops_yaml')
    @patch('test_coverage_handler.query_testing_standards')
    def test_hyphen_underscore_matching(self, mock_kb, mock_yaml, mock_token):
        """Test: Handler with hyphens matches test with underscores"""
        mock_token.return_value = "token"
        mock_yaml.return_value = {"code_generation": {"backend": "python"}}
        mock_kb.return_value = ("", None, {})  # 3-tuple: (answer, adr_ref, usage)

        result = check_test_coverage(
            "TEST_COVERAGE", 123, "owner/repo",
            ["lambda/list-recent-docs/handler.py", "lambda/tests/unit/test_list_recent_docs.py"],
            github_token_param="/test/token",
            query_kb_lambda_name="test-query-kb"
        )

        assert result["status"] == "PASS"
        assert "All source files have test coverage" in result["message"]

    @patch('test_coverage_handler.get_github_token')
    @patch('test_coverage_handler.fetch_outcomeops_yaml')
    @patch('test_coverage_handler.query_testing_standards')
    def test_explicit_patterns_override(self, mock_kb, mock_yaml, mock_token):
        """Test: Explicit patterns in .outcomeops.yaml take precedence"""
        mock_token.return_value = "token"
        mock_yaml.return_value = {
            "testing": {
                "source_patterns": ["custom/src/**/*.py"],
                "test_patterns": ["custom/tests/**/*.py"],
                "exclude_patterns": ["custom/tests/**"]
            }
        }
        mock_kb.return_value = ("", None, {})  # 3-tuple: (answer, adr_ref, usage)

        result = check_test_coverage(
            "TEST_COVERAGE", 123, "owner/repo",
            ["custom/src/module.py", "custom/tests/test_module.py"],
            github_token_param="/test/token",
            query_kb_lambda_name="test-query-kb"
        )

        assert result["status"] == "PASS"

    @patch('test_coverage_handler.get_github_token')
    @patch('test_coverage_handler.fetch_outcomeops_yaml')
    @patch('test_coverage_handler.query_testing_standards')
    def test_customer_adr_reference(self, mock_kb, mock_yaml, mock_token):
        """Test: Customer's ADR reference is used in messages"""
        mock_token.return_value = "token"
        mock_yaml.return_value = {"code_generation": {"backend": "python"}}
        mock_kb.return_value = ("According to ADR-005, all code must have tests...", "ADR-005", {})

        result = check_test_coverage(
            "TEST_COVERAGE", 123, "owner/repo",
            ["lambda/hello/handler.py", "lambda/tests/unit/test_hello.py"],
            github_token_param="/test/token",
            query_kb_lambda_name="test-query-kb"
        )

        assert result["status"] == "PASS"
        assert "ADR-005" in result["message"]

    @patch('test_coverage_handler.get_github_token')
    @patch('test_coverage_handler.fetch_outcomeops_yaml')
    @patch('test_coverage_handler.query_testing_standards')
    def test_customer_adr_in_failure_message(self, mock_kb, mock_yaml, mock_token):
        """Test: Customer's ADR reference appears in failure message"""
        mock_token.return_value = "token"
        mock_yaml.return_value = {"code_generation": {"backend": "python"}}
        mock_kb.return_value = ("Per ADR-007, tests are mandatory", "ADR-007", {})

        result = check_test_coverage(
            "TEST_COVERAGE", 123, "owner/repo",
            ["lambda/new-handler/handler.py"],
            github_token_param="/test/token",
            query_kb_lambda_name="test-query-kb"
        )

        assert result["status"] == "FAIL"
        assert "ADR-007 violation" in result["message"]
        # Details may have more items due to local/global standards - check first detail
        assert "ADR-007" in result["details"][0] or "new-handler" in result["details"][0]

    @patch('test_coverage_handler.get_github_token')
    @patch('test_coverage_handler.fetch_outcomeops_yaml')
    @patch('test_coverage_handler.query_testing_standards')
    def test_java_backend_defaults(self, mock_kb, mock_yaml, mock_token):
        """Test: Java backend uses correct default patterns"""
        mock_token.return_value = "token"
        mock_yaml.return_value = {"code_generation": {"backend": "java"}}
        mock_kb.return_value = ("", None, {})  # 3-tuple: (answer, adr_ref, usage)

        result = check_test_coverage(
            "TEST_COVERAGE", 123, "owner/repo",
            [
                "src/main/java/com/example/UserController.java",
                "src/test/java/com/example/UserControllerTest.java"
            ],
            github_token_param="/test/token",
            query_kb_lambda_name="test-query-kb"
        )

        assert result["status"] == "PASS"

    @patch('test_coverage_handler.get_github_token')
    @patch('test_coverage_handler.fetch_outcomeops_yaml')
    @patch('test_coverage_handler.query_testing_standards')
    def test_typescript_backend_defaults(self, mock_kb, mock_yaml, mock_token):
        """Test: TypeScript backend uses correct default patterns"""
        mock_token.return_value = "token"
        mock_yaml.return_value = {"code_generation": {"backend": "typescript"}}
        mock_kb.return_value = ("", None, {})  # 3-tuple: (answer, adr_ref, usage)

        result = check_test_coverage(
            "TEST_COVERAGE", 123, "owner/repo",
            [
                "src/routes/users.ts",
                "src/routes/users.test.ts"
            ],
            github_token_param="/test/token",
            query_kb_lambda_name="test-query-kb"
        )

        assert result["status"] == "PASS"

    @patch('test_coverage_handler.get_github_token')
    @patch('test_coverage_handler.fetch_outcomeops_yaml')
    @patch('test_coverage_handler.fetch_repo_test_files')
    @patch('test_coverage_handler.query_testing_standards')
    def test_no_source_files_not_evaluated(self, mock_kb, mock_repo_tests, mock_yaml, mock_token):
        """Test: No source files to check passes"""
        mock_token.return_value = "token"
        mock_yaml.return_value = {"code_generation": {"backend": "python"}}
        mock_repo_tests.return_value = []
        mock_kb.return_value = ("", None, {})  # 3-tuple: (answer, adr_ref, usage)

        result = check_test_coverage(
            "TEST_COVERAGE", 123, "owner/repo",
            ["README.md", "docs/guide.md"],
            github_token_param="/test/token",
            query_kb_lambda_name="test-query-kb"
        )

        # No entry point changed: nothing was evaluated, so never PASS.
        assert result["status"] == "NOT_EVALUATED"
        assert result["message"] == "Not evaluated: no entry points changed"
        assert result["details"] == []


class TestMessagesDoNotEmbedStatusGlyph:
    """Regression guard: check-result messages must NOT start with a
    status emoji. ``handler.format_check_comment`` supplies the glyph
    on the summary line; a message like "✅ All tests pass" then
    stacks as "✅ TEST COVERAGE: ✅ All tests pass"."""

    _GLYPHS = ("✅", "⚠️", "❌", ":white_check_mark:", ":warning:", ":x:")

    @patch('test_coverage_handler.get_github_token')
    @patch('test_coverage_handler.fetch_outcomeops_yaml')
    @patch('test_coverage_handler.query_testing_standards')
    @patch('test_coverage_handler.fetch_repo_test_files')
    def test_pass_message_has_no_leading_glyph(
        self, mock_repo_files, mock_kb, mock_yaml, mock_token,
    ):
        mock_token.return_value = "t"
        mock_yaml.return_value = {"code_generation": {"backend": "python"}}
        mock_kb.return_value = ("", "ADR-003", {})
        mock_repo_files.return_value = ["lambda/hello/tests/test_hello.py"]

        result = check_test_coverage(
            "TEST_COVERAGE", 1, "owner/repo",
            ["lambda/hello/handler.py"],
            github_token_param="/test/token",
            query_kb_lambda_name="test-query-kb",
        )
        assert result["status"] == "PASS"
        assert not result["message"].lstrip().startswith(self._GLYPHS)

    @patch('test_coverage_handler.get_github_token')
    @patch('test_coverage_handler.fetch_outcomeops_yaml')
    @patch('test_coverage_handler.query_testing_standards')
    @patch('test_coverage_handler.fetch_repo_test_files')
    def test_fail_message_has_no_leading_glyph(
        self, mock_repo_files, mock_kb, mock_yaml, mock_token,
    ):
        mock_token.return_value = "t"
        mock_yaml.return_value = {"code_generation": {"backend": "python"}}
        mock_kb.return_value = ("", None, {})
        mock_repo_files.return_value = []  # no tests exist -> WARN (no ADR)

        result = check_test_coverage(
            "TEST_COVERAGE", 1, "owner/repo",
            ["lambda/hello/handler.py"],
            github_token_param="/test/token",
            query_kb_lambda_name="test-query-kb",
        )
        assert result["status"] == "WARN"
        assert not result["message"].lstrip().startswith(self._GLYPHS)


class TestFetchOutcomeopsYamlRefParam:
    """.outcomeops.yaml is fetched at the PR HEAD, not the default branch.
    Was skipping the check even when a PR introduced a valid config;
    only merges to main took effect. See commit message on
    'fix(test-coverage): read .outcomeops.yaml at PR head SHA'."""

    @patch('test_coverage_handler.requests.get')
    def test_fetch_outcomeops_yaml_appends_ref_query_param(self, mock_get):
        # Given a ref, the URL carries ?ref=<sha> so GitHub returns the
        # file at that commit, not at the repo default branch.
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.text = "code_generation:\n  backend: python\n"
        mock_get.return_value = mock_response

        result = handler_module.fetch_outcomeops_yaml(
            "owner/repo", "ghp_xxx", ref="deadbeefabc123",
        )
        assert result == {"code_generation": {"backend": "python"}}
        url = mock_get.call_args.args[0]
        assert url == (
            "https://api.github.com/repos/owner/repo/contents/.outcomeops.yaml"
            "?ref=deadbeefabc123"
        )

    @patch('test_coverage_handler.requests.get')
    def test_fetch_outcomeops_yaml_omits_ref_when_none(self, mock_get):
        # Backward compat: existing callers that pass no ref get the
        # default-branch behavior GitHub's API defaults to.
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.text = "code_generation:\n  backend: python\n"
        mock_get.return_value = mock_response

        handler_module.fetch_outcomeops_yaml("owner/repo", "ghp")
        url = mock_get.call_args.args[0]
        assert "?ref=" not in url

    @patch('test_coverage_handler.query_testing_standards')
    @patch('test_coverage_handler.fetch_outcomeops_yaml')
    @patch('shared.pr_metadata.fetch_pr_metadata')
    @patch('test_coverage_handler.get_github_token')
    def test_check_test_coverage_github_passes_head_sha_to_yaml_fetch(
        self, mock_token, mock_pr_meta, mock_yaml, mock_kb,
    ):
        # GitHub path: check_test_coverage fetches PR metadata,
        # then reads .outcomeops.yaml at pr_meta.head_sha.
        from unittest.mock import MagicMock
        mock_token.return_value = "ghp_xxx"
        fake_meta = MagicMock()
        fake_meta.head_sha = "abc123head"
        mock_pr_meta.return_value = fake_meta
        mock_yaml.return_value = {"code_generation": {"backend": "python"}}
        mock_kb.return_value = ("", None, {})

        check_test_coverage(
            "TEST_COVERAGE", 42, "owner/repo",
            ["lambda/hello/handler.py"],
            github_token_param="/test/token",
            query_kb_lambda_name="test-query-kb",
        )

        mock_pr_meta.assert_called_once()
        _, mp_kwargs = mock_pr_meta.call_args
        assert mp_kwargs.get("repository") == "owner/repo"
        assert mp_kwargs.get("github_token") == "ghp_xxx"

        mock_yaml.assert_called_once()
        _, my_kwargs = mock_yaml.call_args
        assert my_kwargs.get("ref") == "abc123head"

    @patch('test_coverage_handler.query_testing_standards')
    @patch('test_coverage_handler.fetch_outcomeops_yaml')
    @patch('shared.pr_metadata.fetch_pr_metadata')
    @patch('test_coverage_handler.get_github_token')
    def test_check_test_coverage_github_falls_back_to_default_branch_on_pr_meta_fail(
        self, mock_token, mock_pr_meta, mock_yaml, mock_kb,
    ):
        # If fetch_pr_metadata throws (bad token, deleted branch, etc.)
        # we fall back to the pre-fix behavior: read from default branch.
        from shared.pr_metadata import PRMetadataError
        mock_token.return_value = "ghp"
        mock_pr_meta.side_effect = PRMetadataError("boom")
        mock_yaml.return_value = None
        mock_kb.return_value = ("", None, {})

        check_test_coverage(
            "TEST_COVERAGE", 42, "owner/repo",
            ["lambda/hello/handler.py"],
            github_token_param="/test/token",
            query_kb_lambda_name="test-query-kb",
        )

        # fallback call: no ref kwarg, or ref is None
        assert mock_yaml.called
        _, fallback_kwargs = mock_yaml.call_args
        assert fallback_kwargs.get("ref") is None


class TestParseTestingConfig:
    """Tests for parsing testing config from .outcomeops.yaml"""

    def test_parse_require_tests_config(self):
        """Test parsing require_tests format"""
        raw_config = {
            "code_generation": {"backend": "java"},
            "testing": {
                "require_tests": [
                    {
                        "pattern": "src/main/java/**/*Controller.java",
                        "test_pattern": "src/test/java/**/{name}Tests.java",
                        "description": "Controllers require tests"
                    }
                ],
                "exclude_from_tests": [
                    {
                        "pattern": "src/main/java/**/*Repository.java",
                        "reason": "Tested via integration tests"
                    }
                ]
            }
        }

        config = parse_testing_config(raw_config, "java")

        assert len(config.require_tests) == 1
        assert config.require_tests[0].pattern == "src/main/java/**/*Controller.java"
        assert config.require_tests[0].description == "Controllers require tests"
        assert len(config.exclude_from_tests) == 1
        assert config.exclude_from_tests[0].pattern == "src/main/java/**/*Repository.java"
        assert config.exclude_from_tests[0].reason == "Tested via integration tests"

    def test_parse_legacy_format(self):
        """Test parsing legacy source_patterns/test_patterns format"""
        raw_config = {
            "testing": {
                "source_patterns": ["src/**/*.py"],
                "test_patterns": ["**/test_*.py"],
                "exclude_patterns": ["**/tests/**"]
            }
        }

        config = parse_testing_config(raw_config)

        assert config.source_patterns == ["src/**/*.py"]
        assert config.test_patterns == ["**/test_*.py"]
        assert config.exclude_patterns == ["**/tests/**"]

    def test_parse_empty_config(self):
        """Test parsing empty testing config"""
        raw_config = {}
        config = parse_testing_config(raw_config)

        assert config.require_tests == []
        assert config.exclude_from_tests == []
        assert config.test_patterns == []


class TestIsFileExcluded:
    """Tests for file exclusion logic"""

    def test_file_matches_exclusion_pattern(self):
        """Test file matching exclusion pattern"""
        exclusions = [
            TestExclusion(
                pattern="src/main/java/**/*Repository.java",
                reason="Repos tested via integration tests"
            )
        ]

        is_excluded, reason = is_file_excluded(
            "src/main/java/com/example/UserRepository.java",
            exclusions
        )

        assert is_excluded
        assert "Repos tested" in reason

    def test_file_not_excluded(self):
        """Test file not matching any exclusion"""
        exclusions = [
            TestExclusion(
                pattern="src/main/java/**/*Repository.java",
                reason="Repos tested via integration tests"
            )
        ]

        is_excluded, reason = is_file_excluded(
            "src/main/java/com/example/UserController.java",
            exclusions
        )

        assert not is_excluded
        assert reason == ""


class TestFileRequiresTests:
    """Tests for determining if a file requires tests"""

    def test_controller_requires_tests(self):
        """Test that controller matches require_tests pattern"""
        requirements = [
            TestRequirement(
                pattern="src/main/java/**/*Controller.java",
                test_pattern="src/test/java/**/{name}Tests.java",
                description="Controllers require @WebMvcTest"
            )
        ]

        requires, req = file_requires_tests(
            "src/main/java/com/example/UserController.java",
            requirements
        )

        assert requires
        assert req.description == "Controllers require @WebMvcTest"

    def test_model_does_not_require_tests(self):
        """Test that model doesn't match require_tests patterns"""
        requirements = [
            TestRequirement(
                pattern="src/main/java/**/*Controller.java",
                test_pattern="src/test/java/**/{name}Tests.java",
                description="Controllers require tests"
            )
        ]

        requires, req = file_requires_tests(
            "src/main/java/com/example/model/User.java",
            requirements
        )

        assert not requires
        assert req is None


class TestFetchRepoTestFiles:
    """Tests for fetching all test files from repository"""

    @patch('test_coverage_handler.requests.get')
    def test_fetch_repo_test_files_success(self, mock_get):
        """Test successfully fetching test files from repo"""
        # Mock repo info response
        repo_response = MagicMock()
        repo_response.status_code = 200
        repo_response.json.return_value = {"default_branch": "main"}

        # Mock tree response
        tree_response = MagicMock()
        tree_response.status_code = 200
        tree_response.json.return_value = {
            "tree": [
                {"path": "src/main/java/App.java", "type": "blob"},
                {"path": "src/test/java/AppTests.java", "type": "blob"},
                {"path": "src/test/java/ServiceTests.java", "type": "blob"},
                {"path": "README.md", "type": "blob"},
            ]
        }

        mock_get.side_effect = [repo_response, tree_response]

        test_files = fetch_repo_test_files(
            "owner/repo",
            "token",
            ["src/test/java/**/*Tests.java"]
        )

        assert len(test_files) == 2
        assert "src/test/java/AppTests.java" in test_files
        assert "src/test/java/ServiceTests.java" in test_files

    @patch('test_coverage_handler.requests.get')
    def test_fetch_repo_test_files_api_error(self, mock_get):
        """Test handling API error gracefully"""
        mock_get.side_effect = Exception("API error")

        test_files = fetch_repo_test_files(
            "owner/repo",
            "token",
            ["src/test/java/**/*Tests.java"]
        )

        assert test_files == []


class TestNewFormatIntegration:
    """Integration tests for the new require_tests/exclude_from_tests format"""

    @patch('test_coverage_handler.get_github_token')
    @patch('test_coverage_handler.fetch_outcomeops_yaml')
    @patch('test_coverage_handler.fetch_repo_test_files')
    @patch('test_coverage_handler.query_testing_standards')
    def test_java_repository_excluded_from_tests(self, mock_kb, mock_repo_tests, mock_yaml, mock_token):
        """Test: Java repository files are excluded from test requirements"""
        mock_token.return_value = "token"
        mock_yaml.return_value = {
            "code_generation": {"backend": "java"},
            "testing": {
                "require_tests": [
                    {
                        "pattern": "src/main/java/**/*Controller.java",
                        "test_pattern": "src/test/java/**/{name}Tests.java",
                        "description": "Controllers require tests"
                    }
                ],
                "exclude_from_tests": [
                    {
                        "pattern": "src/main/java/**/*Repository.java",
                        "reason": "Spring Data repos tested via integration tests"
                    }
                ],
                "test_patterns": ["src/test/java/**/*Tests.java"]
            }
        }
        mock_repo_tests.return_value = []  # No existing tests
        mock_kb.return_value = ("", None, {})  # 3-tuple: (answer, adr_ref, usage)

        result = check_test_coverage(
            "TEST_COVERAGE", 123, "owner/repo",
            [
                "src/main/java/com/example/PetRepository.java",
                "src/main/java/com/example/VisitRepository.java"
            ],
            github_token_param="/test/token",
            query_kb_lambda_name="test-query-kb"
        )

        # Should PASS because repositories are excluded
        assert result["status"] == "PASS"
        assert "excluded per config" in result["message"]

    @patch('test_coverage_handler.get_github_token')
    @patch('test_coverage_handler.fetch_outcomeops_yaml')
    @patch('test_coverage_handler.fetch_repo_test_files')
    @patch('test_coverage_handler.query_testing_standards')
    def test_java_controller_requires_test(self, mock_kb, mock_repo_tests, mock_yaml, mock_token):
        """Test: Java controller without test fails"""
        mock_token.return_value = "token"
        mock_yaml.return_value = {
            "code_generation": {"backend": "java"},
            "testing": {
                "require_tests": [
                    {
                        "pattern": "src/main/java/**/*Controller.java",
                        "test_pattern": "src/test/java/**/{name}Tests.java",
                        "description": "Controllers require @WebMvcTest"
                    }
                ],
                "exclude_from_tests": [
                    {
                        "pattern": "src/main/java/**/*Repository.java",
                        "reason": "Tested via integration tests"
                    }
                ],
                "test_patterns": ["src/test/java/**/*Tests.java"]
            }
        }
        mock_repo_tests.return_value = []  # No existing tests
        mock_kb.return_value = ("", None, {})  # 3-tuple: (answer, adr_ref, usage)

        result = check_test_coverage(
            "TEST_COVERAGE", 123, "owner/repo",
            ["src/main/java/com/example/PetStatisticsController.java"],
            github_token_param="/test/token",
            query_kb_lambda_name="test-query-kb"
        )

        assert result["status"] == "FAIL"
        assert "1 source file(s) missing required tests" in result["message"]
        assert "PetStatisticsController" in result["details"][0]

    @patch('test_coverage_handler.get_github_token')
    @patch('test_coverage_handler.fetch_outcomeops_yaml')
    @patch('test_coverage_handler.fetch_repo_test_files')
    @patch('test_coverage_handler.query_testing_standards')
    def test_java_controller_with_existing_repo_test(self, mock_kb, mock_repo_tests, mock_yaml, mock_token):
        """Test: Controller passes when test exists in repo (not in PR)"""
        mock_token.return_value = "token"
        mock_yaml.return_value = {
            "code_generation": {"backend": "java"},
            "testing": {
                "require_tests": [
                    {
                        "pattern": "src/main/java/**/*Controller.java",
                        "test_pattern": "src/test/java/**/{name}Tests.java",
                        "description": "Controllers require tests"
                    }
                ],
                "test_patterns": ["src/test/java/**/*Tests.java"]
            }
        }
        # Test file exists in repo but not in PR changed files
        mock_repo_tests.return_value = [
            "src/test/java/com/example/stats/PetStatisticsControllerTests.java"
        ]
        mock_kb.return_value = ("", None, {})  # 3-tuple: (answer, adr_ref, usage)

        result = check_test_coverage(
            "TEST_COVERAGE", 123, "owner/repo",
            ["src/main/java/com/example/stats/PetStatisticsController.java"],
            github_token_param="/test/token",
            query_kb_lambda_name="test-query-kb"
        )

        assert result["status"] == "PASS"
        assert "All source files have test coverage" in result["message"]

    @patch('test_coverage_handler.get_github_token')
    @patch('test_coverage_handler.fetch_outcomeops_yaml')
    @patch('test_coverage_handler.fetch_repo_test_files')
    @patch('test_coverage_handler.query_testing_standards')
    def test_mixed_files_correct_handling(self, mock_kb, mock_repo_tests, mock_yaml, mock_token):
        """Test: Mixed files - some excluded, some require tests"""
        mock_token.return_value = "token"
        mock_yaml.return_value = {
            "code_generation": {"backend": "java"},
            "testing": {
                "require_tests": [
                    {
                        "pattern": "src/main/java/**/*Controller.java",
                        "test_pattern": "src/test/java/**/{name}Tests.java",
                        "description": "Controllers require tests"
                    }
                ],
                "exclude_from_tests": [
                    {
                        "pattern": "src/main/java/**/*Repository.java",
                        "reason": "Tested via integration tests"
                    }
                ],
                "test_patterns": ["src/test/java/**/*Tests.java"]
            }
        }
        # Test exists for controller
        mock_repo_tests.return_value = [
            "src/test/java/com/example/PetControllerTests.java"
        ]
        mock_kb.return_value = ("", None, {})  # 3-tuple: (answer, adr_ref, usage)

        result = check_test_coverage(
            "TEST_COVERAGE", 123, "owner/repo",
            [
                "src/main/java/com/example/PetController.java",  # Has test
                "src/main/java/com/example/PetRepository.java",  # Excluded
                "src/main/java/com/example/model/Pet.java",  # No pattern match
            ],
            github_token_param="/test/token",
            query_kb_lambda_name="test-query-kb"
        )

        assert result["status"] == "PASS"


class TestUsageTracking:
    """Tests for usage tracking in test coverage check"""

    @patch('test_coverage_handler.get_github_token')
    @patch('test_coverage_handler.fetch_outcomeops_yaml')
    @patch('test_coverage_handler.query_testing_standards')
    def test_usage_tracker_returned_in_result(self, mock_kb, mock_yaml, mock_token):
        """Test: UsageTracker is returned in check result"""
        mock_token.return_value = "token"
        mock_yaml.return_value = {"code_generation": {"backend": "python"}}
        # Return usage data from KB query
        mock_kb.return_value = ("Testing standards", None, {"input_tokens": 100, "output_tokens": 50})

        result = check_test_coverage(
            "TEST_COVERAGE", 123, "owner/repo",
            ["lambda/hello/handler.py", "lambda/tests/unit/test_hello.py"],
            github_token_param="/test/token",
            query_kb_lambda_name="test-query-kb"
        )

        assert result["status"] == "PASS"
        assert "usage" in result
        # UsageTracker should have usage data from both local and global queries
        usage = result["usage"]
        assert hasattr(usage, 'total_tokens')

    @patch('test_coverage_handler.get_github_token')
    @patch('test_coverage_handler.fetch_outcomeops_yaml')
    @patch('test_coverage_handler.query_testing_standards')
    def test_usage_aggregated_from_local_and_global_queries(self, mock_kb, mock_yaml, mock_token):
        """Test: Usage is aggregated from both local and global KB queries"""
        mock_token.return_value = "token"
        mock_yaml.return_value = {"code_generation": {"backend": "python"}}
        # Return usage data from KB query (called twice: local and global)
        mock_kb.return_value = ("Testing standards", None, {"input_tokens": 100, "output_tokens": 50})

        result = check_test_coverage(
            "TEST_COVERAGE", 123, "owner/repo",
            ["lambda/hello/handler.py", "lambda/tests/unit/test_hello.py"],
            github_token_param="/test/token",
            query_kb_lambda_name="test-query-kb"
        )

        assert result["status"] == "PASS"
        usage = result["usage"]
        # query_testing_standards is called twice (local + global)
        # Each call adds 100 input + 50 output tokens
        assert usage.total_tokens == 300  # (100+50) * 2 = 300

    @patch('test_coverage_handler.get_github_token')
    @patch('test_coverage_handler.fetch_outcomeops_yaml')
    @patch('test_coverage_handler.query_testing_standards')
    def test_empty_usage_when_no_kb_response(self, mock_kb, mock_yaml, mock_token):
        """Test: Empty usage when KB returns no usage data"""
        mock_token.return_value = "token"
        mock_yaml.return_value = {"code_generation": {"backend": "python"}}
        # Return empty usage
        mock_kb.return_value = ("", None, {})

        result = check_test_coverage(
            "TEST_COVERAGE", 123, "owner/repo",
            ["lambda/hello/handler.py", "lambda/tests/unit/test_hello.py"],
            github_token_param="/test/token",
            query_kb_lambda_name="test-query-kb"
        )

        assert result["status"] == "PASS"
        usage = result["usage"]
        assert usage.total_tokens == 0


class TestLocalGlobalStandards:
    """Tests for local/global testing standards (ADR-007)"""

    @patch('test_coverage_handler.get_github_token')
    @patch('test_coverage_handler.fetch_outcomeops_yaml')
    @patch('test_coverage_handler.query_testing_standards')
    def test_local_adr_takes_precedence(self, mock_kb, mock_yaml, mock_token):
        """Test: Local ADR reference takes precedence over global"""
        mock_token.return_value = "token"
        mock_yaml.return_value = {"code_generation": {"backend": "python"}}

        # First call (local) returns local ADR, second call (global) returns global ADR
        mock_kb.side_effect = [
            ("Local testing standards per ADR-LOCAL", "ADR-LOCAL", {}),
            ("Global testing standards per ADR-GLOBAL", "ADR-GLOBAL", {}),
        ]

        result = check_test_coverage(
            "TEST_COVERAGE", 123, "owner/repo",
            ["lambda/hello/handler.py", "lambda/tests/unit/test_hello.py"],
            github_token_param="/test/token",
            query_kb_lambda_name="test-query-kb"
        )

        assert result["status"] == "PASS"
        # Local ADR should take precedence
        assert "ADR-LOCAL" in result["message"]

    @patch('test_coverage_handler.get_github_token')
    @patch('test_coverage_handler.fetch_outcomeops_yaml')
    @patch('test_coverage_handler.query_testing_standards')
    def test_falls_back_to_global_when_no_local(self, mock_kb, mock_yaml, mock_token):
        """Test: Falls back to global ADR when no local ADR found"""
        mock_token.return_value = "token"
        mock_yaml.return_value = {"code_generation": {"backend": "python"}}

        # First call (local) returns no ADR, second call (global) returns global ADR
        mock_kb.side_effect = [
            ("", None, {}),  # No local standards
            ("Global testing standards per ADR-GLOBAL", "ADR-GLOBAL", {}),
        ]

        result = check_test_coverage(
            "TEST_COVERAGE", 123, "owner/repo",
            ["lambda/hello/handler.py", "lambda/tests/unit/test_hello.py"],
            github_token_param="/test/token",
            query_kb_lambda_name="test-query-kb"
        )

        assert result["status"] == "PASS"
        # Global ADR should be used as fallback
        assert "ADR-GLOBAL" in result["message"]


# --- Provider passthrough to the scope resolver (ADR-052 provider parity) ---

from contextlib import ExitStack  # noqa: E402


@pytest.mark.parametrize("provider,repository,ado_kwargs", [
    ("gitlab", "group/sub/project", {}),
    ("azure_devops", "org/project/repo",
     {"ado_org": "org", "ado_project": "project", "ado_repo": "repo"}),
])
def test_test_coverage_passes_provider_to_scope_resolver(provider, repository, ado_kwargs):
    from shared.repo_metadata import RepoMetadataError

    with ExitStack() as stack:
        if provider == "gitlab":
            stack.enter_context(patch('check_handlers.gitlab_context.get_gitlab_token', return_value="gl"))
            stack.enter_context(patch('check_handlers.gitlab_context.get_gitlab_base_url', return_value="https://gl"))
        else:
            stack.enter_context(patch.object(handler_module, 'refresh_ado_token', return_value="ado"))
        # Repo metadata unavailable: the check continues with no config.
        stack.enter_context(patch(
            'shared.repo_metadata.fetch_repo_metadata', side_effect=RepoMetadataError("down"),
        ))
        scope = stack.enter_context(patch(
            'shared.pr_check_scope.resolve_pr_check_workspace_scope', return_value=["ws-a"],
        ))
        standards = stack.enter_context(patch.object(
            handler_module, 'query_testing_standards', return_value=("", None, None),
        ))
        check_test_coverage(
            "TEST_COVERAGE", 1, repository, ["src/app.py"], "/p", "qkb",
            provider=provider, connection_id="c", **ado_kwargs,
        )

    scope.assert_called_once_with(
        check_type="TEST_COVERAGE", repo_name=repository, provider=provider,
    )
    for call in standards.call_args_list:
        assert call.kwargs["workspace_ids"] == ["ws-a"]
    assert standards.call_count == 2


# --- Per-file language defaults (ADR-064) ---------------------------------


def _run_defaults(changed_files, repo_tree, kb=None, raw_config=None, **kwargs):
    """Run the check on GitHub with no network: .outcomeops.yaml is
    ``raw_config``, the repo test listing is ``repo_tree`` filtered by the
    patterns the check asks for. Returns (result, kb_mock, tree_mock)."""
    def _tree(repository, token, patterns):
        return [f for f in repo_tree if matches_pattern(f, patterns)]

    with patch.object(handler_module, "get_github_token", return_value="tok"), \
         patch("shared.pr_metadata.fetch_pr_metadata", return_value=MagicMock(head_sha="abc")), \
         patch.object(handler_module, "fetch_outcomeops_yaml", return_value=raw_config), \
         patch("shared.pr_check_scope.resolve_pr_check_workspace_scope", return_value=None), \
         patch.object(handler_module, "fetch_repo_test_files", side_effect=_tree) as tree_mock, \
         patch.object(handler_module, "query_testing_standards",
                      return_value=kb or ("", None, {})) as kb_mock:
        result = check_test_coverage(
            "TEST_COVERAGE", 7, "owner/repo", changed_files,
            github_token_param="/t", query_kb_lambda_name="qkb", **kwargs,
        )
    return result, kb_mock, tree_mock


def _global_languages(kb_mock):
    return [
        (c.kwargs.get("language"), c.kwargs.get("framework_hint"))
        for c in kb_mock.call_args_list if c.kwargs.get("scope") == "global"
    ]


class TestLanguageDefaults:

    def test_csharp_controller_covered_by_unit_test_project(self):
        result, kb, tree = _run_defaults(
            ["src/Ordering.API/Controllers/OrdersController.cs"],
            ["tests/Ordering.UnitTests/OrdersControllerTests.cs", "src/Ordering.API/Program.cs"],
        )
        assert result["status"] == "PASS"
        assert result["message"] == "All source files have test coverage"
        patterns = tree.call_args.args[2]
        assert "**/*Tests.cs" in patterns
        assert _global_languages(kb) == [("csharp", None)]

    def test_csharp_controller_missing_test_warns_without_testing_adr(self):
        result, _, _ = _run_defaults(
            ["src/Ordering.API/Controllers/OrdersController.cs"],
            ["tests/Ordering.UnitTests/BasketControllerTests.cs"],
        )
        assert result["status"] == "WARN"
        assert result["message"] == (
            "1 source file(s) missing tests expected by C# default conventions"
        )
        assert "OrdersController.cs" in result["details"][0]
        assert "C# default conventions expect a test file" in result["details"][0]
        assert "ADR" not in result["details"][0]
        assert "Add a C# test file that includes `OrdersController`" in result["details"][0]
        assert "Config source: language defaults (C#)" in result["details"][0]

    def test_csharp_program_matched_by_test_project_name(self):
        result, _, _ = _run_defaults(
            ["src/Ordering.API/Program.cs"],
            ["tests/Ordering.API.Tests/StartupSmoke.cs"],
        )
        assert result["status"] == "PASS"

    def test_polyglot_go_and_python_both_defaults_used(self):
        result, kb, tree = _run_defaults(
            ["cmd/api/main.go", "lambda/x/handler.py"],
            ["cmd/api/main_test.go", "lambda/tests/unit/test_x.py"],
        )
        assert result["status"] == "PASS"
        patterns = tree.call_args.args[2]
        assert "**/*_test.go" in patterns
        assert "**/test_*.py" in patterns
        assert _global_languages(kb) == [("go", None), ("python", "aws-lambda")]

    def test_polyglot_python_missing_go_covered(self):
        result, _, _ = _run_defaults(
            ["cmd/api/main.go", "lambda/x/handler.py"],
            ["cmd/api/main_test.go"],
        )
        assert result["status"] == "WARN"
        assert result["message"] == (
            "1 source file(s) missing tests expected by Python default conventions"
        )
        assert len([d for d in result["details"] if "Missing test file" in d]) == 1
        assert "lambda/x/handler.py" in result["details"][0]
        assert "language defaults (Go, Python)" in result["details"][0]

    def test_test_of_another_language_does_not_count(self):
        """A Go test whose path contains the name does not cover a Python
        entry point: each file uses its own language's conventions."""
        result, _, _ = _run_defaults(
            ["lambda/api/handler.py"],
            ["cmd/api/main_test.go"],
        )
        assert result["status"] == "WARN"

    def test_unknown_convention_only_is_not_evaluated(self):
        result, kb, tree = _run_defaults(["src/main.rs"], ["tests/integration.rs"])
        assert result["status"] == "NOT_EVALUATED"
        assert result["message"] == "Not evaluated: no test convention known for Rust"
        assert result["details"] == [
            "- `src/main.rs`: not evaluated (no test convention known for Rust)"
        ]
        assert result["findings"] == []
        tree.assert_not_called()
        assert _global_languages(kb) == [("rust", None)]

    def test_unknown_convention_reported_beside_evaluated_file(self):
        result, _, _ = _run_defaults(
            ["src/main.rs", "lambda/x/handler.py"],
            ["lambda/tests/unit/test_x.py"],
        )
        assert result["status"] == "PASS"
        assert result["message"] == (
            "All source files have test coverage (1 of 2 changed files evaluated)"
        )
        assert result["details"] == [
            "- `src/main.rs`: not evaluated (no test convention known for Rust)"
        ]

    def test_unknown_convention_does_not_hide_failure(self):
        result, _, _ = _run_defaults(["src/main.rs", "lambda/x/handler.py"], [])
        assert result["status"] == "WARN"
        assert result["message"].endswith("(1 of 2 changed files evaluated)")
        assert result["details"][-1] == (
            "- `src/main.rs`: not evaluated (no test convention known for Rust)"
        )

    def test_backend_setting_no_longer_gates_defaults(self):
        """A python-backend repo still checks its C# entry points."""
        result, _, _ = _run_defaults(
            ["src/Api/OrdersController.cs"], [],
            raw_config={"code_generation": {"backend": "python"}},
        )
        assert result["status"] == "WARN"
        assert "OrdersController.cs" in result["details"][0]

    def test_classifier_config_exclusion_removes_entry_point(self):
        result, _, _ = _run_defaults(
            ["lambda/x/handler.py"], [],
            classifier_config={"exclude_patterns": ["lambda/x/*"]},
        )
        assert result["status"] == "NOT_EVALUATED"
        assert result["message"] == "Not evaluated: no entry points changed"

    def test_yaml_exclusion_used_when_job_has_no_classifier_config(self):
        result, _, _ = _run_defaults(
            ["lambda/x/handler.py"], [],
            raw_config={"code_generation": {"exclude_patterns": ["lambda/x/*"]}},
        )
        assert result["status"] == "NOT_EVALUATED"

    def test_explicit_require_tests_still_wins_over_defaults(self):
        """Explicit config owns scope: a Rust entry point outside its patterns
        is not reported, and the controller it names is checked."""
        result, _, _ = _run_defaults(
            ["src/main.rs", "src/Api/OrdersController.cs"],
            ["tests/Api.Tests/OrdersControllerTests.cs"],
            raw_config={"testing": {
                "require_tests": [{"pattern": "src/**/*Controller.cs", "test_pattern": "x"}],
                "test_patterns": ["**/*Tests.cs"],
            }},
        )
        assert result["status"] == "PASS"
        assert "evaluated" not in result["message"]

    def test_finding_message_does_not_overwrite_check_message(self):
        result, _, _ = _run_defaults(
            ["lambda/x/handler.py"], [], anchors={"lambda/x/handler.py": [3, 4]},
            kb=("Handlers need tests.", "ADR-005", {}),
        )
        assert result["status"] == "FAIL"
        assert result["message"] == "1 source file(s) missing required tests (ADR-005 violation)"
        assert result["findings"][0]["line"] == 3
        assert result["findings"][0]["severity"] == "error"
        assert result["findings"][0]["message"] == (
            "This file requires tests but none were found in the PR."
        )

    def test_multiple_global_answers_labelled_per_language(self):
        result, _, _ = _run_defaults(
            ["cmd/api/main.go", "src/Api/OrdersController.cs"], [],
            kb=("Use xUnit.\nLine 2", "ADR-9", {}),
        )
        assert result["status"] == "FAIL"
        assert "**Global Go testing standards (organization-wide ADRs):**" in result["details"]
        assert "**Global C# testing standards (organization-wide ADRs):**" in result["details"]
        assert "ADR-9 violation" in result["message"]

    def test_source_module_languages_queried_when_no_entry_point(self):
        """Explicit config with only module files: the KB is still asked per
        language of the changed source files."""
        _, kb, _ = _run_defaults(
            ["src/lib/util.kt"], [],
            raw_config={"testing": {
                "source_patterns": ["src/**/*.kt"], "test_patterns": ["**/*Test.kt"],
            }},
        )
        assert _global_languages(kb) == [("kotlin", None)]

    def test_kb_failure_per_language_is_logged_not_raised(self, caplog):
        with patch.object(handler_module, "get_github_token", return_value="tok"), \
             patch("shared.pr_metadata.fetch_pr_metadata", return_value=MagicMock(head_sha="a")), \
             patch.object(handler_module, "fetch_outcomeops_yaml", return_value=None), \
             patch("shared.pr_check_scope.resolve_pr_check_workspace_scope", return_value=None), \
             patch.object(handler_module, "fetch_repo_test_files", return_value=[]), \
             patch.object(handler_module, "query_testing_standards",
                          side_effect=RuntimeError("kb down")):
            result = check_test_coverage(
                "TEST_COVERAGE", 7, "owner/repo", ["lambda/x/handler.py"],
                github_token_param="/t", query_kb_lambda_name="qkb",
            )
        assert result["status"] == "WARN"
        assert "Could not query global testing standards: kb down" in caplog.text


class TestLanguageDefaultTables:

    @pytest.mark.parametrize("path,language,expected", [
        ("lambda/list-recent-docs/handler.py", "python", "list-recent-docs"),
        ("src/app/main.py", "python", "main"),
        ("lambda/foo/utils.py", "python", "utils"),
        ("src/Ordering.API/Program.cs", "csharp", "Ordering.API"),
        ("src/Api/OrdersController.cs", "csharp", "OrdersController"),
        ("src/main/kotlin/OrderController.kt", "kotlin", "OrderController"),
        ("src/routes/users.js", "javascript", "users"),
        ("app/controllers/users_controller.rb", "ruby", "users_controller"),
        ("src/Controller/UserController.php", "php", "UserController"),
        ("app/controllers/HomeController.scala", "scala", "HomeController"),
    ])
    def test_name_extractor_per_language(self, path, language, expected):
        assert extract_name(path, language) == expected

    def test_fallback_uses_classifier_entry_point_name(self):
        assert extract_name("lambda/fn/handler.py", "") == "fn"
        assert extract_name("cmd/worker/main.go", "unknown") == "worker"

    @pytest.mark.parametrize("language,test_path", [
        ("csharp", "tests/Ordering.UnitTests/OrdersControllerTests.cs"),
        ("csharp", "Ordering.Tests/Helpers.cs"),
        ("kotlin", "src/test/kotlin/OrderControllerTest.kt"),
        ("javascript", "src/__tests__/users.js"),
        ("javascript", "src/routes/users.spec.mjs"),
        ("java", "orders/src/test/java/com/x/OrderControllerIT.java"),
        ("ruby", "spec/controllers/users_controller_spec.rb"),
        ("php", "tests/UserControllerTest.php"),
        ("scala", "test/HomeControllerSpec.scala"),
    ])
    def test_test_patterns_per_language(self, language, test_path):
        assert matches_pattern(test_path, BACKEND_DEFAULTS[language]["test_patterns"])

    def test_csharp_test_names_are_case_sensitive(self):
        assert not matches_pattern("src/Api/Contest.cs", BACKEND_DEFAULTS["csharp"]["test_patterns"])


class TestGlobalQueryText:

    def _query(self, **kwargs):
        response = {"Payload": MagicMock(read=MagicMock(return_value=json.dumps(
            {"statusCode": 200, "body": json.dumps({
                "answer": "per ADR-12",
                "sources": ["ADR: ADR-012-testing-standards"],
            })}
        ).encode()))}
        with patch.object(handler_module.lambda_client, "invoke", return_value=response) as inv:
            answer, adr, _ = handler_module.query_testing_standards(
                "qkb", "owner/repo", scope="global", **kwargs,
            )
        assert adr == "ADR-012"
        return json.loads(inv.call_args.kwargs["Payload"])["query"]

    def test_language_query(self):
        assert self._query(language="csharp") == (
            "What are our testing standards for C#? "
            "Include test location, naming, framework and required cases."
        )

    def test_python_without_lambda_hint_uses_language_query(self):
        assert self._query(language="python").startswith("What are our testing standards for Python?")

    def test_python_lambda_keeps_lambda_query(self):
        assert self._query(language="python", framework_hint="aws-lambda") == (
            handler_module._LAMBDA_GLOBAL_QUERY
        )

    def test_no_language_keeps_lambda_query(self):
        assert self._query() == handler_module._LAMBDA_GLOBAL_QUERY


# --- Testing ADR citation and "no standards" answers -----------------------

testing_adr_from_sources = handler_module.testing_adr_from_sources
is_no_standards_answer = handler_module.is_no_standards_answer

_NO_INFO = (
    "I don't have enough information in the knowledge base to answer this "
    "question. Please ensure relevant documentation has been ingested."
)


def _kb_response(answer, sources=None, usage=None):
    body = {"answer": answer, "sources": sources or []}
    if usage:
        body["usage"] = usage
    return {"Payload": MagicMock(read=MagicMock(return_value=json.dumps(
        {"statusCode": 200, "body": json.dumps(body)}
    ).encode()))}


class TestTestingAdrFromSources:

    @pytest.mark.parametrize("sources,expected", [
        (["ADR: ADR-005-testing-standards"], "ADR-005"),
        (["ADR: ADR-006-python-testing-imports (Enterprise)"], "ADR-006"),
        (["README.md - repo", "ADR: adr_013-lambda-test-import-structure"], "ADR-013"),
        (["ADR: ADR-001-java-coding-standards", "ADR: ADR-016-csharp-test-discovery"], "ADR-016"),
    ])
    def test_testing_adr_cited(self, sources, expected):
        assert testing_adr_from_sources(sources) == expected

    @pytest.mark.parametrize("sources", [
        ["ADR: ADR-001-java-coding-standards"],
        ["ADR: ADR-001-java-coding-standards (Testing Workspace)"],
        ["ADR - repo", "ADR: testing-standards", "Code map - repo"],
        ["testing-guide.md - repo"],
        [None, 3],
        [],
        None,
        "ADR: ADR-005-testing-standards",
    ])
    def test_no_testing_adr(self, sources):
        assert testing_adr_from_sources(sources) is None


class TestNoStandardsAnswer:

    @pytest.mark.parametrize("answer", [
        _NO_INFO,
        "There are no testing standards for owner/repo. The only repo ADR is ADR-001.",
        "No repo-specific testing standards were found in the knowledge base.",
        "The knowledge base does not contain testing standards for Java.",
        "There is no testing documentation for this repository.",
    ])
    def test_detected(self, answer):
        assert is_no_standards_answer(answer)

    @pytest.mark.parametrize("answer", [
        "",
        None,
        "Per ADR-005, tests live in lambda/tests/unit and use pytest.",
        "Tests live in tests/. " + "x" * 400 + " there are no testing standards",
    ])
    def test_not_detected(self, answer):
        assert not is_no_standards_answer(answer)


class TestQueryTestingStandardsCitation:

    def _query(self, response):
        with patch.object(handler_module.lambda_client, "invoke", return_value=response):
            return handler_module.query_testing_standards("qkb", "owner/repo", scope="local")

    def test_adr_in_answer_prose_is_not_cited(self):
        """Live regression: a coding-standards ADR named in the prose is
        not the testing rule."""
        answer, adr, _ = self._query(_kb_response(
            "The only repo ADR is ADR-001, about coding standards.",
            ["ADR: ADR-001-java-coding-standards"],
        ))
        assert adr is None
        assert answer.startswith("The only repo ADR")

    def test_testing_adr_source_is_cited(self):
        _, adr, _ = self._query(_kb_response(
            "Tests use pytest.", ["ADR: ADR-006-python-testing-imports"],
        ))
        assert adr == "ADR-006"

    def test_no_information_answer_is_dropped_with_usage_kept(self, caplog):
        usage = {"input_tokens": 3, "output_tokens": 2}
        caplog.set_level("INFO")
        result = self._query(_kb_response(
            _NO_INFO, ["ADR: ADR-005-testing-standards"], usage,
        ))
        assert result == ("", None, usage)
        assert "[test_coverage] No testing standards (local) in KB" in caplog.text


def _run_with_kb_lambda(changed_files, responses, repo_tree=()):
    """Run the check with the real query_testing_standards; ``responses``
    maps a query-text fragment to the query-kb response it gets."""
    def _invoke(FunctionName, Payload):
        query = json.loads(Payload)["query"]
        for fragment, response in responses.items():
            if fragment in query:
                return response
        return _kb_response(_NO_INFO)

    with patch.object(handler_module, "get_github_token", return_value="tok"), \
         patch("shared.pr_metadata.fetch_pr_metadata", return_value=MagicMock(head_sha="abc")), \
         patch.object(handler_module, "fetch_outcomeops_yaml", return_value=None), \
         patch("shared.pr_check_scope.resolve_pr_check_workspace_scope", return_value=None), \
         patch.object(handler_module, "fetch_repo_test_files", return_value=list(repo_tree)), \
         patch.object(handler_module.lambda_client, "invoke", side_effect=_invoke):
        return check_test_coverage(
            "TEST_COVERAGE", 7, "owner/repo", changed_files,
            github_token_param="/t", query_kb_lambda_name="qkb",
        )


class TestCodingAdrOnlyRepo:
    """A repo whose only ADR is a coding-standards ADR: a missing test is a
    WARN by language defaults, cites no ADR and quotes no refusal."""

    def test_untested_java_entry_point_warns_without_adr(self):
        result = _run_with_kb_lambda(
            ["src/main/java/com/acme/OrderController.java"],
            {
                "specifically for the owner/repo": _kb_response(
                    "There are no testing standards for owner/repo. The only repo "
                    "ADR is ADR-001, about coding standards, not testing.",
                    ["ADR: ADR-001-java-coding-standards"],
                ),
            },
        )
        assert result["status"] == "WARN"
        assert result["message"] == (
            "1 source file(s) missing tests expected by Java default conventions"
        )
        joined = "\n".join(result["details"])
        assert "ADR-001" not in result["message"] + joined
        assert "violation" not in result["message"]
        assert "Java default conventions expect a test file" in joined
        assert "Config source: language defaults (Java)" in joined
        assert "enough information" not in joined
        assert "testing standards (" not in joined

    def test_real_standards_answer_is_still_quoted(self):
        result = _run_with_kb_lambda(
            ["src/main/java/com/acme/OrderController.java"],
            {
                "testing standards for Java": _kb_response(
                    "Use JUnit 5 under src/test/java.", ["README.md - repo"],
                ),
            },
        )
        assert result["status"] == "WARN"
        assert "**Global testing standards (organization-wide ADRs):**" in result["details"]
        assert "Use JUnit 5 under src/test/java." in result["details"]
        assert not any("Local testing standards" in d for d in result["details"])

    def test_testing_adr_source_makes_missing_test_fail(self):
        result = _run_with_kb_lambda(
            ["lambda/new-handler/handler.py"],
            {
                "global Lambda handler testing standards": _kb_response(
                    "Every handler needs a unit test.",
                    ["ADR: ADR-006-python-testing-imports"],
                ),
            },
        )
        assert result["status"] == "FAIL"
        assert result["message"] == (
            "1 source file(s) missing required tests (ADR-006 violation)"
        )
        assert "ADR-006 requires tests for new code" in result["details"][0]

    def test_polyglot_warning_names_each_missing_language(self):
        result, _, _ = _run_defaults(
            ["cmd/api/main.go", "src/Api/OrdersController.cs", "lambda/x/handler.py"],
            ["lambda/tests/unit/test_x.py"],
        )
        assert result["status"] == "WARN"
        assert result["message"] == (
            "2 source file(s) missing tests expected by Go, C# default conventions"
        )
        assert all(f["severity"] == "warning" for f in result["findings"])

    def test_explicit_config_without_adr_still_fails(self):
        result, _, _ = _run_defaults(
            ["src/lib/util.kt"], [],
            raw_config={"testing": {
                "source_patterns": ["src/**/*.kt"], "test_patterns": ["**/*Test.kt"],
            }},
        )
        assert result["status"] == "FAIL"
        assert result["message"] == (
            "1 source file(s) missing required tests (testing standards violation)"
        )
