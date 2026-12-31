# Copyright 2025-2026 OutcomeOps
# SPDX-License-Identifier: Apache-2.0
"""
Architectural Duplication check handler.

Identifies related functionality across repositories to help engineers
make informed decisions about code reuse and cross-team collaboration.
This is purely informational and empowers engineers with platform-wide context.
"""

import json
import logging
from typing import Dict, List, Any, Optional

import boto3
import requests
from botocore.config import Config
from botocore.exceptions import ClientError

from .bedrock_utils import call_bedrock, UsageTracker, SONNET_MODEL_ID


def _github_api() -> str:
    """GHES-aware REST base (shared.github_base). SaaS default is
    byte-identical to the old hardcoded api.github.com. Deferred import
    so module load order (check_handlers before sys.path fix) is safe."""
    from shared.github_base import github_api_base
    return github_api_base()


logger = logging.getLogger()
logger.setLevel(logging.INFO)

# AWS clients
# Lambda client with extended timeout for query-kb invocations (can take 5+ minutes with large context)
lambda_config = Config(
    read_timeout=600,  # 10 minutes
    connect_timeout=10,
    retries={"max_attempts": 0}  # No retries for Lambda invoke
)
lambda_client = boto3.client("lambda", config=lambda_config)
ssm_client = boto3.client("ssm")


def get_github_token(parameter_name: str) -> str:
    """Fetch GitHub token from SSM Parameter Store."""
    try:
        response = ssm_client.get_parameter(
            Name=parameter_name,
            WithDecryption=True
        )

        if not response.get("Parameter", {}).get("Value"):
            raise Exception(f"GitHub token not found in parameter: {parameter_name}")

        logger.info(f"Retrieved GitHub token from SSM: {parameter_name}")
        return response["Parameter"]["Value"]

    except ClientError as e:
        logger.error(f"Failed to retrieve GitHub token: {e}")
        raise


def fetch_pr_file_diff(repository: str, pr_number: int, file_path: str, token: str) -> str:
    """Fetch a single file's diff from GitHub PR."""
    # Fetch PR diff in unified diff format
    url = f"{_github_api()}/repos/{repository}/pulls/{pr_number}"

    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github.v3.diff",
        "X-GitHub-Api-Version": "2022-11-28"
    }

    try:
        response = requests.get(url, headers=headers, timeout=30)
        response.raise_for_status()

        full_diff = response.text

        # Extract the diff for the specific file
        file_diff = extract_file_diff_from_full_diff(full_diff, file_path)

        return file_diff if file_diff else f"diff --git a/{file_path} b/{file_path}\n(No diff available)"

    except requests.exceptions.RequestException as e:
        logger.error(f"Failed to fetch PR diff: {e}")
        raise Exception(f"GitHub API error: {str(e)}")


def extract_file_diff_from_full_diff(full_diff: str, file_path: str) -> str:
    """Extract a specific file's diff section from the full PR diff."""
    lines = full_diff.split("\n")

    file_diff_lines = []
    capturing = False

    for line in lines:
        if line.startswith("diff --git") and file_path in line:
            capturing = True
            file_diff_lines.append(line)
        elif capturing and line.startswith("diff --git"):
            break
        elif capturing:
            file_diff_lines.append(line)

    return "\n".join(file_diff_lines) if file_diff_lines else ""


def _fetch_arch_dup_file_diff(
    *,
    provider: str,
    file_path: str,
    repository: str,
    pr_number: int,
    github_token: Optional[str] = None,
    ado_org: Optional[str] = None,
    ado_project: Optional[str] = None,
    ado_repo: Optional[str] = None,
    ado_access_token: Optional[str] = None,
    gitlab_access_token: Optional[str] = None,
    gitlab_base_url: Optional[str] = None,
    base_sha: Optional[str] = None,
    head_sha: Optional[str] = None,
) -> str:
    """Provider-dispatching per-file diff fetcher for architectural
    duplication analysis. Same shape as the adr_compliance helper;
    kept module-local so the two handlers can evolve independently.
    GitLab's project path IS ``repository`` (variable-depth slug)."""
    if provider == "github":
        return fetch_pr_file_diff(repository, pr_number, file_path, github_token)

    if provider in ("azure_devops", "gitlab"):
        from shared.source_fetch import fetch_file_at_sha, SourceFetchError
        from shared.pr_diff import compute_file_diff

        if provider == "azure_devops":
            fetch_kwargs = dict(
                ado_org=ado_org, ado_project=ado_project, ado_repo=ado_repo,
                ado_access_token=ado_access_token,
            )
        else:
            fetch_kwargs = dict(
                gitlab_project_path=repository,
                gitlab_access_token=gitlab_access_token,
                gitlab_base_url=gitlab_base_url,
            )

        base_bytes: Optional[bytes]
        head_bytes: Optional[bytes]
        try:
            base_bytes = fetch_file_at_sha(
                provider, file_path, base_sha, **fetch_kwargs,
            )
        except SourceFetchError:
            base_bytes = None
        try:
            head_bytes = fetch_file_at_sha(
                provider, file_path, head_sha, **fetch_kwargs,
            )
        except SourceFetchError:
            head_bytes = None
        return compute_file_diff(base_bytes, head_bytes, file_path)

    raise ValueError(f"Unknown provider: {provider}")


def query_knowledge_base(
    lambda_name: str,
    query: str,
    top_k: int = 20,
    doc_types: List[str] = None,
    workspace_ids: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """
    Query knowledge base via query-kb Lambda using raw mode.

    Uses raw=true to skip Claude synthesis in query-kb, since we'll analyze
    the results with Claude directly in analyze_similarity_with_claude().
    This avoids a double Claude call.

    Args:
        lambda_name: Name of the query-kb Lambda
        query: Search query
        top_k: Number of results to return
        doc_types: Optional list of doc types to filter (e.g., ["code-map"])
        workspace_ids: Optional workspace scope. ARCHITECTURAL_DUPLICATION
            is a cross-portfolio check by design; passes every workspace
            in the deployment via of the workspace-scope plan.
    """
    payload = {
        "query": query,
        "topK": top_k,
        "raw": True  # Skip Claude synthesis - we'll analyze directly
    }

    # Filter to specific document types if provided
    if doc_types:
        payload["docTypes"] = doc_types
    if workspace_ids:
        payload["workspaceIds"] = workspace_ids

    try:
        response = lambda_client.invoke(
            FunctionName=lambda_name,
            Payload=json.dumps(payload)
        )

        response_payload = json.loads(response["Payload"].read())

        # Check for Lambda errors
        if response_payload.get("statusCode") != 200:
            error_body = response_payload.get("body", "{}")
            if isinstance(error_body, str):
                error_body = json.loads(error_body)
            error_msg = error_body.get("error", "Unknown error")
            raise Exception(f"query-kb Lambda failed: {error_msg}")

        # Parse body (may be string or dict)
        body = response_payload.get("body", "{}")
        if isinstance(body, str):
            body = json.loads(body)

        # Raw mode returns {"results": [...]} - format into context string
        results = body.get("results", [])
        sources = []

        # Format raw results into a context string for Claude analysis
        context_parts = []
        for doc in results:
            source = doc.get("source", "Unknown")
            text = doc.get("text", "")
            score = doc.get("score", 0.0)
            sources.append(source)

            # Format each document clearly
            context_parts.append(f"[Source: {source}] (Relevance: {score:.2f})\n{text}")

        context_str = "\n\n---\n\n".join(context_parts) if context_parts else "No relevant documents found."

        return {
            "answer": context_str,
            "sources": sources
        }

    except ClientError as e:
        logger.error(f"Failed to query knowledge base: {e}")
        raise


def summarize_pr_with_claude(
    repository: str,
    handler_files: List[str],
    file_diffs: Dict[str, str],
    usage_tracker: UsageTracker,
    workspace_id: str = ""
) -> str:
    """
    Use Claude to summarize the PR changes at a high level.

    Args:
        repository: Repository slug (owner/repo, or a deeper GitLab /
            Azure DevOps slug)
        handler_files: Changed entry-point file paths (handlers,
            controllers, endpoints, ``main`` programs) in any language
        file_diffs: Dict mapping file paths to their diffs
        usage_tracker: UsageTracker to record API usage

    Returns:
        High-level summary of what the PR does
    """
    # Collect all relevant diffs
    diffs = []
    for file in handler_files:
        if file in file_diffs:
            diffs.append(f"File: {file}\n{file_diffs[file]}")

    combined_diff = "\n\n---\n\n".join(diffs)

    prompt = f"""You are analyzing a pull request to understand its BUSINESS PURPOSE.

REPOSITORY: {repository}
ENTRY POINTS CHANGED (handler, controller, endpoint): {", ".join(handler_files)}

DIFFS:
```diff
{combined_diff}
```

TASK:
Describe the BUSINESS FUNCTION of this code in domain-specific terms.

RULES:
- Focus ONLY on WHAT business problem this solves, not HOW it's implemented
- Use domain-specific language (e.g., "lists knowledge base documents" not "scans DynamoDB")
- DO NOT mention technologies, languages or frameworks (DynamoDB, S3, Lambda, API Gateway, Spring, ASP.NET, Express, etc.)
- DO NOT mention implementation patterns (pagination, sorting, filtering, etc.)
- Describe it as you would explain to a product manager, not an engineer

EXAMPLES:
- GOOD: "Lists recently ingested documents in the knowledge base for the UI"
- BAD: "Scans DynamoDB with timestamp-based sorting and pagination"
- GOOD: "Processes GitHub pull requests to check for code quality issues"
- BAD: "Lambda handler that calls GitHub API and stores results in DynamoDB"

Keep it to 1-2 sentences maximum. Your summary:"""

    logger.info("Calling Claude to summarize PR functionality...")

    try:
        summary, usage = call_bedrock(
            prompt=prompt,
            model_id=SONNET_MODEL_ID,
            max_tokens=300,
            temperature=0.2,
            workspace_id=workspace_id
        )
        usage_tracker.add(usage)

        logger.info(f"PR Summary: {summary}")

        return summary

    except Exception as e:
        logger.error(f"Error calling Claude for summary: {e}")
        raise


def extract_functional_keywords(
    pr_summary: str,
    file_diffs: Dict[str, str],
    usage_tracker: UsageTracker,
    workspace_id: str = ""
) -> List[str]:
    """
    Extract functional keywords from PR for targeted KB searches.

    Returns a list of search queries that capture the business function
    from different angles to improve vector search coverage.

    Args:
        pr_summary: High-level summary of what the PR does
        file_diffs: Dict mapping file paths to their diffs
        usage_tracker: UsageTracker to record API usage

    Returns:
        List of 3-5 search queries for KB lookup
    """
    # Combine diffs for context (limit to avoid token explosion)
    combined_diff = "\n".join(list(file_diffs.values())[:3])[:5000]

    prompt = f"""You are extracting search queries to find similar code implementations.

PR SUMMARY:
{pr_summary}

CODE CHANGES:
```diff
{combined_diff}
```

TASK:
Generate 3-5 search queries that would find OTHER code doing the SAME business function.

RULES:
- Focus on WHAT the code does, not HOW (no tech, language or framework names: DynamoDB, Lambda, S3, API Gateway, Spring, ASP.NET, Express)
- Include the domain/context (e.g., "knowledge base", "user management", "game characters")
- Vary the wording to catch different descriptions of the same function
- Think: "What would someone else call code that does this?"

EXAMPLES:
For a "list recent documents" entry point (handler, controller, endpoint):
- "list documents handler"
- "document listing service"
- "retrieve recent documents"
- "knowledge base document query"

For a "process GitHub webhooks" entry point:
- "github webhook processor"
- "pull request event handler"
- "git event processing"
- "repository webhook listener"

OUTPUT FORMAT (JSON array only, no markdown):
["query 1", "query 2", "query 3", "query 4"]

Your search queries:"""

    logger.info("Calling Claude to extract functional keywords...")

    try:
        response_text, usage = call_bedrock(
            prompt=prompt,
            model_id=SONNET_MODEL_ID,
            max_tokens=200,
            temperature=0.3,
            workspace_id=workspace_id
        )
        usage_tracker.add(usage)

        # Parse JSON response
        json_text = response_text.strip()
        json_text = json_text.replace("```json", "").replace("```", "").strip()

        # Extract array if surrounded by other text
        if "[" in json_text and "]" in json_text:
            start = json_text.index("[")
            end = json_text.rindex("]") + 1
            json_text = json_text[start:end]

        try:
            keywords = json.loads(json_text)
            if isinstance(keywords, list) and len(keywords) > 0:
                logger.info(f"Extracted search queries: {keywords}")
                return keywords[:5]  # Limit to 5 max
        except json.JSONDecodeError:
            logger.warning(f"Failed to parse keywords JSON: {response_text}")

        # Fallback: use the summary itself as a single query
        return [pr_summary]

    except Exception as e:
        logger.error(f"Error extracting keywords: {e}")
        # Fallback to summary
        return [pr_summary]


def analyze_similarity_with_claude(
    pr_summary: str,
    kb_context: str,
    changed_files: List[str],
    usage_tracker: UsageTracker,
    workspace_id: str = ""
) -> Dict[str, Any]:
    """
    Use Claude to analyze KB results for similar functionality.

    Args:
        pr_summary: High-level summary of what the PR does
        kb_context: Knowledge base search results
        changed_files: Files being changed in this PR (to exclude from findings)
        usage_tracker: UsageTracker to record API usage

    Returns:
        dict with keys:
        - ``hasSimilar`` (bool)
        - ``findings`` (list of dicts ``{changed_file, existing_ref, message}``):
          ``changed_file`` is the PR file that duplicates existing code (used to
          anchor an inline comment); ``existing_ref`` is the other-repo match.
        - ``parse_failed`` (bool): True when the model response could not be
          parsed. The caller MUST fail closed on this (manual-review WARN),
          never a silent "unique" (the max_tokens-truncation fail-open class).
    """
    prompt = f"""You are identifying code that performs the SAME BUSINESS FUNCTION across repositories.

NEW FUNCTIONALITY BEING ADDED:
{pr_summary}

FILES BEING CHANGED IN THIS PR (DO NOT REPORT THESE):
{", ".join(changed_files)}

EXISTING CODE FROM OTHER REPOS (from knowledge base):
{kb_context}

TASK:
Find existing code that performs the SAME BUSINESS FUNCTION (not just similar technical implementation).

CRITICAL - WHAT IS DUPLICATION:
- Code that solves the SAME BUSINESS PROBLEM in a different repo
- Example: Two different repos both have "list documents" functionality
- Example: Two repos both have "process webhook events" entry points (handlers, controllers, endpoints)
- The same business function implemented in a DIFFERENT language or framework IS duplication

CRITICAL - WHAT IS NOT DUPLICATION:
- Using the same database or datastore is NOT duplication
- Using the same patterns (pagination, sorting) is NOT duplication
- Using the same cloud services, language or framework is NOT duplication
- Similar technical implementation is NOT duplication unless solving the SAME business problem
- Test files are NEVER duplicates of production code

STRICT FILTERING:
- ONLY report if the business function is genuinely the same
- "List documents" in a knowledge base system is NOT similar to "List AI characters" in a game
- "Process GitHub PRs" is NOT similar to "Process user messages"
- The DOMAIN must match, not just the technical verb (list, get, create, etc.)

RESPONSE FORMAT (JSON only, no markdown):
{{
  "hasSimilar": true/false,
  "findings": [
    {{
      "changed_file": "<one of the FILES BEING CHANGED, copied verbatim>",
      "existing_ref": "repo-name/path/to/file",
      "message": "same [business function] - candidate for shared library"
    }}
  ]
}}

RULES FOR EACH FINDING:
- "changed_file" MUST be copied verbatim from the FILES BEING CHANGED list above.
  It is the NEW code in THIS PR that duplicates existing functionality -- it is
  what the inline comment will be anchored to.
- "existing_ref" is the EXISTING implementation in ANOTHER repo (the match from
  the knowledge base). It is NEVER one of the changed files.
- "message" states the shared business function. Do NOT include a count of
  findings.

If no code performs the SAME BUSINESS FUNCTION, return:
{{"hasSimilar": false, "findings": []}}"""

    logger.info("Calling Claude to analyze similarity...")

    try:
        response_text, usage = call_bedrock(
            prompt=prompt,
            model_id=SONNET_MODEL_ID,
            max_tokens=4000,
            temperature=0.1,
            workspace_id=workspace_id
        )
        usage_tracker.add(usage)

        logger.info(f"Claude similarity analysis: {response_text}")

        # Parse JSON response (handle markdown code blocks)
        json_text = response_text

        # Remove markdown code blocks if present
        json_text = json_text.replace("```json", "").replace("```", "").strip()

        # Extract JSON object if surrounded by other text
        if "{" in json_text and "}" in json_text:
            start = json_text.index("{")
            end = json_text.rindex("}") + 1
            json_text = json_text[start:end]

        try:
            parsed = json.loads(json_text)
            raw_findings = parsed.get("findings", [])
            # Keep only structured findings; ignore anything malformed.
            findings = (
                [f for f in raw_findings if isinstance(f, dict) and f.get("changed_file")]
                if isinstance(raw_findings, list) else []
            )
            return {
                "hasSimilar": bool(parsed.get("hasSimilar", False)),
                "findings": findings,
                "parse_failed": False,
            }

        except json.JSONDecodeError as e:
            logger.error(f"Failed to parse Claude response as JSON: {response_text}")
            logger.error(f"Attempted to parse: {json_text}")
            logger.error(f"Parse error: {e}")

            # Fail CLOSED: we could not determine duplication, so we must NOT
            # report "unique" (that is the max_tokens-truncation fail-open bug
            # class). Surface it for manual review via parse_failed.
            return {
                "hasSimilar": False,
                "findings": [],
                "parse_failed": True,
            }

    except Exception as e:
        logger.error(f"Error calling Claude for similarity analysis: {e}")
        raise


def _is_self_reference(existing_ref: str, repository: str, changed_files: List[str]) -> bool:
    """True when a finding points at a file this PR itself changes, in this
    PR's own repo: the code being reviewed, not a duplicate of it.

    ``existing_ref`` is ``<repo slug>/<path>`` (owner/repo, or a deeper
    GitLab / Azure DevOps slug) or a bare path. The repo part matches on the
    full slug or its last segment, so the same repo ingested under a
    different owner prefix still counts; a differently named repo does not.
    """
    ref = (existing_ref or "").strip().strip("`")
    if not ref:
        return False
    bare_repo = repository.rstrip("/").split("/")[-1]
    for path in changed_files:
        if ref == path:
            return True
        if not ref.endswith("/" + path):
            continue
        prefix = ref[: -len(path) - 1]
        if prefix == repository or prefix.split("/")[-1] == bare_repo:
            return True
    return False


_DIFF_UNAVAILABLE = "(Diff unavailable)"


def _unread_detail_lines(unread: List[tuple]) -> List[str]:
    """One details line per triggered file that was not read (ADR-064)."""
    return [f"- `{path}`: not evaluated ({reason})" for path, reason in unread]


def _reason_summary(unread: List[tuple]) -> str:
    """Distinct unread reasons in first-seen order, for the NOT_EVALUATED
    message."""
    seen: List[str] = []
    for _, reason in unread:
        if reason not in seen:
            seen.append(reason)
    return "; ".join(seen)


def _not_evaluated(
    check_type: str, reason: str, unread: List[tuple], usage_tracker: UsageTracker,
) -> Dict[str, Any]:
    """Result for a check that was triggered but read none of its files."""
    return {
        "checkType": check_type,
        "status": "NOT_EVALUATED",
        "message": f"Not evaluated: {reason}",
        "details": _unread_detail_lines(unread),
        "usage": usage_tracker,
    }


def _with_unread(
    result: Dict[str, Any], n_read: int, n_total: int, unread: List[tuple],
) -> Dict[str, Any]:
    """Append the code-computed coverage clause and per-file unread lines
    when any triggered entry point was not read (ADR-032, ADR-064)."""
    if unread:
        result["message"] = f"{result['message']} ({n_read} of {n_total} changed files evaluated)"
        result["details"] = list(result.get("details", [])) + [""] + _unread_detail_lines(unread)
    return result


def check_architectural_duplication(
    check_type: str,
    pr_number: int,
    repository: str,
    changed_files: List[str],
    query_kb_lambda_name: str,
    github_token_param: str,
    *,
    anchors: Optional[Dict[str, List[int]]] = None,
    provider: str = "github",
    connection_id: str | None = None,
    ado_org: str | None = None,
    ado_project: str | None = None,
    ado_repo: str | None = None,
    classifier_config: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """
    Architectural Duplication check handler.

    Identifies related functionality across repositories to help engineers
    make informed decisions about code reuse and cross-team collaboration.

    Process:
    1. Summarize what the PR does (using Claude)
    2. Query knowledge base for related functionality across repos
    3. Analyze KB results to identify meaningful relationships (using Claude)
    4. Present findings as opportunities for consideration

    Evaluates changed entry points (handlers, controllers, endpoints,
    ``main`` programs) in every language, classified by path through
    ``shared.source_files`` (ADR-064), and searches every code-map doc
    type (``shared.retrieval.CODE_MAP_TYPES``). Returns NOT_EVALUATED when
    no entry point was read; otherwise the message states how many of the
    changed entry points were evaluated when any were skipped.
    """
    logger.info(
        f"Running architectural duplication check for PR #{pr_number} "
        f"(provider={provider})"
    )

    # Create usage tracker
    usage_tracker = UsageTracker()

    # Lazy import: check_handlers can load before sys.path is fixed.
    from shared.source_files import (
        ClassifierConfig, classify_files, is_entry_point, max_files_per_check,
    )

    cfg = ClassifierConfig.from_dict(classifier_config)
    entry_points = [
        cf.path for cf in classify_files(changed_files, cfg) if is_entry_point(cf)
    ]

    if not entry_points:
        return _not_evaluated(check_type, "no entry points changed", [], usage_tracker)

    cap = max_files_per_check()
    n_total = len(entry_points)
    handler_files = entry_points[:cap]
    unread: List[tuple] = [
        (path, f"over the per-check file limit of {cap}") for path in entry_points[cap:]
    ]
    logger.info(
        f"[architectural_duplication] {n_total} entry point(s) changed; "
        f"evaluating up to {cap}"
    )

    try:
        # Provider-specific auth + PR context prep. On ADO we fetch PR
        # metadata once to get base/head SHAs, then use them to compute
        # per-file diffs client-side (ADO has no server-side unified-
        # diff endpoint).
        github_token: Optional[str] = None
        ado_access_token: Optional[str] = None
        gitlab_access_token: Optional[str] = None
        gitlab_base_url: Optional[str] = None
        base_sha: Optional[str] = None
        head_sha: Optional[str] = None

        if provider == "github":
            github_token = get_github_token(github_token_param)
        elif provider == "azure_devops":
            from shared.pr_metadata import fetch_pr_metadata
            from .ado_context import refresh_ado_token as _refresh_ado_token

            ado_access_token = _refresh_ado_token(connection_id)
            pr = fetch_pr_metadata(
                "azure_devops", pr_number,
                ado_org=ado_org, ado_project=ado_project, ado_repo=ado_repo,
                ado_access_token=ado_access_token,
            )
            base_sha = pr.base_sha
            head_sha = pr.head_sha
        elif provider == "gitlab":
            from shared.pr_metadata import fetch_pr_metadata
            from .gitlab_context import get_gitlab_token, get_gitlab_base_url

            # ``repository`` IS the full project path (variable-depth slug).
            gitlab_access_token = get_gitlab_token(connection_id)
            gitlab_base_url = get_gitlab_base_url(connection_id)
            pr = fetch_pr_metadata(
                "gitlab", pr_number,
                gitlab_project_path=repository,
                gitlab_access_token=gitlab_access_token,
                gitlab_base_url=gitlab_base_url,
            )
            base_sha = pr.base_sha
            head_sha = pr.head_sha
        else:
            raise ValueError(f"Unknown provider: {provider}")

        # Fetch diffs for all handler files (provider-dispatched)
        file_diffs = {}
        for file in handler_files:
            try:
                file_diffs[file] = _fetch_arch_dup_file_diff(
                    provider=provider,
                    file_path=file,
                    repository=repository,
                    pr_number=pr_number,
                    github_token=github_token,
                    ado_org=ado_org,
                    ado_project=ado_project,
                    ado_repo=ado_repo,
                    ado_access_token=ado_access_token,
                    gitlab_access_token=gitlab_access_token,
                    gitlab_base_url=gitlab_base_url,
                    base_sha=base_sha,
                    head_sha=head_sha,
                )
            except Exception as e:
                logger.warning(f"Could not fetch diff for {file}: {e}")
                file_diffs[file] = _DIFF_UNAVAILABLE

        # A file whose diff could not be fetched was not read.
        unavailable = [f for f in handler_files if file_diffs.get(f) == _DIFF_UNAVAILABLE]
        if unavailable:
            unread = [(f, "diff unavailable") for f in unavailable] + unread
            handler_files = [f for f in handler_files if f not in unavailable]
            file_diffs = {f: d for f, d in file_diffs.items() if f not in unavailable}
        if not handler_files:
            return _not_evaluated(check_type, _reason_summary(unread), unread, usage_tracker)
        n_read = len(handler_files)

        # Attribute PR-analyzer Bedrock spend to the PR repo's OWNING workspace
        # (the first repo-row owner for this provider), NOT the retrieval scope
        # resolved below (which spans every workspace the repo can read).
        # Fail-soft: "" -> WS#SYSTEM (unattributed) rather than breaking the check.
        owning_ws = ""
        try:
            from shared.pr_check_scope import find_workspaces_for_repo
            owning_ws = (sorted(find_workspaces_for_repo(repository, provider=provider)) or [""])[0]
        except Exception as ws_exc:
            logger.warning(
                f"Could not resolve owning workspace for spend attribution: "
                f"{ws_exc}"
            )

        # Step 1: Summarize what the PR does (business function, no tech details)
        pr_summary = summarize_pr_with_claude(repository, handler_files, file_diffs, usage_tracker, workspace_id=owning_ws)

        # Step 2: Extract functional keywords for multi-angle KB search
        search_queries = extract_functional_keywords(pr_summary, file_diffs, usage_tracker, workspace_id=owning_ws)
        logger.info(f"Generated {len(search_queries)} search queries: {search_queries}")

        # Resolve per-check retrieval scope: the repo's read scope (its
        # own workspace(s), every is_global workspace, and every workspace
        # that shares with it). Fail-soft: falls back to workspace-blind
        # on any error.
        scope_workspace_ids: Optional[List[str]] = None
        try:
            from shared.pr_check_scope import resolve_pr_check_workspace_scope
            scope_workspace_ids = resolve_pr_check_workspace_scope(
                check_type=check_type, repo_name=repository,
                provider=provider,
            )
        except Exception as scope_exc:
            logger.warning(
                f"Could not resolve workspace scope for "
                f"ARCHITECTURAL_DUPLICATION: {scope_exc}. Falling back "
                f"to workspace-blind retrieval."
            )

        from shared.retrieval import CODE_MAP_TYPES

        # Step 3: Query KB with multiple keywords to improve coverage
        # Different phrasings of the same function may match different code maps
        # Filter to code-map types only - we want actual code, not docs/ADRs
        all_results = {}  # source -> result (dedupe by source)

        for query in search_queries:
            try:
                kb_result = query_knowledge_base(
                    query_kb_lambda_name,
                    query,
                    top_k=10,  # Fewer per query since we're doing multiple
                    doc_types=list(CODE_MAP_TYPES),
                    workspace_ids=scope_workspace_ids,
                )

                # Dedupe by source, keeping highest score
                for i, source in enumerate(kb_result.get("sources", [])):
                    # Extract individual result from context string
                    context_parts = kb_result["answer"].split("\n\n---\n\n")
                    if i < len(context_parts):
                        if source not in all_results:
                            all_results[source] = context_parts[i]
                        # Keep existing if already found (first match is usually best)

                logger.info(f"Query '{query[:50]}...' returned {len(kb_result.get('sources', []))} results")

            except Exception as e:
                logger.warning(f"KB query failed for '{query}': {e}")
                continue

        # Combine deduplicated results
        if all_results:
            combined_context = "\n\n---\n\n".join(all_results.values())
            combined_sources = list(all_results.keys())
        else:
            combined_context = "No relevant documents found."
            combined_sources = []

        logger.info(f"Combined KB search returned {len(combined_sources)} unique documents")

        # Step 4: Analyze KB results with Claude to determine if there are genuine similarities
        # Pass changed files so Claude can exclude them from results
        analysis = analyze_similarity_with_claude(pr_summary, combined_context, handler_files, usage_tracker, workspace_id=owning_ws)

        # The prompt asks the model to skip the PR's own files, but that is
        # not guaranteed. Enforce it: a PR's file is not a duplicate of itself.
        if analysis.get("findings"):
            kept = [
                fd for fd in analysis["findings"]
                if not _is_self_reference(fd.get("existing_ref", ""), repository, changed_files)
            ]
            dropped = len(analysis["findings"]) - len(kept)
            if dropped:
                logger.info(
                    f"[architectural_duplication] dropped {dropped} finding(s) "
                    f"pointing at this PR's own changed files"
                )
            analysis["findings"] = kept

        # Step 5: Return results
        details = []

        # Fail CLOSED: the model response could not be parsed, so we do not
        # know whether this duplicates existing code -- surface for manual
        # review rather than silently reporting "unique".
        if analysis.get("parse_failed"):
            details.append(
                "Could not parse the similarity analysis -- manual review "
                "required. This is NOT a confirmation that the functionality "
                "is unique."
            )
            return _with_unread({
                "checkType": check_type,
                "status": "WARN",
                "message": "Similarity analysis incomplete - manual review required",
                "details": details,
                "usage": usage_tracker,
            }, n_read, n_total, unread)

        if analysis["hasSimilar"] and analysis["findings"]:
            details.append("**Similar implementations found across repositories:**")
            details.append("")
            for fd in analysis["findings"]:
                existing = fd.get("existing_ref", "")
                msg = fd.get("message", "")
                details.append(f"- **{existing}**: {msg}")
            details.append("")
            details.append("**Consolidation opportunities:**")
            details.append("- Could these implementations be extracted into a shared library?")
            details.append("- Would consolidation reduce maintenance burden across teams?")
            details.append("- Are there opportunities to collaborate on a unified approach?")
            details.append("- Does your implementation offer distinct advantages that justify duplication?")
            details.append("")
            details.append(
                "This check identifies duplicate implementations to surface consolidation opportunities. "
                "You have the context to decide if consolidation makes sense for your use case."
            )

            # Line-anchored inline findings (shared.pr_findings / ADR-031). Each
            # structured finding names the CHANGED file that duplicates existing
            # code; anchor the inline comment on that file's first added line.
            # ``anchors`` only contains changed files with added lines, so a
            # hallucinated/absent changed_file simply gets no anchor (summary
            # only) -- never a fabricated line. severity=info (advisory).
            from shared.pr_findings import Finding

            anchor_map = anchors or {}
            inline_findings: List[Dict[str, Any]] = []
            for fd in analysis["findings"]:
                changed_file = fd.get("changed_file")
                lines = anchor_map.get(changed_file) if changed_file else None
                if not lines:
                    continue
                existing = fd.get("existing_ref", "")
                msg = fd.get("message", "")
                inline_findings.append(
                    Finding(
                        path=changed_file,
                        line=lines[0],
                        side="RIGHT",
                        severity="info",
                        message=f"Similar implementation exists: {existing} - {msg}",
                        enclosing_symbol=None,
                    ).model_dump()
                )

            return _with_unread({
                "checkType": check_type,
                "status": "WARN",
                "message": "Similar implementations found across repos",
                "details": details,
                "findings": inline_findings,
                "usage": usage_tracker
            }, n_read, n_total, unread)
        else:
            details.append("This functionality is unique across the platform.")
            details.append("No related implementations were identified in other repositories.")

            return _with_unread({
                "checkType": check_type,
                "status": "PASS",
                "message": "No related functionality identified",
                "details": details,
                "usage": usage_tracker
            }, n_read, n_total, unread)

    except Exception as e:
        logger.error(f"Error in architectural duplication check: {e}", exc_info=True)
        return {
            "checkType": check_type,
            "status": "WARN",
            "message": "Architectural duplication check failed",
            "details": [
                "Could not complete automated analysis",
                "Please manually review for similar functionality in other repos",
                f"Error: {str(e)}"
            ],
            "usage": usage_tracker
        }
