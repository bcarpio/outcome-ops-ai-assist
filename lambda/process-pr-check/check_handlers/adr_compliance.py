# Copyright 2025-2026 OutcomeOps
# SPDX-License-Identifier: Apache-2.0
"""
ADR Compliance check handler.

Evaluates every changed source and infrastructure-as-code file, in any
language and repo layout, against the standards the knowledge base returns
for that file's language and role (ADR-064). Files are routed by path with
``shared.source_files``; what they must comply with is always retrieved,
never hardcoded (ADR-007). Per-file diffs come from GitHub, Azure DevOps or
GitLab and are analyzed with Bedrock Claude.

The check never reports PASS over files it did not read: every skipped file
is listed with its reason, the message carries a code-computed
"(N of M changed files evaluated)" clause (ADR-032), and a check that read
nothing returns ``NOT_EVALUATED``.
"""

import json
import logging
from typing import Dict, List, Any, Literal, Optional

import boto3
import requests
from botocore.exceptions import ClientError

from .bedrock_utils import call_bedrock, UsageTracker, SONNET_MODEL_ID
from .ado_context import refresh_ado_token


def _github_api() -> str:
    """GHES-aware REST base (shared.github_base). SaaS default is
    byte-identical to the old hardcoded api.github.com. Deferred import
    so module load order (check_handlers before sys.path fix) is safe."""
    from shared.github_base import github_api_base
    return github_api_base()


logger = logging.getLogger()
logger.setLevel(logging.INFO)

# AWS clients
lambda_client = boto3.client("lambda")
ssm_client = boto3.client("ssm")

CheckStatus = Literal["PASS", "WARN", "FAIL", "NOT_EVALUATED"]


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
    """
    Fetch a single file's diff from GitHub PR.

    GitHub doesn't provide per-file diffs directly, so we fetch the full PR diff
    and extract the relevant file section.
    """
    # Fetch PR diff in unified diff format
    url = f"{_github_api()}/repos/{repository}/pulls/{pr_number}"

    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github.v3.diff",  # Request diff format
        "X-GitHub-Api-Version": "2022-11-28"
    }

    try:
        response = requests.get(url, headers=headers, timeout=30)
        response.raise_for_status()

        full_diff = response.text

        # Extract the diff for the specific file
        # Diffs are separated by "diff --git" headers
        file_diff = extract_file_diff_from_full_diff(full_diff, file_path)

        return file_diff if file_diff else f"diff --git a/{file_path} b/{file_path}\n(No diff available)"

    except requests.exceptions.RequestException as e:
        logger.error(f"Failed to fetch PR diff: {e}")
        raise Exception(f"GitHub API error: {str(e)}")


def extract_file_diff_from_full_diff(full_diff: str, file_path: str) -> str:
    """Extract a specific file's diff section from the full PR diff."""
    lines = full_diff.split("\n")

    # Find the start of this file's diff
    file_diff_lines = []
    capturing = False

    for i, line in enumerate(lines):
        # Check if this is the start of our file's diff
        if line.startswith("diff --git") and file_path in line:
            capturing = True
            file_diff_lines.append(line)
        # Check if we've hit the next file's diff
        elif capturing and line.startswith("diff --git"):
            break
        # Capture lines for our file
        elif capturing:
            file_diff_lines.append(line)

    return "\n".join(file_diff_lines) if file_diff_lines else ""


def _added_line_numbers(file_diff: str) -> List[int]:
    """1-based RIGHT-side line numbers of added ("+") lines in a unified diff.

    Walks the hunk headers (``@@ -a,b +c,d @@``) to track the post-change line
    counter, collecting the line number of every added line in order. Used to
    (a) validate a model-supplied violation line against an actual changed line
    and (b) supply the first added line as an anchor fallback -- ADR-031 forbids
    anchoring a finding to a guessed line.
    """
    added: List[int] = []
    new_line = 0
    in_hunk = False

    for raw in file_diff.split("\n"):
        if raw.startswith("@@"):
            # @@ -a,b +c,d @@  -- post-change side starts at c
            try:
                plus = raw.split("+", 1)[1].strip()
                new_line = int(plus.split(",", 1)[0].split()[0])
                in_hunk = True
            except (IndexError, ValueError):
                in_hunk = False
            continue
        if not in_hunk:
            continue
        if raw.startswith("+++") or raw.startswith("---"):
            continue
        if raw.startswith("+"):
            added.append(new_line)
            new_line += 1
        elif raw.startswith("-"):
            # Removed line -- no advance on the post-change side.
            continue
        elif raw.startswith(" "):
            # Context line -- advances the post-change side.
            new_line += 1
        # Anything else (blank split artifact, "\ No newline...") is ignored.

    return added


def _build_findings(
    file_path: str,
    file_diff: str,
    analysis: Dict[str, Any],
    severity: Literal["info", "warning", "error"],
) -> List[Dict[str, Any]]:
    """Turn a file's Claude ``violations`` into inline-comment Findings.

    One :class:`shared.pr_findings.Finding` per concrete violation, anchored to
    the model-supplied line when it matches an actual added ("+") line, else to
    the file's first added line; a violation with neither available is omitted
    (never fabricate a line). Returns ``model_dump()`` dicts.
    """
    from shared.pr_findings import Finding

    added = _added_line_numbers(file_diff)
    added_set = set(added)
    first_added = added[0] if added else None

    findings: List[Dict[str, Any]] = []
    for violation in analysis.get("violations", []):
        if not isinstance(violation, dict):
            continue

        message = violation.get("message") or analysis.get("explanation") or ""
        message = str(message).strip()
        if not message:
            continue

        line = violation.get("line")
        if isinstance(line, bool):
            line = None  # guard: bool is an int subclass
        elif isinstance(line, float):
            line = int(line)
        elif isinstance(line, str):
            line = int(line) if line.strip().isdigit() else None

        if isinstance(line, int) and line in added_set:
            anchor = line
        elif first_added is not None:
            anchor = first_added
        else:
            # No model line and no added line to fall back to -- omit.
            continue

        findings.append(
            Finding(
                path=file_path,
                line=anchor,
                side="RIGHT",
                severity=severity,
                message=message,
                enclosing_symbol=None,
            ).model_dump()
        )

    return findings


def _fetch_file_diff(
    *,
    provider: str,
    file_path: str,
    repository: str,
    pr_number: int,
    # GitHub context (unused for ADO)
    github_token: Optional[str] = None,
    # ADO context (unused for GitHub)
    ado_org: Optional[str] = None,
    ado_project: Optional[str] = None,
    ado_repo: Optional[str] = None,
    ado_access_token: Optional[str] = None,
    # GitLab context (unused for GitHub/ADO; project path == repository)
    gitlab_access_token: Optional[str] = None,
    gitlab_base_url: Optional[str] = None,
    base_sha: Optional[str] = None,
    head_sha: Optional[str] = None,
) -> str:
    """Provider-dispatching per-file diff fetcher.

    On GitHub, uses the existing ``fetch_pr_file_diff`` which pulls the
    server-side unified diff via ``Accept: application/vnd.github.v3.diff``.

    On Azure DevOps and GitLab there is no equivalent server-side
    per-file diff endpoint, so we fetch base and head file bytes at the
    SHAs already computed by the caller (via
    ``shared.pr_metadata.fetch_pr_metadata``) and produce a unified diff
    client-side via ``shared.pr_diff.compute_file_diff``.
    """
    if provider == "github":
        return fetch_pr_file_diff(repository, pr_number, file_path, github_token)

    if provider in ("azure_devops", "gitlab"):
        # Late imports so unit tests can load this module without the
        # shared/ package being on sys.path at import time (the parent
        # handler.py sets that up).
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
            base_bytes = None  # File added — did not exist in base
        try:
            head_bytes = fetch_file_at_sha(
                provider, file_path, head_sha, **fetch_kwargs,
            )
        except SourceFetchError:
            head_bytes = None  # File deleted in head

        return compute_file_diff(base_bytes, head_bytes, file_path)

    raise ValueError(f"Unknown provider: {provider}")


def query_knowledge_base(
    lambda_name: str, query: str, top_k: int = 3,
    workspace_ids: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """Query knowledge base via query-kb Lambda.

    ``workspace_ids`` scopes retrieval to those workspaces only
. Empty/None ==
    workspace-blind (pre-fix legacy behavior; callers should
    always pass a scope now).
    """
    payload = {
        "query": query,
        "topK": top_k,
    }
    if workspace_ids:
        payload["workspaceIds"] = workspace_ids

    try:
        response = lambda_client.invoke(
            FunctionName=lambda_name,
            Payload=json.dumps(payload)
        )

        response_payload = json.loads(response["Payload"].read())

        # Parse the body field (query-kb returns answer/sources inside body)
        body = json.loads(response_payload.get("body", "{}"))

        return {
            "answer": body.get("answer", ""),
            "sources": body.get("sources", [])
        }

    except ClientError as e:
        logger.error(f"Failed to query knowledge base: {e}")
        raise


def _extract_adr_json(text: str) -> Optional[Dict[str, Any]]:
    """Extract the ADR-analysis JSON object from a model response.

    The model is asked for JSON only, but sometimes preambles with reasoning
    prose or a numbered list -- and that prose can itself contain braces (e.g. a
    quoted ``{"statusCode": 200, ...}`` code snippet), which defeats a naive
    first-'{'-to-last-'}' slice (that was the 2026-10-09 PR #92 failure: the
    slice spanned a prose snippet brace through the real JSON and would not
    parse). Scan each '{' as a candidate start, do a string-aware balanced-brace
    match to its close, and return the first object that parses AND carries a
    "compliant" key (our answer shape); a braceful prose snippet lacks that key
    and is skipped.
    """
    cleaned = text.replace("```json", "").replace("```", "")
    i, n = 0, len(cleaned)
    while i < n:
        if cleaned[i] != "{":
            i += 1
            continue
        depth, in_str, esc, close = 0, False, False, -1
        for j in range(i, n):
            c = cleaned[j]
            if in_str:
                if esc:
                    esc = False
                elif c == "\\":
                    esc = True
                elif c == '"':
                    in_str = False
                continue
            if c == '"':
                in_str = True
            elif c == "{":
                depth += 1
            elif c == "}":
                depth -= 1
                if depth == 0:
                    close = j
                    break
        if close == -1:
            break
        try:
            obj = json.loads(cleaned[i:close + 1])
        except json.JSONDecodeError:
            obj = None
        # Only the real answer object carries "compliant"; braceful prose
        # snippets (e.g. a quoted {"statusCode": 200}) are skipped. If none is
        # found, return None so the caller takes its explicit parse-failure path
        # rather than treating a snippet as a verdict.
        if isinstance(obj, dict) and "compliant" in obj:
            return obj
        i = close + 1
    return None


def analyze_code_with_claude(
    file_path: str,
    file_diff: str,
    standards: str,
    file_label: str,
    usage_tracker: UsageTracker,
    workspace_id: str = ""
) -> Dict[str, Any]:
    """
    Ask Claude to analyze code against ADR standards.

    ``file_label`` is a human description of the file's language and role
    (for example "Python AWS Lambda entry point", "Java module", "Terraform
    infrastructure file"). The prompt carries no language-specific focus
    list: the model looks only for requirements stated in ``standards``.

    Returns:
        dict with keys: compliant (bool), explanation (str),
        suggestions (list), violations (list). Each ``violations`` entry is a
        dict ``{"line": <int|None>, "message": <str>}`` naming one concrete ADR
        violation and the 1-based RIGHT-side (post-change) line number of the
        offending added ("+") diff line, so the caller can post it as an inline
        PR comment. ``line`` is ``None`` when the model could not pin one.
        When the model call fails or its response cannot be parsed, the dict
        is fail-closed (``compliant`` False) and also carries
        ``analysis_failed: True`` so the caller counts the file as not
        evaluated rather than as read.
    """
    prompt = f"""You are analyzing a {file_label} in a pull request to check compliance with our ADR standards.

FILE: {file_path}

ADR STANDARDS:
{standards}

FILE DIFF (changes being made):
```diff
{file_diff}
```

TASK:
Analyze ONLY the provided diff above. Determine if the code changes follow our ADR standards.

IMPORTANT RULES:
1. ONLY analyze what you can see in the diff
2. Do NOT make assumptions about code not shown in the diff
3. Do NOT hallucinate or invent code that isn't in the diff
4. Focus on what's being ADDED (+ lines) in the diff
5. Look for: the requirements stated in the ADR STANDARDS above that apply to this file
6. For EACH distinct ADR violation, record the exact line number of the
   offending ADDED ("+") line. Use the 1-based line number on the NEW
   (post-change / RIGHT) side of the file, as implied by the diff hunk
   headers (@@ -old,n +new,n @@). If you genuinely cannot pin a single line
   for a violation, set its "line" to null -- do NOT guess a line.

RESPONSE FORMAT:
Respond with ONLY a JSON object (no markdown, no code blocks). Begin your reply
with {{ and write nothing before or after the JSON -- no reasoning, no preamble,
no numbered list:
{{"compliant": true/false, "explanation": "brief explanation", "suggestions": ["suggestion 1", "suggestion 2"], "violations": [{{"line": 42, "message": "the one concrete ADR violation at this line"}}]}}

Each "violations" entry describes ONE concrete issue at ONE line. Do NOT put
aggregate counts (e.g. "3 violations") in any message -- enumerate each issue
as its own entry instead.

IMPORTANT: Only set compliant to false and provide suggestions/violations if there are ACTUAL ADR violations visible in the diff. Do NOT make suggestions for:
- Things that cannot be verified from the diff alone
- General best practices that are not ADR requirements
- Assumptions about code outside the diff

Examples:
- If code follows standards: {{"compliant": true, "explanation": "Changes follow the validation and error-handling requirements in the standards", "suggestions": [], "violations": []}}
- If missing standards: {{"compliant": false, "explanation": "Input is used without the validation the standards require", "suggestions": ["Validate the request input as the standards require", "Handle and log errors as the standards require"], "violations": [{{"line": 17, "message": "Request input is used without the validation required by the standards"}}, {{"line": 23, "message": "Error is swallowed instead of logged and handled as the standards require"}}]}}
- If cannot determine from diff: {{"compliant": true, "explanation": "Changes maintain existing patterns, no violations detected in diff", "suggestions": [], "violations": []}}"""

    logger.info(f"[adr-compliance] Calling Claude to analyze {file_label} compliance for {file_path}")

    try:
        response_text, usage = call_bedrock(
            prompt=prompt,
            # 5.x models are more verbose; 1000 tokens truncated the
            # explanation+suggestions+violations JSON mid-stream (stop_reason
            # MAX_TOKENS), which dropped real violations. Give ample headroom.
            model_id=SONNET_MODEL_ID,
            max_tokens=4000,
            temperature=0.1,
            workspace_id=workspace_id
        )
        usage_tracker.add(usage)

        logger.info(f"Claude response for {file_path}: {response_text}")

        # Parse JSON response -- tolerant of preamble prose and braces inside
        # that prose (see _extract_adr_json); returns the object with "compliant".
        parsed = _extract_adr_json(response_text)
        if parsed is not None:
            return {
                "compliant": parsed.get("compliant", False),
                "explanation": parsed.get("explanation", "No explanation provided"),
                "suggestions": parsed.get("suggestions", []) if isinstance(parsed.get("suggestions"), list) else [],
                "violations": parsed.get("violations", []) if isinstance(parsed.get("violations"), list) else [],
            }

        logger.error(
            f"Failed to extract ADR JSON from Claude response for {file_path}: "
            f"{response_text[:800]}"
        )
        # Fail CLOSED. An unparseable/truncated response must NOT be guessed as
        # compliant: the old substring check matched "true" inside a suggestion
        # (e.g. "attach_policy_statements = true") and passed files whose JSON
        # explicitly said "compliant": false. Surface a manual-review WARN.
        return {
            "compliant": False,
            "explanation": "Could not parse automated ADR analysis (response may be truncated); manual review required.",
            "suggestions": [],
            "violations": [],
            "analysis_failed": True,
        }

    except Exception as e:
        # Governance check: an analysis error (MAX_TOKENS/no-text, transient
        # model failure) must never become a silent pass. Fail CLOSED to a
        # manual-review WARN instead of propagating and letting the caller skip
        # the file (which read as compliant).
        logger.error(f"Error analyzing {file_path} for ADR compliance: {e}")
        return {
            "compliant": False,
            "explanation": f"Automated ADR analysis could not complete ({e}); manual review required.",
            "suggestions": [],
            "violations": [],
            "analysis_failed": True,
        }




# Standards queries. The Python AWS Lambda and Terraform texts are kept
# byte-identical to the original two-lane check so retrieval for those groups
# is unchanged; every other language/role gets the generic query (ADR-064).
LAMBDA_STANDARDS_QUERY = (
    "What are our Lambda handler standards? Include requirements for Pydantic "
    "validation, error handling, documentation, and testing."
)
TERRAFORM_STANDARDS_QUERY = (
    "What are our Terraform module standards? Include requirements for "
    "terraform-aws-modules, version pinning, and naming conventions."
)

ROLE_LABEL_ENTRY_POINT = "entry points such as handlers, controllers and API endpoints"
ROLE_LABEL_MODULE = "modules and libraries"
ROLE_LABEL_IAC = "infrastructure as code"

# Fixed reason vocabulary for files the check did not read (ADR-064).
REASON_DIFF_UNAVAILABLE = "diff unavailable"
REASON_ANALYSIS_FAILED = "analysis failed"
REASON_NO_EVALUABLE_FILES = "no source or infrastructure files changed"


def _role_label(cf: Any) -> str:
    """Role phrase used in the standards query and the no-standards reason."""
    from shared.source_files import KIND_IAC, ROLE_ENTRY_POINT

    if cf.kind == KIND_IAC:
        return ROLE_LABEL_IAC
    if cf.role == ROLE_ENTRY_POINT:
        return ROLE_LABEL_ENTRY_POINT
    return ROLE_LABEL_MODULE


def _standards_query(language: Optional[str], role_label: str, hint: Optional[str]) -> str:
    """KB query text for one (language, role, framework_hint) group."""
    from shared.source_files import display_language

    if language == "python" and hint == "aws-lambda":
        return LAMBDA_STANDARDS_QUERY
    if language == "terraform":
        return TERRAFORM_STANDARDS_QUERY
    query = (
        f"What are our coding standards for {display_language(language)} {role_label}? "
        "Include required patterns, error handling, validation, logging, security "
        "and testing expectations."
    )
    if hint:
        query += f" ({hint})"
    return query


def _file_label(cf: Any) -> str:
    """Human description of a file for the analysis prompt."""
    from shared.source_files import KIND_IAC, ROLE_ENTRY_POINT, display_language

    lang = display_language(cf.language)
    if cf.kind == KIND_IAC:
        return f"{lang} infrastructure file"
    if cf.role == ROLE_ENTRY_POINT:
        if cf.framework_hint == "aws-lambda":
            return f"{lang} AWS Lambda entry point"
        if cf.framework_hint:
            return f"{lang} entry point ({cf.framework_hint})"
        return f"{lang} entry point"
    return f"{lang} module"


def _group_files(files: List[Any]) -> List[List[Any]]:
    """Group classified files by (language, role, framework_hint).

    Groups are ordered by size descending, then by key, so output is
    deterministic. Files keep their input order inside a group.
    """
    groups: Dict[tuple, List[Any]] = {}
    for cf in files:
        groups.setdefault((cf.language, cf.role, cf.framework_hint), []).append(cf)
    ordered = sorted(
        groups.items(),
        key=lambda kv: (-len(kv[1]), kv[0][0] or "", kv[0][1] or "", kv[0][2] or ""),
    )
    return [members for _, members in ordered]


def _unread_detail(path: str, reason: str) -> str:
    return f"- `{path}`: not evaluated ({reason})"


def _evaluated_clause(n_read: int, n_total: int) -> str:
    """Code-computed coverage clause (ADR-032); empty when every file was read."""
    if n_read == n_total:
        return ""
    return f" ({n_read} of {n_total} changed files evaluated)"


def _reason_summary(reasons: List[str]) -> str:
    """Distinct reasons in first-seen order, joined for a NOT_EVALUATED message."""
    seen: List[str] = []
    for reason in reasons:
        if reason not in seen:
            seen.append(reason)
    return "; ".join(seen)


def _evaluate_files(
    files: List[Any],
    query_kb_lambda_name: str,
    usage_tracker: UsageTracker,
    *,
    repository: str,
    pr_number: int,
    workspace_ids: Optional[List[str]] = None,
    workspace_id: str = "",
    provider: str = "github",
    github_token: Optional[str] = None,
    ado_org: Optional[str] = None,
    ado_project: Optional[str] = None,
    ado_repo: Optional[str] = None,
    ado_access_token: Optional[str] = None,
    gitlab_access_token: Optional[str] = None,
    gitlab_base_url: Optional[str] = None,
    base_sha: Optional[str] = None,
    head_sha: Optional[str] = None,
) -> Dict[str, Any]:
    """Evaluate classified source/IaC files against retrieved standards.

    One KB query per (language, role, framework_hint) group, applied in group
    order up to ``max_files_per_check()`` files. Every file that is not read
    (over the cap, no standards for its group, diff unavailable, analysis
    failed) is listed in ``details`` with its reason. Returns
    ``{status, message, details, findings}``; all counts are computed here.
    """
    from shared.source_files import display_language, max_files_per_check

    cap = max_files_per_check()
    n_total = len(files)
    order = {id(cf): i for i, cf in enumerate(files)}
    unread: List[tuple] = []  # (input index, path, reason)
    details: List[str] = []
    findings: List[Dict[str, Any]] = []
    n_read = 0
    n_bad = 0
    budget = cap

    for group in _group_files(files):
        selected, over = group[:budget], group[budget:]
        budget -= len(selected)
        for cf in over:
            unread.append((order[id(cf)], cf.path, f"over the per-check file limit of {cap}"))
        if not selected:
            continue

        head = selected[0]
        role_label = _role_label(head)
        query = _standards_query(head.language, role_label, head.framework_hint)
        try:
            kb_result = query_knowledge_base(
                query_kb_lambda_name, query, top_k=5, workspace_ids=workspace_ids,
            )
        except Exception as e:
            logger.error(
                f"[adr-compliance] Standards query failed for "
                f"{display_language(head.language)} {role_label}: {str(e)}",
                exc_info=True,
            )
            for cf in selected:
                unread.append((order[id(cf)], cf.path, REASON_ANALYSIS_FAILED))
            continue

        if not kb_result.get("sources"):
            reason = f"no standards found for {display_language(head.language)} {role_label}"
            logger.info(f"[adr-compliance] {reason}; skipping {len(selected)} file(s)")
            for cf in selected:
                unread.append((order[id(cf)], cf.path, reason))
            continue

        standards = kb_result.get("answer", "")
        logger.info(
            f"[adr-compliance] Standards for {display_language(head.language)} "
            f"{role_label}: {standards}"
        )

        for cf in selected:
            try:
                file_diff = _fetch_file_diff(
                    provider=provider,
                    file_path=cf.path,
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
                logger.error(f"[adr-compliance] Diff unavailable for {cf.path}: {str(e)}")
                unread.append((order[id(cf)], cf.path, REASON_DIFF_UNAVAILABLE))
                continue

            try:
                analysis = analyze_code_with_claude(
                    cf.path, file_diff, standards, _file_label(cf), usage_tracker,
                    workspace_id=workspace_id,
                )
                if analysis.get("analysis_failed"):
                    raise RuntimeError(analysis.get("explanation", "analysis failed"))
                file_findings: List[Dict[str, Any]] = []
                if not analysis["compliant"]:
                    # Line-anchored inline findings. Non-compliant file == WARN
                    # verdict for this advisory check, so severity is "warning".
                    file_findings = _build_findings(cf.path, file_diff, analysis, "warning")
            except Exception as e:
                logger.error(
                    f"[adr-compliance] Analysis failed for {cf.path}: {str(e)}",
                    exc_info=True,
                )
                unread.append((order[id(cf)], cf.path, REASON_ANALYSIS_FAILED))
                continue

            n_read += 1
            if not analysis["compliant"]:
                n_bad += 1
                details.append(f"**{cf.path}**: {analysis['explanation']}")
                suggestions = analysis.get("suggestions") or []
                if suggestions:
                    details.append("  Suggestions:")
                    for suggestion in suggestions:
                        details.append(f"  - {suggestion}")
                findings.extend(file_findings)
            # Compliant files add no details -- keep output clean.

    unread.sort(key=lambda u: u[0])
    details.extend(_unread_detail(path, reason) for _, path, reason in unread)
    clause = _evaluated_clause(n_read, n_total)

    if n_bad:
        status = "WARN"  # advisory check
        message = f"Found compliance issues in {n_bad} of {n_read} evaluated files{clause}"
    elif n_read:
        status = "PASS"
        message = f"All evaluated files follow ADR standards{clause}"
    else:
        status = "NOT_EVALUATED"
        message = f"Not evaluated: {_reason_summary([r for _, _, r in unread])}"

    return {
        "status": status,
        "message": message,
        "details": details,
        "findings": findings,
    }


def check_adr_compliance(
    check_type: str,
    pr_number: int,
    repository: str,
    changed_files: List[str],
    query_kb_lambda_name: str,
    github_token_param: str,
    *,
    provider: str = "github",
    connection_id: str | None = None,
    ado_org: str | None = None,
    ado_project: str | None = None,
    ado_repo: str | None = None,
    classifier_config: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """
    ADR Compliance check handler (ADR-064).

    Classifies every changed file by path (``shared.source_files``, with the
    repo's ``classifier_config``), keeps source and infrastructure-as-code
    files in any language, groups them by (language, role, framework hint),
    retrieves standards for each group from the knowledge base, and asks
    Claude whether each file's diff follows them.

    Status: WARN when any evaluated file is non-compliant (advisory); PASS
    when at least one file was read and all were compliant; NOT_EVALUATED
    when no file was read. Files not read are listed in ``details`` with a
    fixed-vocabulary reason, and the message carries a code-computed
    "(N of M changed files evaluated)" clause when any were skipped.

    Provider-aware: on ``provider="github"`` fetches per-file diffs
    via GitHub's server-side unified-diff endpoint. On
    ``provider="azure_devops"`` / ``"gitlab"`` refreshes the customer's
    token, fetches PR head/base commit SHAs via
    ``shared.pr_metadata.fetch_pr_metadata``, then computes each
    file's diff client-side from base+head file bytes via
    ``shared.pr_diff.compute_file_diff``.
    """
    logger.info(
        f"[adr-compliance] Running ADR compliance check for PR #{pr_number} "
        f"(provider={provider})"
    )

    # Create usage tracker
    usage_tracker = UsageTracker()

    try:
        from shared.source_files import ClassifierConfig, classify_files, is_evaluable

        cfg = ClassifierConfig.from_dict(classifier_config)
        files = [cf for cf in classify_files(changed_files or [], cfg) if is_evaluable(cf)]
        if not files:
            return {
                "checkType": check_type,
                "status": "NOT_EVALUATED",
                "message": f"Not evaluated: {REASON_NO_EVALUABLE_FILES}",
                "details": [],
                "findings": [],
                "usage": usage_tracker,
            }

        # Provider-specific auth + PR context prep.
        github_token: Optional[str] = None
        ado_access_token: Optional[str] = None
        gitlab_access_token: Optional[str] = None
        gitlab_base_url: Optional[str] = None
        base_sha: Optional[str] = None
        head_sha: Optional[str] = None

        if provider == "github":
            github_token = get_github_token(github_token_param)
        elif provider == "azure_devops":
            # Late import so unit tests can load this module without
            # the shared/ package on sys.path at import time.
            from shared.pr_metadata import fetch_pr_metadata

            ado_access_token = refresh_ado_token(connection_id)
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

        # Resolve per-check retrieval scope. ADR_COMPLIANCE is a
        # "standards" check: walks the repo's workspace(s) + all
        # is_global workspaces so enterprise-tier ADRs apply.
        # See lambda/shared/pr_check_scope.py. Fail-soft on any
        # error (DDB access, missing table, etc.) -- retrieval falls
        # back to workspace-blind, matching pre-fix behavior.
        workspace_ids: Optional[List[str]] = None
        try:
            from shared.pr_check_scope import resolve_pr_check_workspace_scope
            workspace_ids = resolve_pr_check_workspace_scope(
                check_type=check_type, repo_name=repository,
                provider=provider,
            )
        except Exception as scope_exc:
            logger.warning(
                f"Could not resolve workspace scope for {check_type}: "
                f"{scope_exc}. Falling back to workspace-blind retrieval."
            )

        # Attribute PR-analyzer Bedrock spend to the PR repo's OWNING workspace
        # (the first repo-row owner for this provider), NOT the retrieval scope above (which
        # spans the repo's workspaces + all is_global). Fail-soft: "" ->
        # WS#SYSTEM (unattributed) rather than breaking the check.
        owning_ws = ""
        try:
            from shared.pr_check_scope import find_workspaces_for_repo
            owning_ws = (sorted(find_workspaces_for_repo(repository, provider=provider)) or [""])[0]
        except Exception as ws_exc:
            logger.warning(
                f"Could not resolve owning workspace for spend attribution: "
                f"{ws_exc}"
            )

        result = _evaluate_files(
            files, query_kb_lambda_name, usage_tracker,
            repository=repository,
            pr_number=pr_number,
            workspace_ids=workspace_ids,
            workspace_id=owning_ws,
            provider=provider,
            github_token=github_token,
            ado_org=ado_org, ado_project=ado_project, ado_repo=ado_repo,
            ado_access_token=ado_access_token,
            gitlab_access_token=gitlab_access_token,
            gitlab_base_url=gitlab_base_url,
            base_sha=base_sha, head_sha=head_sha,
        )

        return {
            "checkType": check_type,
            "status": result["status"],
            "message": result["message"],
            "details": result["details"],
            "findings": result.get("findings", []),
            "usage": usage_tracker,
        }

    except Exception as e:
        logger.error(f"[adr-compliance] Unexpected error: {str(e)}", exc_info=True)
        return {
            "checkType": check_type,
            "status": "WARN",
            "message": "ADR compliance check failed",
            "details": [
                "Could not complete automated analysis",
                "Please manually review code for ADR compliance",
                f"Error: {str(e)}"
            ],
            "findings": [],
            "usage": usage_tracker
        }
