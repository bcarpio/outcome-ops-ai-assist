# Copyright 2025-2026 OutcomeOps
# SPDX-License-Identifier: Apache-2.0
"""Unit tests for the Go extractor."""

from __future__ import annotations

import os
import sys

import pytest

EXTRACTOR_PARENT = os.path.abspath(
    os.path.join(os.path.dirname(__file__), "..", "..", "process-batch-summary")
)
if EXTRACTOR_PARENT not in sys.path:
    sys.path.insert(0, EXTRACTOR_PARENT)

from extractor import extract_facts  # noqa: E402


FIXTURE_DIR = os.path.abspath(
    os.path.join(os.path.dirname(__file__), "..", "fixtures", "extractor", "go")
)


def _load(name: str):
    return list(extract_facts(os.path.join(FIXTURE_DIR, name), "go"))


def _by_kind(facts, kind):
    return [f for f in facts if f.kind == kind]


class TestAllEdges:
    @pytest.fixture
    def facts(self):
        return _load("all_edges.go")

    def test_imports(self, facts):
        imports = _by_kind(facts, "imports")
        targets = [f.target_symbol_id for f in imports]
        assert any("go:fmt::*" in t for t in targets)
        assert any("go:github.com/foo/bar::*" in t for t in targets)

    def test_method_namespace_uses_receiver_type(self, facts):
        defines = _by_kind(facts, "defines")
        ids = [f.target_symbol_id for f in defines]
        assert any("Service::Confirm" in i for i in ids)

    def test_top_level_func(self, facts):
        defines = _by_kind(facts, "defines")
        ids = [f.target_symbol_id for f in defines]
        assert any(i.endswith("::TopLevel") for i in ids)
        assert any(i.endswith("::helper") for i in ids)

    def test_selector_call_preserved(self, facts):
        calls = _by_kind(facts, "calls")
        targets = [f.target_symbol_id for f in calls]
        assert any("fmt.Println" in t for t in targets)
        assert any("bar.DoThing" in t for t in targets)


class TestNameCollisions:
    @pytest.fixture
    def facts(self):
        return _load("name_collisions.go")

    def test_distinct_method_ids(self, facts):
        defines = _by_kind(facts, "defines")
        ids = {f.target_symbol_id for f in defines}
        a_methods = [i for i in ids if "A::Helper" in i]
        b_methods = [i for i in ids if "B::Helper" in i]
        assert a_methods and b_methods


class TestSignatures:
    """``defines`` facts carry the Go signature so BREAKING_CHANGES can compare
    a function's base and head contract (ADR-054)."""

    SOURCE = b"""package mathx

func Add(a, b int) int { return a + b }

func Join(sep string, parts ...string) (string, error) { return "", nil }

func Ignore(int, string) {}

func (s *Service) Confirm(id string) bool { return true }
"""

    @pytest.fixture
    def sigs(self):
        from extractor import extract_facts_from_bytes

        facts = extract_facts_from_bytes("mathx/mathx.go", "go", self.SOURCE)
        return {
            f.target_symbol_id: f.signature
            for f in facts if f.kind == "defines"
        }

    @staticmethod
    def _params(sig):
        return [(p.name, p.type) for p in sig.params]

    def test_grouped_names_share_the_type(self, sigs):
        sig = sigs["go:mathx::Add"]
        assert self._params(sig) == [("a", "int"), ("b", "int")]
        assert sig.returns == "int"

    def test_variadic_and_multiple_results(self, sigs):
        sig = sigs["go:mathx::Join"]
        assert self._params(sig) == [("sep", "string"), ("parts", "...string")]
        assert sig.returns == "(string, error)"

    def test_unnamed_params_and_no_result(self, sigs):
        sig = sigs["go:mathx::Ignore"]
        assert self._params(sig) == [("", "int"), ("", "string")]
        assert sig.returns is None

    def test_method_receiver_is_not_a_param(self, sigs):
        sig = sigs["go:mathx::Service::Confirm"]
        assert self._params(sig) == [("id", "string")]
        assert sig.returns == "bool"

    def test_parameter_added_changes_the_signature(self):
        from extractor import extract_facts_from_bytes

        def sig(src):
            return next(
                f.signature for f in extract_facts_from_bytes("mathx/mathx.go", "go", src)
                if f.kind == "defines")

        base = sig(b"package mathx\nfunc Add(a, b int) int { return a + b }\n")
        head = sig(b"package mathx\nfunc Add(a, b, factor int) int { return a + b }\n")
        same = sig(b"package mathx\nfunc Add(a, b int) int { return b + a }\n")
        assert base != head
        assert base == same
