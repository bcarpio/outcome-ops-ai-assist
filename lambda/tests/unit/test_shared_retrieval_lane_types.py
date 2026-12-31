# Copyright 2025-2026 OutcomeOps
# SPDX-License-Identifier: Apache-2.0
"""Every code-map batch type lands in a retrieval lane (ADR-033).

process-batch-summary stores each summary with doc type
``f"{batch_type}-summary"`` and the two-lane retrieval in shared/retrieval.py
drops any vector whose ``type`` is in neither ``CODE_MAP_TYPES`` nor
``DOC_TYPES``. A backend that emits a batch type missing from both lanes
writes summaries nobody can retrieve. This test discovers batch types
statically (regex over the backend sources and the prompt-template keys, no
backend imports) so a new language or batch type fails here until it is
assigned a lane.
"""
from __future__ import annotations

import re
import sys
from pathlib import Path
from typing import Set

import pytest

_LAMBDA_ROOT = Path(__file__).resolve().parents[2]
if str(_LAMBDA_ROOT) not in sys.path:
    sys.path.insert(0, str(_LAMBDA_ROOT))

from shared import retrieval  # noqa: E402

_BACKENDS_DIR = _LAMBDA_ROOT / "process-repo-summary" / "backends"
_BATCH_SUMMARY_HANDLER = _LAMBDA_ROOT / "process-batch-summary" / "handler.py"

# "batch_type": "tests"  /  unit_type="tests"
_LITERAL_RE = re.compile(r'(?:"batch_type"\s*:\s*|unit_type\s*=\s*)"([a-z][a-z0-9-]*)"')
# C# MVC subunits: "Controllers": ("controllers", (".cs",)) -> csharp-controllers
_CSHARP_KIND_RE = re.compile(r'"[A-Za-z]+"\s*:\s*\(\s*"([a-z][a-z0-9-]*)"\s*,\s*\(')
# Top-level keys of the prompt_templates dict: 8-space indent, "key": f"...
_PROMPT_KEY_RE = re.compile(r'^        "([a-z][a-z0-9-]*)"\s*:\s*f?"', re.MULTILINE)


def _backend_batch_types() -> Set[str]:
    found: Set[str] = set()
    for path in sorted(_BACKENDS_DIR.glob("*.py")):
        src = path.read_text(encoding="utf-8")
        found.update(_LITERAL_RE.findall(src))
        if 'f"csharp-{kind}"' in src:
            block = src.split("MVC_SUBUNIT_FOLDERS", 1)[1].split("}", 1)[0]
            found.update(f"csharp-{k}" for k in _CSHARP_KIND_RE.findall(block))
    return found


def _prompt_template_batch_types() -> Set[str]:
    src = _BATCH_SUMMARY_HANDLER.read_text(encoding="utf-8")
    start = src.index("prompt_templates = {")
    end = src.index("base_prompt = prompt_templates.get(", start)
    return set(_PROMPT_KEY_RE.findall(src[start:end]))


def test_discovery_finds_batch_types():
    backend = _backend_batch_types()
    prompts = _prompt_template_batch_types()
    # Sanity: the regexes still match the source shapes they scan.
    assert {"handler-group", "tests", "hooks", "api-routes", "csharp-project",
            "csharp-controllers"} <= backend
    assert {"infrastructure", "docs", "frontend-types", "config"} <= prompts


@pytest.mark.parametrize(
    "batch_type",
    sorted(_backend_batch_types() | _prompt_template_batch_types()),
)
def test_every_batch_type_summary_has_a_lane(batch_type):
    doc_type = f"{batch_type}-summary"
    assert doc_type in retrieval.CODE_MAP_TYPES or doc_type in retrieval.DOC_TYPES, (
        f"{doc_type} is emitted by the code-map pipeline but is in neither "
        "CODE_MAP_TYPES nor DOC_TYPES, so retrieval drops it"
    )


def test_docs_summary_stays_in_docs_lane():
    assert "docs-summary" in retrieval.DOC_TYPES
    assert "docs-summary" not in retrieval.CODE_MAP_TYPES


def test_lanes_are_disjoint():
    assert not set(retrieval.CODE_MAP_TYPES) & set(retrieval.DOC_TYPES)


def test_lanes_have_no_duplicates():
    assert len(retrieval.CODE_MAP_TYPES) == len(set(retrieval.CODE_MAP_TYPES))
    assert len(retrieval.DOC_TYPES) == len(set(retrieval.DOC_TYPES))
