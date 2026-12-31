# Copyright 2025-2026 OutcomeOps
# SPDX-License-Identifier: Apache-2.0
"""
Breaking Changes check handler.

Detects schema, logic, and infrastructure changes, then queries the knowledge base
to find direct consumers with high confidence. Only shows dependencies with HIGH
confidence (handler name + queue/topic/invocation explicitly mentioned).
"""

import json
import logging
import os
from typing import Dict, List, Any, Literal, Mapping, Optional, Set, Tuple
from collections import defaultdict

import boto3
from botocore.exceptions import ClientError

from .bedrock_utils import UsageTracker

logger = logging.getLogger()
logger.setLevel(logging.INFO)

# AWS clients
lambda_client = boto3.client("lambda")

ChangeType = Literal["schema", "logic", "infra"]
ConfidenceLevel = Literal["HIGH", "MEDIUM", "LOW"]

# Code-map summary types the heuristic plane retrieves consumers from: the
# entry-point and infrastructure summaries every code-map backend writes, in
# every language (Python handler groups, TS/Java/Go source modules, C#
# projects, TS API routes, Terraform/CloudFormation, Kubernetes/Helm). All are
# lanes of shared.retrieval.CODE_MAP_TYPES (ADR-033), so they are indexed.
HEURISTIC_DOC_TYPES: Tuple[str, ...] = (
    "handler-group-summary",
    "source-module-summary",
    "csharp-project-summary",
    "api-routes-summary",
    "infrastructure-summary",
    "kubernetes-summary",
)

# Entry-point file stems that name a framework convention rather than the unit
# ("main", "index", "app"). The heuristic keys its KB query and its
# confidence match on the name, so a generic stem would collide across units
# and substring-match unrelated text; the parent directory names the unit.
_GENERIC_ENTRY_STEMS = frozenset({
    "main", "index", "app", "server", "handler", "program", "__main__",
    "lambda_function", "wsgi", "asgi", "manage", "lib", "route", "config",
})


class KbVectorResult:
    """Vector search result with metadata."""
    def __init__(self, score: float, text: str, source: str, doc_type: Optional[str] = None):
        self.score = score
        self.text = text
        self.source = source
        # query-kb raw results carry the vector ``type``; None for results
        # without one (filtering then falls back to the source label).
        self.doc_type = doc_type


class Dependency:
    """Detected dependency on a handler."""
    def __init__(self, handler_name: str, description: str, confidence: ConfidenceLevel, source: str):
        self.handler_name = handler_name
        self.description = description
        self.confidence = confidence
        self.source = source


def query_vector_search(
    lambda_name: str, query: str, top_k: int = 5,
    workspace_ids: Optional[List[str]] = None,
) -> List[KbVectorResult]:
    """
    Query knowledge base vector search directly to get full results with metadata.

    Args:
        lambda_name: query-kb Lambda name
        query: Search query
        top_k: Number of results to return
        workspace_ids: REQUIRED per-check retrieval scope. BREAKING_CHANGES is a
            "standards" check scoped to the repo's workspace(s) + is_global
            workspaces. An empty/None scope means resolution failed or the repo
            maps to no workspace; we fail CLOSED (return no results) rather than
            query unscoped -- see the security note below.

    Returns:
        List of KbVectorResult objects with score, text, and source metadata
    """
    # Scope is mandatory. query-kb treats a missing ``workspaceIds`` as "no
    # filter" and searches EVERY workspace, so an unscoped raw query would paste
    # other teams'/tenants' KB chunk text into the PR comment. If the caller
    # could not resolve a scope (None, or [] for an unmapped repo) we fail CLOSED
    # -- report no consumers rather than leak cross-workspace content. Never send
    # an unscoped query from here.
    if not workspace_ids:
        logger.warning(
            "BREAKING_CHANGES vector search skipped: no workspace scope resolved; "
            "failing closed (no consumers) to avoid an unscoped cross-workspace query."
        )
        return []

    # Invoke query-kb in RAW mode, scoped to the entry-point / infrastructure
    # code-map summaries (HEURISTIC_DOC_TYPES, every language) so that
    # docs/markdown/yaml cannot masquerade as consumers (name + "invoke" in a doc
    # is not a real dependency). The standalone vector-query Lambda was folded
    # into query-kb (S3 Vectors search runs in-process there); process-pr-check
    # already holds invoke on query-kb, so there is no separate function to grant.
    # hybrid=True opts this consumer-detection query into symbol-graph
    # augmentation (ADR-023 seam): query-kb fuses deterministic caller/importer
    # facts for the changed symbol on top of the RAG hits, so consumer
    # detection no longer depends on the rerank scoring a handler-group-summary
    # above drifting docs. Opt-in is per-check: only structural checks pay the
    # router + graph cost, keeping the rest of the PR-check fan-out RAG-only.
    payload: Dict[str, Any] = {
        "query": query,
        "topK": top_k,
        "raw": True,
        "docTypes": list(HEURISTIC_DOC_TYPES),
        "workspaceIds": workspace_ids,
        "hybrid": True,
    }

    try:
        response = lambda_client.invoke(
            FunctionName=lambda_name,
            Payload=json.dumps(payload)
        )

        # A Lambda-level failure (unhandled exception in query-kb) returns
        # FunctionError with the error payload in Payload. Surface its cause
        # instead of masking it as "Unknown error" in the envelope check below.
        if response.get("FunctionError"):
            raw = response["Payload"].read()
            detail = raw.decode("utf-8", "replace") if isinstance(raw, (bytes, bytearray)) else str(raw)
            raise RuntimeError(f"query-kb invocation error ({response['FunctionError']}): {detail[:500]}")

        response_payload = json.loads(response["Payload"].read())

        # query-kb returns an API-Gateway-style envelope: {statusCode, body}.
        if response_payload.get("statusCode") != 200:
            error_body = response_payload.get("body", "{}")
            if isinstance(error_body, str):
                error_body = json.loads(error_body)
            raise RuntimeError(
                f"query-kb raw search failed: {error_body.get('error', 'Unknown error')}"
            )

        body = response_payload.get("body", "{}")
        if isinstance(body, str):
            body = json.loads(body)

        # Raw mode returns {"results": [{source, text, score}, ...]}
        results = body.get("results", [])
        return [
            KbVectorResult(
                score=r.get("score", 0.0),
                text=r.get("text", ""),
                source=r.get("source", ""),
                doc_type=r.get("type"),
            )
            for r in results
        ]

    except ClientError as e:
        logger.error(f"Failed to query vector search: {e}")
        raise


def extract_handler_name(file_path: str, config: Any = None) -> str:
    """
    Extract the unit name the heuristic queries consumers for.

    Classification is by path only (``shared.source_files``), in any language.
    ``config`` is an optional ``ClassifierConfig``.

    Examples:
        lambda/hello/handler.py -> hello
        lambda/analyze-pr/handler.py -> analyze-pr
        cmd/orders/main.go -> orders
        src/main/java/com/acme/OrderController.java -> OrderController
        lambda/workspace-management/main.py -> workspace-management
        terraform/lambda.tf -> lambda
        charts/app/templates/deployment.yaml -> deployment
    """
    from shared.source_files import classify_file, entry_point_name, is_entry_point

    cf = classify_file(file_path, config)
    parts = [p for p in file_path.replace("\\", "/").split("/") if p]
    if is_entry_point(cf):
        name = entry_point_name(cf)
        # A framework-convention stem (main.py, index.ts, app.js) names no
        # unit; the enclosing directory does.
        if name.lower() in _GENERIC_ENTRY_STEMS and len(parts) >= 2:
            return parts[-2]
        return name

    # IaC (terraform/<name>.tf -> <name>), modules and everything else: the
    # file stem.
    basename = parts[-1] if parts else file_path
    return os.path.splitext(basename)[0] or basename or file_path


def detect_change_type(file_path: str, config: Any = None) -> ChangeType:
    """Detect change type from the file's classified kind and role.

    IaC in any tool (Terraform, CloudFormation, Kubernetes, Helm, Dockerfile)
    is ``infra``; an entry point in any language is ``logic``; otherwise a
    schema/model path is ``schema`` and any other module is ``logic``.
    """
    from shared.source_files import KIND_IAC, classify_file, is_entry_point

    cf = classify_file(file_path, config)
    if cf.kind == KIND_IAC:
        return "infra"

    if is_entry_point(cf):
        return "logic"

    # Schema changes: models/schemas by path, in any language.
    if "schema" in file_path.lower() or "model" in file_path.lower():
        return "schema"

    return "logic"  # Default


def filter_handler_summaries(results: List[KbVectorResult]) -> List[KbVectorResult]:
    """
    Filter KB results to the heuristic's entry-point summary types.

    A result that carries its vector type is kept when the type is one of
    ``HEURISTIC_DOC_TYPES`` (or the hybrid symbol-graph block). The source
    label is not used for typed results: query-kb labels handler-group and
    infrastructure summaries "Code map - <repo>", which a label filter would
    drop. Results without a type fall back to the label filter, which removes
    generic architectural descriptions (code-map, repo-overview).
    """
    filtered = []

    for result in results:
        doc_type = getattr(result, "doc_type", None)
        if doc_type:
            if doc_type in HEURISTIC_DOC_TYPES or doc_type == "symbol-graph":
                filtered.append(result)
            continue

        source_lower = result.source.lower()

        # Keep only entry-point summaries, filter out code-maps and repo overviews
        is_code_map = "code-map" in source_lower or "code map" in source_lower
        is_repo_overview = "repo-overview" in source_lower or "repo overview" in source_lower

        if not is_code_map and not is_repo_overview:
            filtered.append(result)

    return filtered


def calculate_confidence(handler_name: str, summary_text: str) -> ConfidenceLevel:
    """
    Calculate confidence level for a dependency.

    HIGH: Handler name + queue/topic explicitly mentioned
    MEDIUM: Generic "processes events from..."
    LOW: Vague architectural reference
    """
    lower_text = summary_text.lower()
    lower_handler = handler_name.lower()

    # High confidence: Handler name + specific queue/topic/source
    has_handler_name = lower_handler in lower_text
    has_queue = "queue" in lower_text or "sqs" in lower_text
    has_topic = "topic" in lower_text or "sns" in lower_text
    has_eventbridge = "eventbridge" in lower_text or "event bridge" in lower_text
    has_invoke = "invoke" in lower_text or "calls" in lower_text

    if has_handler_name and (has_queue or has_topic or has_eventbridge or has_invoke):
        return "HIGH"

    # Medium confidence: Generic dependency mention
    if has_handler_name and any(word in lower_text for word in ["depend", "process", "consume"]):
        return "MEDIUM"

    # Low confidence: Vague reference
    return "LOW"


def create_tailored_query(handler_name: str, change_type: ChangeType) -> str:
    """Create tailored query based on change type."""
    if change_type == "schema":
        return f"handlers that consume {handler_name} events or validate {handler_name} schema"
    elif change_type == "logic":
        return f"handlers that invoke or depend on {handler_name}"
    elif change_type == "infra":
        return f"services that depend on {handler_name} infrastructure"
    else:
        return f"handlers that depend on {handler_name}"


# Source-code extensions the symbol graph carries facts for (one per registered
# extractor language: Python, TypeScript, Java, C#, Go, ABAP). Plane 1 resolves
# symbols language-agnostically through the reader, so its file scope keys off the
# extension, never a repo-specific path.
_PLANE1_CODE_EXTENSIONS = (
    ".py", ".ts", ".tsx", ".java", ".cs", ".go", ".abap",
)

# Test-file markers excluded from plane 1 (a test's symbols rarely have
# consumers, and co-located tests have no test *directory*). Covers the common
# per-language conventions plus the ``/tests/`` and ``/test/`` directory forms.
_PLANE1_TEST_SUFFIXES = (
    "_test.go", "_test.py",
    ".test.ts", ".test.tsx", ".spec.ts", ".spec.tsx",
    "tests.cs", "test.cs",  # *Tests.cs / *Test.cs (compared lowercased)
)


def _is_plane1_test_file(path: str) -> bool:
    lf = path.lower()
    if "/tests/" in lf or "/test/" in lf or lf.startswith("test/") or lf.startswith("tests/"):
        return True
    if any(lf.endswith(s) for s in _PLANE1_TEST_SUFFIXES):
        return True
    basename = lf.rsplit("/", 1)[-1]
    if basename.startswith("test_") and basename.endswith(".py"):
        return True
    return False


def _plane1_file_scope(changed_files: List[str]) -> List[str]:
    """Plane-1 (symbol-graph) file scope: every changed source file of a
    symbol-graph language that is not a test -- regardless of repo layout.

    Unlike the heuristic's handler.py-only ``relevant_files``, plane 1 resolves
    real code symbols via the (language-agnostic) symbol-graph reader, so it must
    see every changed source module -- a ``shared/`` helper, a Go subpackage, a
    C# service, a TS util -- exactly the high-fan-out code whose change breaks the
    most consumers. The scope is therefore keyed on the source-code EXTENSION, not
    a ``lambda/*.py`` path: the platform is language- and repo-agnostic, and the
    earlier path-scoped version silently returned nothing for every non-Python,
    non-``lambda/`` repo (Go/C#/TS/Java), making plane 1 a no-op there. Terraform
    and docs carry no resolvable code symbol (heuristic / plane-2 territory) and
    are excluded by not being code extensions. (ADR-054 / ADR-055.)
    """
    return [
        f for f in changed_files
        if f.endswith(_PLANE1_CODE_EXTENSIONS) and not _is_plane1_test_file(f)
    ]


# PASS wording when no consumer was found. The heuristic is a low-confidence
# supplement and must never claim safety on its own (ADR-054): the plane-1
# wording below is used only when plane 1 actually read files.
_PASS_MESSAGE = "No dependencies found - safe to modify"
HEURISTIC_ONLY_PASS_MESSAGE = (
    "No consumers found by the low-confidence heuristic "
    "(no symbol-graph coverage for these files)"
)
_HEURISTIC_ONLY_DETAIL = (
    "No symbol-graph coverage: only the low-confidence heuristic ran, "
    "so this is not a safety verdict."
)
_SAFE_TO_MERGE_DETAIL = "Changes appear safe to merge."


# Reason vocabulary for changed files neither plane reads (ADR-064). The
# heuristic plane reads entry points and IaC; plane 1 reads every non-test
# module of a symbol-graph language. What is left is a module of a language
# with no symbol-graph extractor.
_REASON_NO_ENTRY_POINTS = "no entry points changed"
_REASON_NO_EXTRACTOR = "no symbol-graph extractor for {languages}"
# Plane 1 could not run (workspace scope unresolved): files only plane 1
# would have read are unread.
_REASON_GRAPH_UNAVAILABLE = "symbol graph unavailable"


def _uncovered_reason(cf: Any) -> str:
    """Reason a classified source/IaC file is read by neither plane."""
    from shared.source_files import display_language

    if cf.path.endswith(_PLANE1_CODE_EXTENSIONS):
        # A symbol-graph language excluded from plane 1 by its test markers.
        return _REASON_NO_ENTRY_POINTS
    return (
        f"{_REASON_NO_ENTRY_POINTS}; "
        f"{_REASON_NO_EXTRACTOR.format(languages=display_language(cf.language))}"
    )


def _unread_detail_lines(unread: Mapping[str, str]) -> List[str]:
    return [f"- `{path}`: not evaluated ({reason})" for path, reason in unread.items()]


def _not_evaluated_summary(unread: Mapping[str, str]) -> str:
    """One reason summary for a check that read no file, naming the
    languages that have no symbol-graph extractor."""
    from shared.source_files import classify_file, display_language

    no_extractor_langs = sorted({
        display_language(classify_file(path).language)
        for path, reason in unread.items()
        if "symbol-graph extractor" in reason
    })
    parts: List[str] = []
    if any(r.startswith(_REASON_NO_ENTRY_POINTS) for r in unread.values()):
        parts.append(_REASON_NO_ENTRY_POINTS)
    if no_extractor_langs:
        parts.append(_REASON_NO_EXTRACTOR.format(languages=", ".join(no_extractor_langs)))
    if any(r == _REASON_GRAPH_UNAVAILABLE for r in unread.values()):
        parts.append(_REASON_GRAPH_UNAVAILABLE)
    if any(r == "analysis failed" for r in unread.values()):
        parts.append("analysis failed")
    return "; ".join(parts) or _REASON_NO_ENTRY_POINTS


def _not_evaluated_result(
    check_type: str,
    unread: Mapping[str, str],
    findings: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """NOT_EVALUATED: triggered, but neither plane read any changed file."""
    return {
        "checkType": check_type,
        "status": "NOT_EVALUATED",
        "message": f"Not evaluated: {_not_evaluated_summary(unread)}",
        "details": _unread_detail_lines(unread),
        "findings": list(findings or []),
        "usage": UsageTracker(),
    }


def _block_base_lines(block: Any) -> List[int]:
    """BASE-side lines whose enclosing symbol a change block touches.

    A block with removed BASE lines changes the symbol(s) enclosing those
    lines. A pure insertion carries no removed line, only the BASE line just
    before it (``insert_after_base_line``); it is handled by the caller,
    because it needs both neighbouring lines to agree.
    """
    return sorted({int(x) for x in (getattr(block, "removed_base_lines", None) or ())})


def symbol_graph_consumers(
    workspace_ids: List[str],
    repo: str,
    changed_blocks_by_file: Dict[str, List[Any]],
    *,
    first_added_by_file: Optional[Dict[str, int]] = None,
    reader: Any = None,
    head_texts: Optional[Mapping[str, str]] = None,
) -> Tuple[List[Dict[str, Any]], List[str]]:
    """Plane 1 (ADR-054): real code-symbol consumers of the changed symbols.

    Resolves the symbols the PR actually changed and returns their callers +
    importers from the symbol graph -- precise, and cross-repo because the
    graph spans ingested repos. This replaces the retired prose-similarity
    heuristic for the code-symbol plane.

    The symbol graph reflects the BASE (default) branch, so symbols are
    resolved on BASE-side line numbers, never on HEAD added-line numbers
    (a HEAD line below any insertion points at an unrelated BASE symbol).
    Per change block (duck-typed ``shared.pr_diff.ChangeBlock``):

    - ``removed_base_lines`` non-empty: each removed BASE line is resolved;
      every symbol found is changed.
    - pure insertion (``insert_after_base_line`` = L >= 1): ``symbol_at_line``
      is start-line only and returns the PREVIOUS function for a line between
      two functions, so the block changes a symbol only when BOTH L and L + 1
      resolve to the SAME symbol (insertion inside its body). L == 0 (top of
      file) or a side that does not resolve means no symbol is changed.
      The graph has no end lines, so after the LAST symbol of a file (or in
      the gap after a function's closing line) both sides resolve to that
      symbol even when the insertion is a new sibling. New-definition rule:
      when the inserted HEAD lines start a definition of a DIFFERENT symbol
      (per the head parse, see ``_defines_new_sibling``) the block is a new
      sibling and changes nothing. Without head text or a head parse the
      block is still treated as a body edit (fail toward reporting).

    Args:
        workspace_ids: candidate scope (the repo's workspace + is_global ones);
            a changed symbol resolves in exactly one, we take the first hit.
        repo: bare repo name of the changed files (symbol-graph key --
            see reference_app_vs_repo_naming: BARE repo, not the full slug).
        changed_blocks_by_file: {repo_relative_path: [ChangeBlock, ...]}.
        first_added_by_file: {repo_relative_path: first added HEAD line};
            the anchor fallback for a block without its own ``head_anchor``
            (e.g. a deletion-only block).
        head_texts: {repo_relative_path: decoded head content}; lets a pure
            insertion be recognised as a new sibling definition. A file
            absent from it keeps the body-edit behaviour.

    Returns:
        ``(consumers, undetermined_files)``.
        ``consumers`` -- one dict per distinct caller/importer in ANOTHER repo:
        ``{changed_file, changed_line, changed_symbol_id, relation,
        consumer_repo, consumer_file, consumer_line, truncated,
        base_signature}``. ``base_signature`` is the graph's ``defines`` row
        signature for the changed symbol in this repo + file (the
        ``CallSite.signature`` dict), or None when the row has none
        (pre-signature row, non-callable) or the file holds more than one
        distinct definition of the id (overloads): the caller must then
        fail closed rather than compare.
        ``changed_line`` is the HEAD anchor of the first block that resolved
        the symbol (``block.head_anchor``, else the file's first added line),
        or None when the file has no added line to anchor on. Callers MUST
        NOT emit a line-anchored finding for None (ADR-031: never guess).
        ``undetermined_files`` -- files whose consumers could NOT be determined
        because the graph was unavailable or errored. Per ADR-054 the caller
        MUST fail closed on these (manual-review WARN), never report "safe".

    Same-repo callers and importers are never consumers: code in the same
    repo ships in the same deploy, so no contract between deployables can
    break and the repo's own tests cover it. Only consumers in another repo
    are returned.

    Consumers in ANOTHER repo that itself defines the changed symbol id are
    dropped: symbol ids are not repo-qualified, so a repo carrying its own
    copy at the same path has caller edges to "the same" id while calling
    only its own copy.

    ``reader`` is injectable for tests; in production it defaults to the shared
    ``symbol_graph_reader`` module.
    """
    if reader is None:
        from shared import symbol_graph_reader as reader

    first_added_by_file = first_added_by_file or {}
    head_texts = head_texts or {}
    consumers: List[Dict[str, Any]] = []
    undetermined: List[str] = []
    seen = set()
    # sid -> its defines sites across every scope workspace. Cached for the
    # run: the same shared symbol is often changed from several files.
    definition_sites: Dict[str, List[Any]] = {}

    def _definition_sites(sid: str) -> List[Any]:
        if sid not in definition_sites:
            sites: List[Any] = []
            for ws in workspace_ids:
                sites.extend(reader.definitions(ws, sid).sites)
            definition_sites[sid] = sites
        return definition_sites[sid]

    def _defining_repos(sid: str) -> Set[str]:
        return {site.repo for site in _definition_sites(sid)}

    def _base_signature(sid: str, file_path: str) -> Optional[dict]:
        """The changed file's own defines-row signature for ``sid``, or None
        when absent or ambiguous (several distinct definitions)."""
        sigs = [
            getattr(site, "signature", None)
            for site in _definition_sites(sid)
            if site.repo == repo and site.file_path == file_path
        ]
        distinct = {json.dumps(sig, sort_keys=True) for sig in sigs}
        if len(distinct) != 1:
            return None
        return sigs[0]

    for file_path, blocks in changed_blocks_by_file.items():
        try:
            line_cache: Dict[int, Optional[Tuple[str, str]]] = {}
            # One defines read per (workspace, file), loaded on first use:
            # symbol_at_line re-reads the repo's whole defines partition per
            # line, which made a large PR take minutes.
            file_indexes: Dict[str, Any] = {}

            def _index(ws: str) -> Any:
                if ws not in file_indexes:
                    file_indexes[ws] = reader.file_symbol_index(ws, repo, file_path)
                return file_indexes[ws]

            def _resolve(line: int) -> Optional[Tuple[str, str]]:
                # A symbol lives in one workspace; take the first scope that
                # resolves it.
                if line not in line_cache:
                    hit = None
                    for ws in workspace_ids:
                        enc = _index(ws).at(line)
                        if enc and enc.target_symbol_id:
                            hit = (enc.target_symbol_id, ws)
                            break
                    line_cache[line] = hit
                return line_cache[line]

            # Head-side defines, parsed once per file and only when a pure
            # insertion needs them (None = no head text or no parse).
            head_defs_cache: List[Optional[List[Any]]] = []

            def _head_defs() -> Optional[List[Any]]:
                if not head_defs_cache:
                    head_defs_cache.append(_head_defines(
                        file_path, head_texts.get(file_path)))
                return head_defs_cache[0]

            # 1. Resolve the enclosing symbols the PR actually changed, on
            #    BASE-side lines.
            resolved: Dict[str, str] = {}  # target_symbol_id -> workspace_id
            resolved_line: Dict[str, Optional[int]] = {}  # sid -> HEAD anchor
            for block in blocks or ():
                head_anchor = getattr(block, "head_anchor", None)
                anchor = (
                    head_anchor if head_anchor is not None
                    else first_added_by_file.get(file_path)
                )

                hits: List[Tuple[str, str]] = []
                removed = _block_base_lines(block)
                if removed:
                    for line in removed:
                        hit = _resolve(line)
                        if hit:
                            hits.append(hit)
                else:
                    after = getattr(block, "insert_after_base_line", None)
                    if isinstance(after, int) and not isinstance(after, bool) and after >= 1:
                        before_hit = _resolve(after)
                        after_hit = _resolve(after + 1)
                        if before_hit and after_hit and before_hit[0] == after_hit[0]:
                            if _defines_new_sibling(
                                block, before_hit[0],
                                head_texts.get(file_path), _head_defs,
                            ):
                                logger.info(
                                    f"[breaking_changes] insertion after base line "
                                    f"{after} of {file_path} defines a new symbol; "
                                    f"not a change to {before_hit[0]}."
                                )
                            else:
                                hits.append(before_hit)

                for sid, ws in hits:
                    if sid not in resolved:
                        resolved[sid] = ws
                    # Keep the first non-None anchor seen for this symbol.
                    if resolved_line.get(sid) is None:
                        resolved_line[sid] = anchor

            # No resolvable symbol (comment/whitespace change, an insertion
            # between functions, or a graph gap such as a decorated fn) is NOT
            # "undetermined" -- the graph was reachable, there is simply no
            # code-symbol signal for this file.
            if not resolved:
                continue

            # 2. Callers + importers of each changed symbol are its consumers.
            #    A cross-workspace consumer's edges live in ITS OWN workspace
            #    partition (the target GSI is keyed {consumer_ws}#{sid}), so query
            #    EVERY workspace in scope, not just the symbol's defining one
            #    (ADR-056 cross-workspace consumer detection). Resolution already
            #    consent-gated which bindings exist, so a workspace with no such
            #    edge simply returns nothing -- no false consumers.
            for sid in resolved:
                for relation, query in (
                    ("caller", reader.callers),
                    ("importer", reader.importers),
                ):
                    for ws in workspace_ids:
                        result = query(ws, sid)
                        for site in result.sites:
                            # Same repo (including the changed file itself):
                            # deploys together, so not a cross-repo consumer.
                            if site.repo == repo:
                                continue
                            # Exclude test-file consumers: a test using the symbol
                            # is expected-to-break, not a production-impact signal.
                            if _is_plane1_test_file(site.file_path):
                                continue
                            # Exclude another repo that defines its own copy of
                            # this (non repo-qualified) symbol id: it calls its
                            # own definition, not the one this PR changed.
                            if site.repo in _defining_repos(sid):
                                continue
                            key = (
                                relation, site.repo, site.file_path,
                                site.line, sid,
                            )
                            if key in seen:
                                continue
                            seen.add(key)
                            consumers.append({
                                "changed_file": file_path,
                                "changed_line": resolved_line.get(sid),
                                "changed_symbol_id": sid,
                                "relation": relation,
                                "consumer_repo": site.repo,
                                "consumer_file": site.file_path,
                                "consumer_line": site.line,
                                "truncated": not result.complete,
                                "base_signature": _base_signature(sid, file_path),
                            })

        except reader.SymbolGraphUnavailable:
            # Fail closed: graph unreachable -> we do not know the consumers.
            logger.warning(
                f"[breaking_changes] symbol graph unavailable for {file_path}; "
                f"failing closed (manual review)."
            )
            undetermined.append(file_path)
        except Exception as e:  # noqa: BLE001 -- any reader error fails closed
            logger.warning(
                f"[breaking_changes] symbol-graph consumer lookup failed for "
                f"{file_path}: {e}; failing closed (manual review)."
            )
            undetermined.append(file_path)

    # A file that calls the symbol always imports it too, so its importer
    # edge says nothing the caller edge does not: report it once, as the
    # caller. An importer with no call site in that file (re-export, passed
    # as a value) stays.
    calling_files = {
        (c["changed_symbol_id"], c["consumer_repo"], c["consumer_file"])
        for c in consumers if c["relation"] == "caller"
    }
    consumers = [
        c for c in consumers
        if c["relation"] != "importer"
        or (c["changed_symbol_id"], c["consumer_repo"], c["consumer_file"])
        not in calling_files
    ]

    return consumers, undetermined


# Contract-change kinds for a changed symbol with cross-repo consumers
# (ADR-054 plane 1). "removed" and "signature" break the contract; "body"
# changes behaviour only; "unknown" could not be compared and fails closed.
ContractChange = Literal["removed", "signature", "body", "unknown"]

_SignatureKey = Tuple[Tuple[Tuple[str, Optional[str]], ...], Optional[str]]


def _signature_key(signature: Any) -> Optional[_SignatureKey]:
    """Normalize a signature to ``((name, type), ...), returns)``.

    Accepts the graph's ``CallSite.signature`` dict
    (``{"params": [{"name", "type"?}], "returns"?}``) or the extractor's
    ``Signature`` dataclass (``params`` of ``Param(name, type)``,
    ``returns``). Empty type/return strings normalize to None, matching how
    the writer omits them. None or an unrecognised shape returns None.
    """
    if signature is None:
        return None
    if isinstance(signature, dict):
        raw_params = signature.get("params")
        returns = signature.get("returns")
        if not isinstance(raw_params, (list, tuple)):
            return None
        params = []
        for p in raw_params:
            if not isinstance(p, dict) or "name" not in p:
                return None
            params.append((str(p["name"]), p.get("type") or None))
    else:
        raw_params = getattr(signature, "params", None)
        if raw_params is None:
            return None
        returns = getattr(signature, "returns", None)
        params = [
            (str(p.name), getattr(p, "type", None) or None) for p in raw_params
        ]
    return tuple(params), (returns or None)


def _classify_contract_change(
    symbol_id: str,
    base_signature: Optional[dict],
    head_signatures: Optional[Mapping[str, Any]],
) -> ContractChange:
    """Classify how a changed symbol's contract moved between base and head.

    Pure: no reader, no I/O, so every branch is unit-testable.

    Args:
        symbol_id: the changed symbol's graph id.
        base_signature: the graph's defines-row signature at base
            (``CallSite.signature`` dict), or None when unknown.
        head_signatures: symbol id -> head signature (``Signature`` or the
            graph dict shape, None when the extractor captured none) for
            every symbol the head file defines; None when the head file
            could not be parsed (no head text, no extractor for the
            language, extractor error).

    Returns:
        ``"removed"`` when the head file defines no such symbol (deleted or
        renamed); ``"signature"`` when both signatures are known and differ
        (param names + types in order, or the return type); ``"body"`` when
        both are known and equal; ``"unknown"`` otherwise. Never guesses.
    """
    if head_signatures is None:
        return "unknown"
    if symbol_id not in head_signatures:
        return "removed"
    base_key = _signature_key(base_signature)
    head_key = _signature_key(head_signatures[symbol_id])
    if base_key is None or head_key is None:
        return "unknown"
    return "body" if base_key == head_key else "signature"


def _head_defines(
    file_path: str, head_text: Optional[str],
) -> Optional[List[Any]]:
    """Every ``defines`` fact of the head file, in extractor order.

    Runs the symbol-graph extractor (bundled into this Lambda as the
    ``extractor`` package) on the head text, so ids and lines match the
    graph's. Returns None ("no head parse") when there is no head text, the
    extractor is missing, the language has no extractor, the path is one the
    graph never extracts, or the extractor raises.
    """
    if head_text is None:
        return None
    try:
        import extractor  # bundled at the Lambda zip root; lazy so a
        # missing package fails this compare closed, not the module import.

        language = extractor.language_for_path(file_path)
        if language is None or extractor.get_extractor(language) is None:
            logger.info(
                f"[breaking_changes] no extractor for {file_path}; "
                f"signature compare unavailable."
            )
            return None
        if extractor.is_excluded_path(file_path):
            return None
        # No size cap: the file is already in the PR; skipping it would
        # read as "symbol removed" instead of "unknown".
        config = extractor.SymbolGraphFilter(max_file_bytes=0)
        return [
            fact for fact in extractor.extract_facts_from_bytes(
                file_path, language, head_text.encode("utf-8"), config=config,
            )
            if fact.kind == "defines"
        ]
    except Exception as e:  # noqa: BLE001 -- ImportError, parse errors: fail closed
        logger.warning(
            f"[breaking_changes] head signature extraction failed for "
            f"{file_path}: {e}; failing closed (manual review)."
        )
        return None


def _head_signatures(
    file_path: str, head_text: Optional[str],
) -> Optional[Dict[str, Any]]:
    """Symbol id -> head signature for every ``defines`` fact in the head file.

    Returns None, meaning "cannot compare" (fail closed), whenever
    ``_head_defines`` has no head parse. A symbol defined more than once
    with differing signatures maps to None.
    """
    defines = _head_defines(file_path, head_text)
    if defines is None:
        return None
    signatures: Dict[str, Any] = {}
    for fact in defines:
        sid = fact.target_symbol_id
        if sid in signatures and (
            _signature_key(signatures[sid]) != _signature_key(fact.signature)
        ):
            signatures[sid] = None  # overloads: ambiguous, fail closed
        elif sid not in signatures:
            signatures[sid] = fact.signature
    return signatures


# Comment / decorator / annotation markers. A HEAD line in an inserted span
# that starts with one of these documents or decorates the definition below
# it rather than extending the previous symbol's body.
_LEAD_IN_PREFIXES: Tuple[str, ...] = ("//", "/*", "*", "#", "@", "[")
_BRACKET_ONLY_CHARS = frozenset("{}()[];,")


def _is_lead_in_line(text: str) -> bool:
    """True for a line that cannot be a statement of the previous symbol:
    blank, brackets/terminators only (a closing ``}`` diff alignment may
    attribute to the insertion), or a comment/decorator/annotation."""
    stripped = text.strip()
    if not stripped or set(stripped) <= _BRACKET_ONLY_CHARS:
        return True
    return stripped.startswith(_LEAD_IN_PREFIXES)


def _defines_new_sibling(
    block: Any,
    enclosing_sid: str,
    head_text: Optional[str],
    head_defines: Any,
) -> bool:
    """New-definition rule (ADR-054 plane 1) for a pure insertion.

    True when the inserted HEAD span (``block.head_anchor`` ..
    ``block.head_last_added``) contains the start line of a head ``defines``
    fact for a symbol other than ``enclosing_sid``, and every inserted line
    before that start is a lead-in (blank, bracket-only, comment, decorator).
    Extractors emit only top-level and member definitions, never a function
    nested in a body, so such a start is a sibling of the enclosing symbol.

    ``head_defines`` is a zero-argument callable returning the head defines
    facts (or None), so the head file is parsed only when this rule runs.
    Returns False (keep reporting the enclosing symbol) when the span, the
    head text or the head parse is unavailable, or when a statement precedes
    the new definition in the same run (it may extend the enclosing body).
    """
    first = getattr(block, "head_anchor", None)
    last = getattr(block, "head_last_added", None)
    if not isinstance(first, int) or not isinstance(last, int) or last < first:
        return False
    if head_text is None:
        return False
    defines = head_defines()
    if not defines:
        return False
    starts = sorted(
        int(f.line) for f in defines
        if first <= int(f.line) <= last and f.target_symbol_id != enclosing_sid
    )
    if not starts:
        return False
    head_lines = head_text.splitlines()
    return all(_is_lead_in_line(line) for line in head_lines[first - 1:starts[0] - 1])


# Detail/finding wording per contract-breaking change kind.
_CONTRACT_CHANGE_TEXT: Dict[str, str] = {
    "removed": "was removed or renamed",
    "signature": "changed signature",
}


# Plane-2 PASS wording removed from ``details`` whenever plane 1 lists a
# consumer (any change kind) or fails closed, so details that name a consumer
# never also say "no consumers" or "safe to merge" (ADR-054).
_PLANE2_PASS_LINES = frozenset({
    "No direct consumers detected in knowledge base.",
    "These may be new handlers, internal-only, or not yet documented.",
    "Changes appear safe to merge.",
})


def check_breaking_changes(
    check_type: str,
    pr_number: int,
    repository: str,
    changed_files: List[str],
    query_kb_lambda_name: str,
    *,
    anchors: Optional[Dict[str, List[int]]] = None,
    change_blocks: Optional[Dict[str, List[Any]]] = None,
    head_texts: Optional[Dict[str, str]] = None,
    provider: str = "github",
    connection_id: str | None = None,
    ado_org: str | None = None,
    ado_project: str | None = None,
    ado_repo: str | None = None,
    reader: Any = None,
    classifier_config: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """
    Breaking Changes check handler.

    Detects schema, logic, and infrastructure changes, then queries the knowledge base
    to find direct consumers with high confidence. Only shows dependencies with HIGH
    confidence (handler name + queue/topic/invocation explicitly mentioned).

    Filters out generic architectural descriptions and focuses on handler-group summaries.

    Provider-aware: BREAKING_CHANGES is provider-agnostic — it works
    entirely off ``changed_files`` (already normalized in the CheckJob)
    and KB queries (already indexed for both GitHub and Azure DevOps
    per the ADO Repos plan ). The ADO-specific kwargs
    (``connection_id``, ``ado_org``, ``ado_project``, ``ado_repo``)
    are accepted for parity with sibling handlers but not used.

    ``anchors`` maps repo-relative file path -> the full list of 1-based
    added RIGHT-side lines in the PR diff. When supplied, each distinct
    high-confidence breaking change on a changed file whose path is in
    ``anchors`` is emitted as a line-anchored inline Finding
    (shared.pr_findings). The plane-1 symbol path anchors each finding on
    the HEAD anchor of the change block that resolved the symbol; the heuristic path
    (no per-symbol line) anchors on the file's first added line and emits
    at most one finding per (file, handler) so co-located findings are not
    fanned out. Files absent from ``anchors`` (pure deletions, or when
    anchor computation failed and ``anchors`` is {}/None) are not anchored
    and stay in the ``details`` summary only.

    ``change_blocks`` maps repo-relative file path -> the list of
    ``shared.pr_diff.ChangeBlock`` runs for that file (BASE-side removed
    lines, pure-insertion position, HEAD anchor). Plane 1 resolves changed
    symbols on BASE lines from these blocks because the symbol graph reflects
    the base branch. ``None`` means the diff could not be parsed: every
    plane-1 file is then reported as undetermined (manual review), never
    silently skipped (ADR-054 fail closed).

    ``head_texts`` maps repo-relative file path -> decoded head content.
    Plane 1 re-parses it with the symbol-graph extractor to compare each
    changed symbol's head signature with the graph's base one. A file
    absent from it (deleted, binary, or the diff failed) cannot be compared
    and fails closed to manual review.

    Plane 1 verdict (ADR-054): only consumers in ANOTHER repo count (same
    repo deploys together). A removed symbol or changed signature with such
    consumers WARNs with line-anchored findings; a symbol whose signature
    cannot be compared WARNs for manual review; a body-only change lists the
    consumers in ``details`` without changing the status.

    Scope is split by plane (ADR-054/ADR-055). The heuristic path's
    ``relevant_files`` are the changed entry points (any language) and IaC
    files (any tool), classified by path with ``shared.source_files``
    (``classifier_config`` is ``ClassifierConfig.to_dict()`` from the check
    job; None means defaults). The plane-1 symbol-graph path scans ALL changed non-test
    Python under ``lambda/`` -- crucially ``shared/*.py`` and non-handler
    modules -- so a change to a high-fan-out shared symbol surfaces its real
    cross-file consumers; a PR touching only ``shared/*.py`` still runs plane 1
    instead of short-circuiting to PASS. ``reader`` is injectable for tests;
    production leaves it ``None`` and plane 1 imports ``symbol_graph_reader``.

    Coverage accounting (ADR-064): a changed source or IaC file neither plane
    reads (a module in a language with no symbol-graph extractor, or an
    entry point whose KB query failed) is listed in ``details`` as not
    evaluated and the message carries a code-computed "(n of m changed files
    evaluated)" clause. When no file was read the status is NOT_EVALUATED,
    never PASS: the heuristic alone must not produce a "safe" verdict over
    files it did not read (ADR-054).
    """
    logger.info(
        f"Running breaking changes check for PR #{pr_number} "
        f"(provider={provider})"
    )

    from shared.source_files import (
        KIND_IAC, ClassifierConfig, classify_files, is_entry_point, is_evaluable,
    )

    cfg = ClassifierConfig.from_dict(classifier_config)
    classified = classify_files(changed_files, cfg)

    # Heuristic scope (entry-point-to-entry-point runtime topology via KB
    # entry-point / infrastructure summaries): changed entry points in any
    # language plus IaC in any tool. This path is entry-point-named by
    # construction, so plane-1 widening must NOT leak into it.
    relevant_files = [
        cf.path for cf in classified if is_entry_point(cf) or cf.kind == KIND_IAC
    ]

    # Plane-1 scope (symbol graph): all changed non-test Python under lambda/,
    # built independently of the heuristic so shared/*.py and non-handler
    # modules are covered (ADR-054/ADR-055). A PR that touches ONLY shared/ has
    # an empty heuristic scope but a non-empty plane-1 scope -- the guard below
    # must not short-circuit it to PASS.
    plane1_files = _plane1_file_scope(changed_files)

    # Changed source/IaC files neither plane reads: kept for the coverage
    # clause and the per-file "not evaluated" details (ADR-064, ADR-032).
    covered = set(relevant_files) | set(plane1_files)
    unread: Dict[str, str] = {}
    for cf in classified:
        if is_evaluable(cf) and cf.path not in covered and cf.path not in unread:
            unread[cf.path] = _uncovered_reason(cf)
    triggered = list(dict.fromkeys(
        [cf.path for cf in classified if is_evaluable(cf)] + relevant_files + plane1_files
    ))

    if not relevant_files and not plane1_files:
        if unread:
            logger.info(
                f"[breaking-changes] Not evaluated for PR #{pr_number}: "
                f"{len(unread)} changed file(s) outside both planes"
            )
            return _not_evaluated_result(check_type, unread)
        return {
            "checkType": check_type,
            "status": "PASS",
            "message": "No schema, logic, or infrastructure changes detected",
            "details": [],
            # No line-anchored findings: BREAKING_CHANGES works off file paths
            # and KB summaries only -- it never sees the PR diff, so there is no
            # RIGHT-side line to anchor to. Per shared.pr_findings / ADR-031 we
            # return [] rather than guess a line; the summary carries the result.
            "findings": [],
            "usage": UsageTracker()
        }

    # Resolve per-check retrieval scope. BREAKING_CHANGES is a
    # "standards" check: walks the repo's workspace(s) + all
    # is_global workspaces. If scope cannot be resolved we fail CLOSED --
    # query_vector_search skips the query and reports no consumers rather
    # than issue an unscoped (cross-workspace) search. Never workspace-blind.
    scope_workspace_ids: Optional[List[str]] = None
    try:
        from shared.pr_check_scope import resolve_pr_check_workspace_scope
        scope_workspace_ids = resolve_pr_check_workspace_scope(
            check_type=check_type, repo_name=repository, provider=provider,
        )
    except Exception as scope_exc:
        logger.warning(
            f"Could not resolve workspace scope for BREAKING_CHANGES: "
            f"{scope_exc}. Failing closed -- consumer detection skipped."
        )

    # Plane 1 runs only with a resolved scope. Without one, files only plane 1
    # would read are unread, never silently counted as covered (ADR-054).
    plane1_ran = bool(scope_workspace_ids and plane1_files)
    if not plane1_ran:
        heuristic_set = set(relevant_files)
        for f in plane1_files:
            if f not in heuristic_set and f not in unread:
                unread[f] = _REASON_GRAPH_UNAVAILABLE

    # Group files by handler and change type
    changes_by_handler: Dict[str, Dict[str, Any]] = defaultdict(
        lambda: {"files": [], "change_types": set()}
    )

    for file in relevant_files:
        handler_name = extract_handler_name(file, cfg)
        change_type = detect_change_type(file, cfg)

        changes_by_handler[handler_name]["files"].append(file)
        changes_by_handler[handler_name]["change_types"].add(change_type)

    logger.info(f"Checking dependencies for {len(changes_by_handler)} handlers")

    # Query knowledge base for dependencies with tailored queries
    high_confidence_dependencies: List[Dependency] = []

    for handler_name, change_data in changes_by_handler.items():
        change_types: Set[ChangeType] = change_data["change_types"]

        # Skip infra-only changes (just note them later)
        if len(change_types) == 1 and "infra" in change_types:
            logger.info(f"Skipping KB query for {handler_name} (infra-only change)")
            continue

        # Determine primary change type (schema takes precedence over logic)
        primary_change_type: ChangeType = "schema" if "schema" in change_types else "logic"
        query = create_tailored_query(handler_name, primary_change_type)

        try:
            logger.info(f"Querying KB for {handler_name} ({primary_change_type} change): {query}")
            raw_results = query_vector_search(
                query_kb_lambda_name, query, top_k=5,
                workspace_ids=scope_workspace_ids,
            )

            # Filter to the heuristic's entry-point summary types only
            filtered_results = filter_handler_summaries(raw_results)

            logger.info(
                f"Filtered {len(raw_results)} -> {len(filtered_results)} results for {handler_name}"
            )

            # Calculate confidence and collect HIGH confidence dependencies
            for result in filtered_results:
                confidence = calculate_confidence(handler_name, result.text)

                if confidence == "HIGH":
                    high_confidence_dependencies.append(
                        Dependency(
                            handler_name=handler_name,
                            description=result.text,
                            confidence=confidence,
                            source=result.source
                        )
                    )
                    logger.info(f"HIGH confidence dependency found: {result.source}")

        except Exception as e:
            logger.error(f"Error querying dependencies for {handler_name}: {e}")
            # A failed query read nothing for this unit. Plane 1 still reads
            # its symbol-graph files; any other file is unread, so the failure
            # can never leave a PASS over it on its own (ADR-054).
            for failed in change_data["files"]:
                if (not plane1_ran or failed not in plane1_files) and failed not in unread:
                    unread[failed] = "analysis failed"

    # Build response based on findings
    details = []

    if high_confidence_dependencies:
        status = "WARN"
        message = f"{len(high_confidence_dependencies)} direct consumer(s) detected"

        details.append("**Direct consumers identified:**")
        details.append("")

        # Group by handler
        deps_by_handler: Dict[str, List[Dependency]] = defaultdict(list)
        for dep in high_confidence_dependencies:
            deps_by_handler[dep.handler_name].append(dep)

        for handler_name, deps in deps_by_handler.items():
            details.append(f"**{handler_name}:**")
            for dep in deps:
                details.append(f"- **{dep.source}**")
                # Truncate description to first 200 chars
                desc_preview = dep.description[:200] + "..." if len(dep.description) > 200 else dep.description
                details.append(f"  {desc_preview}")
            details.append("")

        details.append("**Action Required:**")
        details.append("- Review the consumers listed above")
        details.append("- Test with actual consumers if possible")
        details.append("- Consider backward compatibility")
        details.append("- Update integration tests")

    else:
        # No HIGH confidence dependencies found
        status = "PASS"
        message = _PASS_MESSAGE

        # Collect all unique change types
        all_change_types = set()
        for change_data in changes_by_handler.values():
            all_change_types.update(change_data["change_types"])

        change_types_list = ", ".join(sorted(all_change_types))

        if relevant_files:
            details.append(f"Modified {len(relevant_files)} file(s): {change_types_list} changes")
            details.append("")
            details.append("No direct consumers detected in knowledge base.")
            details.append("These may be new handlers, internal-only, or not yet documented.")
            details.append(_SAFE_TO_MERGE_DETAIL)
        else:
            # Plane-1-only PR (e.g. shared/*.py): the handler heuristic has
            # nothing to say; the symbol-graph section below carries the result.
            details.append(
                f"Scanned {len(plane1_files)} code module(s) for symbol-graph consumers."
            )

    # Line-anchored findings for inline PR comments (shared.pr_findings).
    # Each HIGH-confidence dependency is a distinct breaking change attributed
    # to a changed handler. The caller now supplies `anchors` (repo-relative
    # file path -> 1-based first added RIGHT-side line), so we anchor each
    # distinct breaking change to the changed file(s) of its handler that
    # appear in the diff. Per ADR-031 we NEVER guess a line: a flagged file
    # absent from `anchors` (pure deletion, or anchors is {}/None because
    # anchor computation failed) gets no Finding and stays in the `details`
    # summary above. BREAKING_CHANGES verdicts are PASS/WARN only -- no FAIL --
    # so severity is always "warning". enclosing_symbol stays None (ADR-031:
    # never guessed).
    from shared.pr_findings import Finding

    findings: List[Dict[str, Any]] = []
    if anchors:
        # Group the flagged breaking changes by handler (same grouping the
        # summary uses), then map each handler back to its changed files.
        deps_for_findings: Dict[str, List[Dependency]] = defaultdict(list)
        for dep in high_confidence_dependencies:
            deps_for_findings[dep.handler_name].append(dep)

        for handler_name, deps in deps_for_findings.items():
            handler_files = changes_by_handler[handler_name]["files"]
            # Only files that are in the PR diff with a resolvable added line
            # can be anchored; others stay in the summary.
            anchorable_files = [f for f in handler_files if f in anchors]
            # The heuristic has no per-symbol line, so every consumer of a
            # handler would anchor to the same first-added line. Emit ONE
            # finding per (file, handler) that enumerates the named consumers
            # (ADR-032: name them, never an aggregate count) rather than
            # fanning N identical-line findings.
            consumer_names = sorted({dep.source for dep in deps})
            consumers_phrase = ", ".join(f"'{c}'" for c in consumer_names)
            for path in anchorable_files:
                finding_message = (
                    f"Potential breaking change in '{handler_name}': direct "
                    f"consumer(s) {consumers_phrase} depend on this and may be "
                    f"affected."
                )
                findings.append(
                    Finding(
                        path=path,
                        line=anchors[path][0],
                        side="RIGHT",
                        severity="warning",
                        message=finding_message,
                        enclosing_symbol=None,
                    ).model_dump()
                )

    # Plane 1 (ADR-054): precise code-symbol consumers via the symbol graph.
    # Additive to the summary heuristic above (that heuristic is retired in a
    # later chunk): plane 1 can upgrade PASS -> WARN but never the reverse.
    # Changed symbols are resolved on BASE-side lines from `change_blocks`
    # (the graph reflects the base branch); each finding anchors on a HEAD
    # line from the block or the file's first added line, and a consumer with
    # no anchor stays in the details only (ADR-031: never guess a line). Only
    # consumers in another repo count, and only a removed symbol or changed
    # signature WARNs; a body-only change is listed without a warning. Fail
    # CLOSED: a file whose consumers cannot be determined (graph error, or no
    # parsed diff blocks at all), or a symbol whose signature cannot be
    # compared, becomes a manual-review WARN, never a silent "safe".
    if scope_workspace_ids and plane1_files:
        # Symbol graph keys on the BARE repo name (reference_app_vs_repo_naming),
        # not the owner/repo (or org/project/repo) slug.
        bare_repo = repository.split("/")[-1]
        if change_blocks is None:
            logger.warning(
                f"[breaking_changes] no parsed diff blocks for PR #{pr_number}; "
                f"failing closed (manual review) for {len(plane1_files)} file(s)."
            )
            plane1_consumers: List[Dict[str, Any]] = []
            plane1_undetermined: List[str] = list(plane1_files)
        else:
            # Plane-1 scans its OWN widened file set (shared/*.py + non-handler
            # modules), not the handler-scoped `relevant_files`.
            changed_blocks_by_file = {
                f: change_blocks[f] for f in plane1_files if f in change_blocks
            }
            first_added_by_file = {
                f: anchors[f][0] for f in plane1_files if anchors and anchors.get(f)
            }
            plane1_consumers, plane1_undetermined = symbol_graph_consumers(
                scope_workspace_ids, bare_repo, changed_blocks_by_file,
                first_added_by_file=first_added_by_file, reader=reader,
                head_texts=head_texts,
            )
            # The worker's diff includes every file it could fetch and diff,
            # even one with no changes, so a plane-1 file missing from it
            # failed to diff: fail closed rather than treat it as unchanged.
            undiffed = [f for f in plane1_files if f not in change_blocks]
            if undiffed:
                logger.warning(
                    f"[breaking_changes] no diff for {len(undiffed)} file(s) "
                    f"on PR #{pr_number}; failing closed (manual review)."
                )
                plane1_undetermined = list(plane1_undetermined) + undiffed

        # Classify each changed symbol's contract move (base graph
        # signature vs head extractor signature). One head parse per file.
        head_sig_cache: Dict[str, Optional[Dict[str, Any]]] = {}
        kind_by_symbol: Dict[Tuple[str, str], ContractChange] = {}
        for c in plane1_consumers:
            key = (c["changed_file"], c["changed_symbol_id"])
            if key in kind_by_symbol:
                continue
            path = c["changed_file"]
            if path not in head_sig_cache:
                head_sig_cache[path] = _head_signatures(
                    path, (head_texts or {}).get(path))
            kind_by_symbol[key] = _classify_contract_change(
                c["changed_symbol_id"], c.get("base_signature"),
                head_sig_cache[path],
            )
        logger.info(
            f"[breaking_changes] contract classification for PR #{pr_number}: "
            f"{sorted((f, s, k) for (f, s), k in kind_by_symbol.items())}"
        )

        def _kind(c: Dict[str, Any]) -> ContractChange:
            return kind_by_symbol[(c["changed_file"], c["changed_symbol_id"])]

        contract_consumers = [
            c for c in plane1_consumers if _kind(c) in ("removed", "signature")]
        unknown_consumers = [
            c for c in plane1_consumers if _kind(c) == "unknown"]
        body_consumers = [c for c in plane1_consumers if _kind(c) == "body"]

        if plane1_consumers or plane1_undetermined:
            # One verdict: plane 1 lists a consumer or fails closed, so drop
            # the plane-2 "no consumers / safe to merge" wording that would
            # otherwise contradict it (ADR-054).
            details[:] = [d for d in details if d not in _PLANE2_PASS_LINES]
            # Drop the blank separators the removed lines leave behind.
            while details and details[-1] == "":
                details.pop()

        if contract_consumers:
            status = "WARN"
            if "safe to modify" in message:
                message = (
                    "Contract change with consumers in other repos (symbol graph)")
            details.append("")
            details.append(
                "**Contract changes with consumers in other repos (symbol graph):**")
            for c in contract_consumers:
                change_text = _CONTRACT_CHANGE_TEXT[_kind(c)]
                details.append(
                    f"- `{c['changed_symbol_id']}` {change_text}; "
                    f"{c['relation']}: {c['consumer_repo']}/"
                    f"{c['consumer_file']}:{c['consumer_line']}"
                )
                if c["changed_line"] is None:
                    # No HEAD line to anchor on (deletion-only file): details only.
                    continue
                findings.append(
                    Finding(
                        path=c["changed_file"],
                        line=c["changed_line"],
                        side="RIGHT",
                        severity="warning",
                        message=(
                            f"Breaking contract change: `{c['changed_symbol_id']}` "
                            f"{change_text}; {c['relation']} "
                            f"{c['consumer_repo']}/{c['consumer_file']}:"
                            f"{c['consumer_line']} depends on it."
                        ),
                        enclosing_symbol=None,
                    ).model_dump()
                )

        if unknown_consumers:
            status = "WARN"
            unknown_symbols = sorted({c["changed_symbol_id"] for c in unknown_consumers})
            if "safe to modify" in message:
                message = (
                    f"Could not compare signature for {', '.join(unknown_symbols)} "
                    f"- manual review"
                )
            details.append("")
            details.append(
                "**Could not compare signature (manual review); consumers in "
                "other repos (symbol graph):**"
            )
            for c in unknown_consumers:
                details.append(
                    f"- `{c['changed_symbol_id']}`: {c['relation']}: "
                    f"{c['consumer_repo']}/{c['consumer_file']}:{c['consumer_line']}"
                )

        if body_consumers:
            # Behaviour-only change: listed, never warned, no inline finding.
            details.append("")
            by_symbol_repo: Dict[Tuple[str, str], List[str]] = defaultdict(list)
            for c in body_consumers:
                by_symbol_repo[(c["changed_symbol_id"], c["consumer_repo"])].append(
                    f"{c['consumer_file']}:{c['consumer_line']}")
            for (sid, consumer_repo), sites in by_symbol_repo.items():
                details.append(
                    f"- `{sid}`: Behaviour changed (signature unchanged); "
                    f"consumers in {consumer_repo}: {', '.join(sites)}"
                )

        if plane1_undetermined:
            status = "WARN"
            if "safe to modify" in message:
                message = "Consumer analysis incomplete - manual review required"
            details.append("")
            details.append(
                "**Could not determine code-symbol consumers for "
                f"{', '.join(sorted(set(plane1_undetermined)))}** "
                "(symbol graph or diff unavailable) - manual review required."
            )

        if body_consumers and "safe to modify" in message:
            # Still a PASS: say why consumers are listed without a warning.
            message = "No contract changes for consumers in other repos"

    # The heuristic alone never claims safety (ADR-054). Plane 1 "read" files
    # only when it ran (scope resolved and plane-1 files present).
    if status == "PASS":
        read_paths = [p for p in triggered if p not in unread]
        if not plane1_ran:
            if message == _PASS_MESSAGE:
                message = HEURISTIC_ONLY_PASS_MESSAGE
                details = [
                    _HEURISTIC_ONLY_DETAIL if d == _SAFE_TO_MERGE_DETAIL else d
                    for d in details
                ]
        else:
            heuristic_only = [p for p in read_paths if p not in plane1_files]
            if heuristic_only:
                message = f"{message} (heuristic only for: {', '.join(heuristic_only)})"

    if unread:
        n_total = len(triggered)
        n_read = n_total - len(unread)
        if n_read == 0:
            return _not_evaluated_result(check_type, unread, findings=findings)
        # Count computed here, never by a model (ADR-032).
        message = f"{message} ({n_read} of {n_total} changed files evaluated)"
        details.append("")
        details.extend(_unread_detail_lines(unread))

    # BREAKING_CHANGES doesn't use Claude, return empty usage tracker
    return {
        "checkType": check_type,
        "status": status,
        "message": message,
        "details": details,
        "findings": findings,
        "usage": UsageTracker()
    }
