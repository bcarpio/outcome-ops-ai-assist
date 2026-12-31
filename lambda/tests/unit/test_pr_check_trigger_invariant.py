# Copyright 2025-2026 OutcomeOps
# SPDX-License-Identifier: Apache-2.0
"""
Trigger invariant for PR checks (ADR-064, ADR-032, ADR-054).

For a set of fixture PRs covering every language the classifier routes, this
file runs analyze-pr's ``parse_changed_files`` and then calls every triggered
check (ADR_COMPLIANCE, ARCHITECTURAL_DUPLICATION, BREAKING_CHANGES, TEST_COVERAGE,
README_FRESHNESS) with the knowledge base, model, provider fetch and symbol-graph
reader replaced by deterministic fakes. It asserts:

(a) a check that read none of the files in its scope never returns PASS;
(b) every file in a check's scope is either evaluated by the check (a fake
    recorded the read) or listed in ``details`` as "not evaluated".

Each check's scope is the set of changed files that check is responsible for:

- ADR_COMPLIANCE, BREAKING_CHANGES: every source and infrastructure file.
- ARCHITECTURAL_DUPLICATION, TEST_COVERAGE: every source entry point.
- README_FRESHNESS: every entry point and infrastructure file (docs are read, not triggers).
"""

import importlib.util
import json
import os
import re
import sys
from contextlib import ExitStack
from types import ModuleType, SimpleNamespace
from typing import Any, Dict, List, Optional, Set
from unittest.mock import patch

import pytest

# Load the analyze-pr handler module with a unique name to avoid conflicts.
_analyze_pr_path = os.path.join(os.path.dirname(__file__), '../../analyze-pr/handler.py')
# The handler imports sibling modules (pr_summary) by bare name, as it does
# from the root of its deployed zip; mirror that here.
_analyze_pr_dir = os.path.abspath(os.path.dirname(_analyze_pr_path))
if _analyze_pr_dir not in sys.path:
    sys.path.insert(0, _analyze_pr_dir)
_analyze_spec = importlib.util.spec_from_file_location(
    "analyze_pr_handler_trigger_invariant", _analyze_pr_path
)
analyze_pr = importlib.util.module_from_spec(_analyze_spec)
sys.modules['analyze_pr_handler_trigger_invariant'] = analyze_pr
_analyze_spec.loader.exec_module(analyze_pr)

# First, load bedrock_utils module (dependency for every check handler).
bedrock_utils_path = os.path.join(
    os.path.dirname(__file__),
    '../../process-pr-check/check_handlers/bedrock_utils.py'
)
bedrock_spec = importlib.util.spec_from_file_location("bedrock_utils", bedrock_utils_path)
bedrock_module = importlib.util.module_from_spec(bedrock_spec)
bedrock_spec.loader.exec_module(bedrock_module)

# Create a fake check_handlers package that contains bedrock_utils.
# This is needed because check handlers use relative import: from .bedrock_utils import ...
check_handlers_package = ModuleType("check_handlers")
check_handlers_package.__path__ = [os.path.dirname(bedrock_utils_path)]
check_handlers_package.bedrock_utils = bedrock_module
sys.modules['check_handlers'] = check_handlers_package
sys.modules['check_handlers.bedrock_utils'] = bedrock_module


def _load_check(name: str) -> ModuleType:
    """Load one check handler as part of the check_handlers package, under a
    module name unique to this file so other test files' modules are kept."""
    path = os.path.join(
        os.path.dirname(__file__),
        f'../../process-pr-check/check_handlers/{name}.py'
    )
    module_name = f"check_handlers.trigger_invariant_{name}"
    spec = importlib.util.spec_from_file_location(
        module_name, path, submodule_search_locations=[os.path.dirname(path)]
    )
    module = importlib.util.module_from_spec(spec)
    module.__package__ = "check_handlers"
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


adr_module = _load_check("adr_compliance")
dup_module = _load_check("architectural_duplication")
readme_module = _load_check("readme_freshness")
breaking_module = _load_check("breaking_changes")
coverage_module = _load_check("test_coverage")

from shared.source_files import (  # noqa: E402
    KIND_DOCS, KIND_IAC, classify_file, is_entry_point, is_evaluable,
)

REPO = "acme/orders"
PR_NUMBER = 7
ONE_LINE_HUNK = "@@ -1,1 +1,1 @@\n-old line\n+new line\n"
WORKSPACE = "ws-fixture"

ADR = "ADR_COMPLIANCE"
DUP = "ARCHITECTURAL_DUPLICATION"
BREAKING = "BREAKING_CHANGES"
COVERAGE = "TEST_COVERAGE"
README = "README_FRESHNESS"
CHECKS = (ADR, DUP, BREAKING, COVERAGE, README)


# ---------------------------------------------------------------------------
# Fixture PRs: (path, GitHub file status)
# ---------------------------------------------------------------------------

JAVA = [
    ("src/main/java/com/acme/orders/OrderController.java", "modified"),
    ("src/main/java/com/acme/orders/OrderService.java", "modified"),
]
CSHARP = [
    ("src/Orders.Api/Controllers/OrderController.cs", "modified"),
    ("src/Orders.Domain/Order.cs", "modified"),
]
GO = [
    ("cmd/api/main.go", "modified"),
    ("internal/x/y.go", "modified"),
]
TYPESCRIPT = [
    ("src/routes/a.ts", "added"),
    ("src/lib/b.ts", "modified"),
]
PYTHON_OUTSIDE_LAMBDA = [
    ("src/app/main.py", "modified"),
]
REPO_LAYOUT = [
    ("lambda/chat/handler.py", "modified"),
    ("terraform/main.tf", "modified"),
]
HELM = [
    ("charts/api/Chart.yaml", "modified"),
    ("charts/api/templates/deployment.yaml", "modified"),
]
DOCS = [
    ("README.md", "modified"),
    ("docs/guide.md", "modified"),
]
POLYGLOT = JAVA + CSHARP + GO + TYPESCRIPT + PYTHON_OUTSIDE_LAMBDA + REPO_LAYOUT
REPO_LAYOUT_WITH_DOCS = REPO_LAYOUT + [("README.md", "modified")]

FIXTURES = {
    "java": JAVA,
    "csharp": CSHARP,
    "go": GO,
    "typescript": TYPESCRIPT,
    "python_outside_lambda": PYTHON_OUTSIDE_LAMBDA,
    "repo_layout": REPO_LAYOUT,
    "polyglot": POLYGLOT,
    "helm": HELM,
    "docs": DOCS,
    "repo_layout_with_docs": REPO_LAYOUT_WITH_DOCS,
}

# Fixtures on which a check is known to pass without reading its files.
# Empty: README freshness now counts classifier IaC (Helm) as infrastructure
# and is not triggered by docs alone (ADR-064). Add a name here only with an
# issue link; strict xfail turns red once the check is fixed.
README_ZERO_READ_PASS: set = set()


def _github_files(fixture):
    return [
        analyze_pr.GitHubFile(filename=path, status=status, additions=1, deletions=1, changes=2)
        for path, status in fixture
    ]


def _triggered(fixture) -> Dict[str, Any]:
    with patch.object(analyze_pr.logger, "info"), patch.object(analyze_pr.logger, "debug"):
        return analyze_pr.parse_changed_files(_github_files(fixture))


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------

class _NoSymbolIndex:
    """A file symbol index that resolves no line (no changed symbol)."""

    def at(self, line):
        return None


class FakeReader:
    """Symbol-graph reader fake: records every file plane 1 reads."""

    class SymbolGraphUnavailable(Exception):
        pass

    def __init__(self):
        self.files_read: List[str] = []

    def file_symbol_index(self, workspace_id, repo, file_path):
        self.files_read.append(file_path)
        return _NoSymbolIndex()

    def definitions(self, workspace_id, sid):
        return SimpleNamespace(sites=[], complete=True)

    def callers(self, workspace_id, sid):
        return SimpleNamespace(sites=[], complete=True)

    def importers(self, workspace_id, sid):
        return SimpleNamespace(sites=[], complete=True)


class FakePRSource:
    """README freshness provider access fake: one-line hunk per path."""

    instances: List["FakePRSource"] = []

    def __init__(self, **kwargs):
        self.diffed: List[str] = []
        self.base_sha = "base"
        self.head_sha = "head"
        FakePRSource.instances.append(self)

    def file_at(self, path, sha):
        return None  # no .outcomeops.yaml: default doc locations

    def file_diffs(self, paths):
        self.diffed.extend(paths)
        return {p: f"diff --git a/{p} b/{p}\n{ONE_LINE_HUNK}" for p in paths}


class Harness:
    """Patches every external dependency of the five checks and records what
    each check read."""

    def __init__(
        self,
        *,
        scope_ok: bool = True,
        no_standards_for: Optional[str] = None,
        breaking_kb_fails: bool = False,
    ):
        self.scope_ok = scope_ok
        self.no_standards_for = no_standards_for
        self.breaking_kb_fails = breaking_kb_fails
        self.reader = FakeReader()
        self.adr_models: List[str] = []
        self.adr_diffs: List[str] = []
        self.dup_diffs: List[str] = []
        self.dup_summarized: List[str] = []
        self.breaking_handlers: List[str] = []
        self.breaking_queries: List[str] = []
        self.coverage_names: List[str] = []
        self.readme_infra: Set[str] = set()
        self.readme_handlers: List[str] = []
        self.readme_model_calls: List[Dict[str, Any]] = []
        self._stack = ExitStack()

    # -- shared --------------------------------------------------------------
    def _scope(self, **kwargs):
        if not self.scope_ok:
            raise RuntimeError("workspace scope table unreachable")
        return [WORKSPACE]

    # -- ADR compliance ------------------------------------------------------
    def _adr_kb(self, lambda_name, query, top_k=3, workspace_ids=None):
        if self.no_standards_for and self.no_standards_for in query:
            return {"answer": "", "sources": []}
        return {"answer": "Standard: validate input and log errors.", "sources": ["ADR-001.md"]}

    def _adr_diff(self, repository, pr_number, file_path, token):
        self.adr_diffs.append(file_path)
        return f"diff --git a/{file_path} b/{file_path}\n{ONE_LINE_HUNK}"

    def _adr_bedrock(self, prompt, **kwargs):
        match = re.search(r"^FILE: (.+)$", prompt, re.MULTILINE)
        self.adr_models.append(match.group(1).strip() if match else "")
        body = {"compliant": True, "explanation": "Follows the standards",
                "suggestions": [], "violations": []}
        return json.dumps(body), bedrock_module.BedrockUsage(model_id="fake", input_tokens=1, output_tokens=1)

    # -- architectural duplication -------------------------------------------
    def _dup_diff(self, repository, pr_number, file_path, token):
        self.dup_diffs.append(file_path)
        return f"diff --git a/{file_path} b/{file_path}\n{ONE_LINE_HUNK}"

    def _dup_summarize(self, repository, handler_files, file_diffs, usage_tracker, workspace_id=""):
        self.dup_summarized.extend(handler_files)
        return "Handles orders."

    # -- breaking changes ----------------------------------------------------
    def _breaking_handler_name(self, file_path, config=None):
        self.breaking_handlers.append(file_path)
        return self._real_breaking_handler_name(file_path, config)

    def _breaking_kb(self, lambda_name, query, top_k=5, workspace_ids=None):
        if self.breaking_kb_fails:
            raise RuntimeError("query-kb unavailable")
        self.breaking_queries.append(query)
        if not workspace_ids:
            return []
        return [breaking_module.KbVectorResult(
            score=0.5, text="Unrelated summary text.", source="other/summary",
            doc_type="handler-group-summary",
        )]

    # -- test coverage -------------------------------------------------------
    def _coverage_name(self, path, backend):
        self.coverage_names.append(path)
        return self._real_coverage_name(path, backend)

    # -- README freshness ----------------------------------------------------
    def _readme_infra(self, path, infra_dir, infra_tool="terraform"):
        result = self._real_readme_infra(path, infra_dir, infra_tool)
        if result:
            self.readme_infra.add(path)
        return result

    def _readme_handler_names(self, files, config=None):
        self.readme_handlers.extend(files)
        return self._real_readme_handler_names(files, config)

    def _readme_model(self, readme_diff, handler_names, infra_names, usage_tracker, workspace_id=""):
        self.readme_model_calls.append(
            {"diff": readme_diff, "handlers": handler_names, "infra": infra_names}
        )
        return {"adequate": True, "explanation": "Docs cover the change."}

    # -- context manager -----------------------------------------------------
    def __enter__(self):
        s = self._stack
        self._real_breaking_handler_name = breaking_module.extract_handler_name
        self._real_coverage_name = coverage_module.extract_name
        self._real_readme_infra = readme_module.is_infrastructure_file
        self._real_readme_handler_names = readme_module.extract_handler_names
        FakePRSource.instances = []

        s.enter_context(patch("shared.pr_check_scope.resolve_pr_check_workspace_scope", side_effect=self._scope))
        s.enter_context(patch("shared.pr_check_scope.find_workspaces_for_repo", return_value={WORKSPACE}))

        s.enter_context(patch.object(adr_module, "get_github_token", return_value="gh-token"))
        s.enter_context(patch.object(adr_module, "query_knowledge_base", side_effect=self._adr_kb))
        s.enter_context(patch.object(adr_module, "fetch_pr_file_diff", side_effect=self._adr_diff))
        s.enter_context(patch.object(adr_module, "call_bedrock", side_effect=self._adr_bedrock))

        s.enter_context(patch.object(dup_module, "get_github_token", return_value="gh-token"))
        s.enter_context(patch.object(dup_module, "fetch_pr_file_diff", side_effect=self._dup_diff))
        s.enter_context(patch.object(dup_module, "summarize_pr_with_claude", side_effect=self._dup_summarize))
        s.enter_context(patch.object(dup_module, "extract_functional_keywords", return_value=["order handling"]))
        s.enter_context(patch.object(
            dup_module, "query_knowledge_base",
            return_value={"answer": "Other repo handles invoices.", "sources": ["other/invoices"]},
        ))
        s.enter_context(patch.object(
            dup_module, "analyze_similarity_with_claude",
            return_value={"hasSimilar": False, "findings": []},
        ))

        s.enter_context(patch.object(breaking_module, "extract_handler_name", side_effect=self._breaking_handler_name))
        s.enter_context(patch.object(breaking_module, "query_vector_search", side_effect=self._breaking_kb))

        s.enter_context(patch.object(coverage_module, "get_github_token", return_value="gh-token"))
        s.enter_context(patch(
            "shared.pr_metadata.fetch_pr_metadata",
            return_value=SimpleNamespace(base_sha="base", head_sha="head"),
        ))
        s.enter_context(patch.object(coverage_module, "fetch_outcomeops_yaml", return_value=None))
        s.enter_context(patch.object(coverage_module, "fetch_repo_test_files", return_value=[]))
        s.enter_context(patch.object(
            coverage_module, "query_testing_standards",
            return_value=("Every entry point needs a unit test (ADR-005).", "ADR-005", {}),
        ))
        s.enter_context(patch.object(coverage_module, "extract_name", side_effect=self._coverage_name))

        s.enter_context(patch.object(readme_module, "_PRSource", FakePRSource))
        s.enter_context(patch.object(readme_module, "is_infrastructure_file", side_effect=self._readme_infra))
        s.enter_context(patch.object(readme_module, "extract_handler_names", side_effect=self._readme_handler_names))
        s.enter_context(patch.object(readme_module, "analyze_readme_with_claude", side_effect=self._readme_model))
        return self

    def __exit__(self, *exc):
        return self._stack.__exit__(*exc)

    # -- running -------------------------------------------------------------
    def run(self, check: str, changed_files: List[str]) -> Dict[str, Any]:
        common = dict(check_type=check, pr_number=PR_NUMBER, repository=REPO,
                      changed_files=changed_files)
        if check == ADR:
            return adr_module.check_adr_compliance(
                **common, query_kb_lambda_name="query-kb", github_token_param="/gh")
        if check == DUP:
            return dup_module.check_architectural_duplication(
                **common, query_kb_lambda_name="query-kb", github_token_param="/gh", anchors={})
        if check == BREAKING:
            blocks = {
                f: [SimpleNamespace(removed_base_lines=(1,), insert_after_base_line=None, head_anchor=1)]
                for f in changed_files
            }
            return breaking_module.check_breaking_changes(
                **common, query_kb_lambda_name="query-kb", anchors={},
                change_blocks=blocks, head_texts={}, reader=self.reader)
        if check == COVERAGE:
            return coverage_module.check_test_coverage(
                **common, github_token_param="/gh", query_kb_lambda_name="query-kb", anchors={})
        if check == README:
            return readme_module.check_readme_freshness(
                **common, github_token_param="/gh", new_files=None)
        raise AssertionError(check)

    # -- evidence ------------------------------------------------------------
    def evaluated(self, check: str, result: Dict[str, Any], scope: List[str]) -> Set[str]:
        """Files in ``scope`` the check demonstrably read."""
        if check == ADR:
            return set(self.adr_models) & set(self.adr_diffs)
        if check == DUP:
            return set(self.dup_summarized) & set(self.dup_diffs)
        if check == BREAKING:
            heuristic = set()
            for path in set(self.breaking_handlers):
                cf = classify_file(path)
                if cf.kind == KIND_IAC:
                    heuristic.add(path)  # IaC is judged by path (infra change)
                    continue
                name = self._real_breaking_handler_name(path)
                if any(name in q for q in self.breaking_queries):
                    heuristic.add(path)
            return heuristic | set(self.reader.files_read)
        if check == COVERAGE:
            return set(self.coverage_names)
        if check == README:
            read: Set[str] = set(self.readme_infra)
            entry_points = [p for p in scope if is_entry_point(classify_file(p))]
            iac = [p for p in scope if classify_file(p).kind == KIND_IAC]
            counted_details = " ".join(result.get("details", []))
            if iac and (self.readme_model_calls or "Infrastructure files changed (" in counted_details):
                # IaC outside the configured infrastructure directory (Helm,
                # Kubernetes, CloudFormation) is counted in code as an
                # infrastructure change and passed to the model by name.
                read |= set(iac)
            if self.readme_model_calls:
                read |= set(self.readme_handlers) & set(entry_points)
                diffed = {p for src in FakePRSource.instances for p in src.diffed}
                read |= {p for p in scope if classify_file(p).kind == KIND_DOCS and p in diffed}
            elif result["status"] == "WARN" and entry_points:
                # "Documentation not updated": the entry points were counted
                # (code-computed) in the message details.
                counted = " ".join(result.get("details", []))
                if f"({len(entry_points)} file(s))" in counted:
                    read |= set(entry_points)
            return read
        raise AssertionError(check)


def _scope(check: str, changed_files: List[str]) -> List[str]:
    classified = [classify_file(p) for p in changed_files]
    if check in (ADR, BREAKING):
        return [cf.path for cf in classified if is_evaluable(cf)]
    if check in (DUP, COVERAGE):
        return [cf.path for cf in classified if is_entry_point(cf)]
    if check == README:
        return [
            cf.path for cf in classified
            if is_entry_point(cf) or cf.kind in (KIND_IAC, KIND_DOCS)
        ]
    raise AssertionError(check)


def _not_evaluated_paths(result: Dict[str, Any]) -> Set[str]:
    paths = set()
    for line in result.get("details", []):
        m = re.match(r"^- `([^`]+)`: not evaluated \(", line)
        if m:
            paths.add(m.group(1))
    return paths


def _assert_invariant(check: str, result: Dict[str, Any], scope: List[str], evaluated: Set[str]):
    read = evaluated & set(scope)
    unread_listed = _not_evaluated_paths(result)
    # (a) no PASS over zero read files.
    if not read:
        assert result["status"] != "PASS", (
            f"{check} returned PASS but read none of {scope}: {result['message']}"
        )
    # (b) every scoped file is read or listed as not evaluated.
    missing = [p for p in scope if p not in read and p not in unread_listed]
    assert not missing, (
        f"{check} neither evaluated nor reported {missing}; "
        f"status={result['status']} message={result['message']!r} details={result.get('details')}"
    )
    # A NOT_EVALUATED result read nothing and says why.
    if result["status"] == "NOT_EVALUATED":
        assert result["message"].startswith("Not evaluated: ")
    # Any unread file makes the code-computed clause appear on a read verdict.
    if read and unread_listed & set(scope) and result["status"] != "NOT_EVALUATED":
        assert re.search(r"\(\d+ of \d+ changed files evaluated\)", result["message"]), result["message"]


def _params():
    out = []
    for name in FIXTURES:
        triggered = set(_triggered(FIXTURES[name])["checks_to_run"])
        for check in CHECKS:
            if check not in triggered:
                continue  # TestTriggers pins which checks each fixture triggers
            marks = []
            if check == README and name in README_ZERO_READ_PASS:
                marks.append(pytest.mark.xfail(
                    strict=True,
                    reason="README_FRESHNESS returns PASS without reading any triggering file",
                ))
            out.append(pytest.param(name, check, marks=marks, id=f"{name}-{check}"))
    return out


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------

class TestTriggers:
    """parse_changed_files triggers the checks each fixture needs."""

    @pytest.mark.parametrize("name", [n for n in FIXTURES if n not in ("docs", "helm")])
    def test_code_fixtures_trigger_adr_breaking_readme_and_entry_point_checks(self, name):
        checks = set(_triggered(FIXTURES[name])["checks_to_run"])
        assert {ADR, BREAKING, README, COVERAGE, DUP} <= checks

    def test_helm_triggers_adr_breaking_readme_only(self):
        checks = set(_triggered(HELM)["checks_to_run"]) & set(CHECKS)
        assert checks == {ADR, BREAKING, README}

    def test_docs_only_triggers_no_code_check(self):
        # A docs-only change has nothing new to document (ADR-064), so not
        # even README freshness is queued.
        checks = set(_triggered(DOCS)["checks_to_run"]) & set(CHECKS)
        assert checks == set()

    def test_empty_pr_triggers_nothing(self):
        assert _triggered([])["checks_to_run"] == []


class TestTriggerInvariant:
    """Every triggered check evaluates or reports each file in its scope."""

    @pytest.mark.parametrize("name,check", _params())
    def test_triggered_check_evaluates_or_reports_every_file(self, name, check):
        parsed = _triggered(FIXTURES[name])
        assert check in parsed["checks_to_run"]
        changed = parsed["changed_files"]
        with Harness() as h:
            result = h.run(check, changed)
            scope = _scope(check, changed)
            assert scope, f"{check} triggered for {name} with an empty scope"
            _assert_invariant(check, result, scope, h.evaluated(check, result, scope))

    @pytest.mark.parametrize("check", CHECKS)
    def test_polyglot_over_the_file_cap_reports_skipped_files(self, check, monkeypatch):
        monkeypatch.setenv("PR_CHECK_MAX_FILES_PER_CHECK", "2")
        changed = _triggered(POLYGLOT)["changed_files"]
        with Harness() as h:
            result = h.run(check, changed)
            scope = _scope(check, changed)
            _assert_invariant(check, result, scope, h.evaluated(check, result, scope))
        if check in (ADR, DUP):
            assert any("over the per-check file limit of 2" in d for d in result["details"])
            assert "of " in result["message"] and "changed files evaluated" in result["message"]


class TestAdrComplianceNoStandards:
    """No standards for a language: those files are not evaluated, never PASS."""

    def test_java_without_standards_is_not_evaluated(self):
        changed = _triggered(JAVA)["changed_files"]
        with Harness(no_standards_for="Java") as h:
            result = h.run(ADR, changed)
            assert h.adr_models == []
        assert result["status"] == "NOT_EVALUATED"
        assert "no standards found for Java" in result["message"]
        assert _not_evaluated_paths(result) == set(changed)

    def test_polyglot_without_java_standards_reports_only_java(self):
        changed = _triggered(POLYGLOT)["changed_files"]
        java = {p for p, _ in JAVA}
        with Harness(no_standards_for="Java") as h:
            result = h.run(ADR, changed)
            scope = _scope(ADR, changed)
            _assert_invariant(ADR, result, scope, h.evaluated(ADR, result, scope))
            assert not java & set(h.adr_models)
        assert result["status"] == "PASS"
        assert _not_evaluated_paths(result) == java
        n = len(scope)
        assert f"({n - len(java)} of {n} changed files evaluated)" in result["message"]


class TestBreakingChangesPlanes:
    """Plane 1 counts as read only when the workspace scope resolves."""

    @pytest.mark.parametrize("name", ["java", "csharp", "go", "typescript", "polyglot"])
    def test_scope_failure_reports_module_files_as_symbol_graph_unavailable(self, name):
        changed = _triggered(FIXTURES[name])["changed_files"]
        modules = [
            p for p in changed
            if not is_entry_point(classify_file(p)) and classify_file(p).kind != KIND_IAC
        ]
        assert modules
        with Harness(scope_ok=False) as h:
            result = h.run(BREAKING, changed)
            assert h.reader.files_read == []
            scope = _scope(BREAKING, changed)
            _assert_invariant(BREAKING, result, scope, h.evaluated(BREAKING, result, scope))
        for path in modules:
            assert f"- `{path}`: not evaluated (symbol graph unavailable)" in result["details"]
        assert "safe to modify" not in result["message"]

    def test_scope_resolved_reads_every_plane1_file(self):
        changed = _triggered(POLYGLOT)["changed_files"]
        with Harness() as h:
            result = h.run(BREAKING, changed)
            plane1 = [p for p in changed if classify_file(p).kind != KIND_IAC]
            assert sorted(set(h.reader.files_read)) == sorted(plane1)
        assert result["status"] == "PASS"
        assert _not_evaluated_paths(result) == set()

    def test_helm_only_heuristic_pass_does_not_claim_safety(self):
        changed = _triggered(HELM)["changed_files"]
        with Harness() as h:
            result = h.run(BREAKING, changed)
            assert h.reader.files_read == []
        assert result["status"] == "PASS"
        assert "safe to modify" not in result["message"]
        assert result["message"] == breaking_module.HEURISTIC_ONLY_PASS_MESSAGE

    def test_heuristic_failure_and_scope_failure_is_not_evaluated(self):
        changed = _triggered(JAVA)["changed_files"]
        with Harness(scope_ok=False, breaking_kb_fails=True) as h:
            result = h.run(BREAKING, changed)
        assert result["status"] == "NOT_EVALUATED"
        assert _not_evaluated_paths(result) == set(changed)
        assert "analysis failed" in result["message"]
        assert "symbol graph unavailable" in result["message"]


class TestHarnessEvidence:
    """The README evidence helper only credits files the check counted."""

    def test_readme_warn_without_matching_count_credits_no_entry_point(self):
        h = Harness()
        result = {"status": "WARN", "details": ["Entry point files changed (9 file(s))"]}
        assert h.evaluated(README, result, ["cmd/api/main.go"]) == set()

    def test_not_evaluated_paths_ignores_other_detail_lines(self):
        result = {"details": ["**a.py**: bad", "- `b.py`: not evaluated (analysis failed)"]}
        assert _not_evaluated_paths(result) == {"b.py"}
