# Lambda: Process PR Check

Worker Lambda that processes PR check jobs from SQS queue, routes to appropriate check handlers, and posts results as GitHub PR comments.

## Purpose

The process-pr-check Lambda function is the **worker** in the PR analysis system. It:

- **Consumes jobs** from SQS FIFO queue (`pr-checks-queue`)
- **Routes to check handlers** based on check type
- **Executes checks** using AI-based analysis (Claude via Bedrock)
- **Posts results** as GitHub PR comments
- **Stores results** in DynamoDB for tracking

## Trigger

- **SQS Event Source Mapping**: Automatically invoked when messages arrive in `pr-checks-queue`
- **Batch Size**: 1 (processes one check job at a time)
- **Partial Batch Failures**: Returns `batchItemFailures` for retry handling

## Input Schema

**SQS Message Body:**
```json
{
  "checkType": "ADR_COMPLIANCE",
  "pr_number": 123,
  "repository": "owner/repo",
  "changedFiles": ["lambda/new-handler/handler.py", "terraform/main.tf"],
  "classifier_config": {
    "source_roots": [],
    "exclude_patterns": [],
    "infra_dir": "terraform",
    "infra_tool": "terraform"
  }
}
```

**Validation:**
- `checkType` must be one of: `ADR_COMPLIANCE`, `README_FRESHNESS`, `TEST_COVERAGE`, `BREAKING_CHANGES`, `ARCHITECTURAL_DUPLICATION`, `LICENSE_COMPLIANCE`
- `pr_number` must be a positive integer
- `repository` must be in format `owner/repo`
- `changedFiles` must be an array of file paths
- `classifier_config` (alias `classifierConfig`) is optional: the repo's
  classifier settings from `.outcomeops.yaml`, built by analyze-pr. Absent,
  including on messages queued before the field existed, means classifier
  defaults. It is passed to every check except license compliance.

## Check Handlers

The Lambda routes to six specialized check handlers.

### Retrieval scope

Each check reads the knowledge base only within a workspace scope resolved per
repo from the workspaces table (`shared/pr_check_scope.py`, ADR-037):

| Check | Scope |
|---|---|
| ADR_COMPLIANCE, TEST_COVERAGE, LICENSE_COMPLIANCE | Read scope |
| ARCHITECTURAL_DUPLICATION | Read scope |
| BREAKING_CHANGES | Consumer scope (ADR-056 §5) |
| README_FRESHNESS | Repo's workspace(s) only |

The read scope is the repo's workspace(s), every `is_global` workspace, and every
workspace that allowed the repo's workspace to search it (its Sharing tab,
stored as `search_allowed_workspaces`). The repo's workspace is found from the
repo row for the PR's provider (GitHub, GitLab, or Azure DevOps). No workspace
id is configured; the resolved scope is logged once per check as
`[pr_check_scope] <check> scope for <provider>:<repo>: [ids]`.

### Files each check reads (ADR-064)

Every check except license compliance classifies the changed files with
`lambda/shared/source_files.py` (path only, one file at a time, so a polyglot
PR is handled per file) and reads the files it was triggered for. A check
never reports PASS over files it did not read:

- **Read at least one file:** PASS, WARN or FAIL over the files read. If any
  triggered file was not read, the message ends with
  `(N of M changed files evaluated)` and the details list each unread file as
  ``- `path`: not evaluated (reason)``.
- **Read none:** status `NOT_EVALUATED`, shown with the info glyph, message
  `Not evaluated: <reasons joined by "; ">`, and the same per-file lines.
- A failure while analyzing one file counts as that file not being read.
- Counts are computed in code, never by the model (ADR-032).

Reasons:

| Reason | Check |
|---|---|
| `no source or infrastructure files changed` | ADR compliance |
| `over the per-check file limit of {cap}` | ADR compliance, architectural duplication |
| `no standards found for {Language} {role label}` | ADR compliance |
| `diff unavailable` | ADR compliance, architectural duplication, README freshness |
| `analysis failed` | ADR compliance, breaking changes |
| `no entry points changed` | architectural duplication, breaking changes, test coverage |
| `no symbol-graph extractor for {Language}` | breaking changes |
| `symbol graph unavailable` | breaking changes |
| `no test convention known for {Language}` | test coverage |

Role labels: `entry points such as handlers, controllers and API endpoints`,
`modules and libraries`, `infrastructure as code`.

**Per-check file limit:** ADR compliance and architectural duplication read at
most `PR_CHECK_MAX_FILES_PER_CHECK` files per check (tfvar
`pr_check_max_files_per_check`, default 25). The rest are listed as over the
limit.

### 1. ADR Compliance (`adr_compliance.py`)

**Purpose:** Verify changed source and IaC files, in any language, follow the
standards in the knowledge base

**Analysis Method:**
- Groups the changed source and IaC files by language, role and framework
  hint (for example Python AWS Lambda entry points, Java Spring controllers,
  TypeScript modules, Terraform)
- Queries the knowledge base for each group's standards (for example "What are
  our coding standards for Java entry points such as handlers, controllers and
  API endpoints?"); a group with no standards found is listed as not evaluated
- Fetches the unified diff for each file from the provider API
- Uses Claude, with a language-neutral prompt, to judge each file against its
  group's standards
- Returns WARN "Found compliance issues in N of M evaluated files", PASS "All
  evaluated files follow ADR standards", or NOT_EVALUATED

**Dependencies:**
- Knowledge base (via query-kb Lambda)
- GitHub API (for file diffs)
- Bedrock Claude (for compliance analysis)

### 2. Architectural Duplication (`architectural_duplication.py`)

**Purpose:** Identify similar functionality across repositories that could be consolidated

**Analysis Method:**
- Evaluates added or modified entry points in every language (up to the
  per-check file limit)
- Summarizes PR functionality using Claude
- Queries the knowledge base for similar code within the read scope (not every
  workspace in the deployment), across every code-map summary type
  (`shared.retrieval.CODE_MAP_TYPES`), not only Python handler groups
- Uses Claude to compare PR summary with existing code
- Returns findings if duplicates detected

**Dependencies:**
- Knowledge base (via query-kb Lambda)
- GitHub API (for file diffs)
- Bedrock Claude (for summarization and comparison)

### 3. Breaking Changes (`breaking_changes.py`)

**Purpose:** Report changes to contracts that other repos depend on (ADR-054)

**Analysis Method:**
- Resolves the changed symbols on the base side of the diff from the symbol graph.
  The graph stores where each symbol starts, not where it ends, so an insertion
  whose added lines begin a new definition (per a parse of the head file) is a
  new sibling, not a change to the symbol above it
- Finds their callers and importers within the consumer scope; callers in the
  same repo are not consumers, because they ship in the same deploy
- For a consumer in another repo, compares the symbol's base signature (from the
  graph) with its head signature (the graph's extractor run on the head file):
  - Changed or removed signature: WARN naming the consuming repos
  - Body-only change: listed in the details as a behaviour change, no WARN
  - Signature that cannot be compared: WARN "could not compare signature,
    manual review" (fail closed). Go symbols compare once their repo has been
    re-ingested with signature extraction; rows written before that fail closed
- A symbol-graph consumer is never listed next to the heuristic's "safe to
  merge" wording
- If consumers cannot be determined at all, reports WARN "Consumer analysis
  incomplete - manual review required" rather than safe
- The low-confidence heuristic covers entry points and IaC in every language.
  It never claims safety on its own (ADR-054): with no symbol-graph coverage a
  PASS reads "No consumers found by the low-confidence heuristic (no
  symbol-graph coverage for these files)", and a symbol-graph PASS that relied
  on the heuristic for some files appends `(heuristic only for: <paths>)`
- Modules in a language with no symbol-graph extractor are listed as not
  evaluated

**Dependencies:**
- Symbol graph (DynamoDB, via `shared.symbol_graph_reader`)
- Symbol-graph extractor, bundled with this Lambda (for head signatures)
- Provider API (GitHub, GitLab, Azure DevOps) for diffs and head file content
- Knowledge base (via query-kb Lambda) for the supplementary, low-confidence
  entry-point and infrastructure consumer search (ADR-054 keeps it only as a
  supplement)

### 4. README Freshness (`readme_freshness.py`)

**Purpose:** Ensure the documentation covers new entry points and infrastructure changes

**Analysis Method:**
- Detects new entry points in any language (files absent at the PR base) and
  changed infrastructure files: anything under `infrastructure.directory`, plus
  IaC the classifier recognizes anywhere (Helm, Kubernetes, CloudFormation,
  Terraform)
- Returns PASS "No new handlers or infrastructure changes detected" when there
  is nothing to document, and NOT_EVALUATED ("diff unavailable") when a
  documentation change's diff cannot be read
- Treats any README file plus the repo's declared doc locations as documentation
- Uses Claude to judge whether the changed documentation covers the changes
- Returns WARN if no documentation changed, or the change looks inadequate

**Where it looks:** read from `.outcomeops.yaml` at the PR head, so a repo can
point the check at its own layout:

```yaml
ingestion:
  docs_paths: ["documents"]          # documentation (default: ["docs"])
  standards_paths: ["documents/adr"] # ADRs, also documentation (default: ["docs/adr"])
infrastructure:
  tool: "terraform"                  # for terraform only *.tf files count
  directory: "infra"                 # default: "terraform"
```

README files count anywhere in the repo. Without the file, the defaults apply.

**Dependencies:**
- Provider API (GitHub, GitLab, Azure DevOps) for the config file and doc diffs
- Bedrock Claude (for adequacy analysis)

### 5. Test Coverage (`test_coverage.py`)

**Purpose:** Verify changed entry points have corresponding test files

**Analysis Method:**
- Explicit `.outcomeops.yaml` `testing` patterns win when present
- Otherwise each changed entry point is checked with its own language's
  default test conventions: Python, Java, Kotlin, Scala, C#, TypeScript,
  JavaScript, Go, Ruby, PHP. An entry point in any other language is listed as
  `no test convention known for {Language}`
- Extracts the unit name from the path (e.g., `lambda/hello/handler.py` →
  `hello`, `OrderController.java` → `OrderController`) and looks for a matching
  test file among all test files in the repo
- Returns FAIL if tests are missing and either a testing ADR is cited
  (`(ADR-xxx violation)`) or `.outcomeops.yaml` `testing` config requires them
- Returns WARN ("N source file(s) missing tests expected by Java default
  conventions") when only the language's default conventions expect the test
- Returns NOT_EVALUATED if no entry point could be evaluated
- Cites an ADR only when a retrieved source is a testing ADR, never from the
  answer text, and does not quote a knowledge-base answer that says it has no
  testing standards

**Dependencies:**
- Provider API (for `.outcomeops.yaml` and the repo file list)
- Knowledge base (for the organization's testing standards)

### 6. License Compliance (`license_compliance.py`)

**Purpose:** Detect prohibited licenses, ensure copyright headers, and detect code similarity to copyrighted OSS per ADR-008

**Analysis Method (Tiered Approach):**

**Phase 1: License Header Detection (Always Runs)**
- Scans all source code files (.py, .js, .ts, .go, .java, etc.) for license text
- Detects prohibited licenses (GPL, AGPL, SSPL) using regex patterns
- Detects allowed licenses (MIT, Apache-2.0, BSD, ISC)
- Detects review-required licenses (LGPL, MPL)
- Checks new files for copyright headers
- Returns FAIL for prohibited licenses, WARN for review-required or missing copyright

**Phase 2: AI Code Similarity Detection (AI-Generated Code Only)**
- Filters to commits with "Generated with Claude Code" marker
- **Phase 2.1 (Quick Pattern Matching)**: Fast regex check for known GPL algorithm patterns (quicksort, B-tree, JWT validation, etc.)
  - If no pattern match → skip the Claude analysis entirely
  - If pattern match → proceed to Phase 2.2
- **Phase 2.2 (Claude Semantic Analysis)**: Deep similarity analysis
  - Asks Claude: "What problem does this code solve?"
  - Asks Claude: "Name 3 OSS projects that solve this similarly"
  - Analyzes similarity percentage, confidence level, matching patterns
  - Returns WARN for HIGH/MEDIUM confidence matches to GPL/AGPL/SSPL projects
- **Advisory-Only**: Always returns WARN (never FAIL) to allow human review

**Dependencies:**
- Knowledge base (via query-kb Lambda for ADR-008)
- GitHub API (for file diffs and commit metadata)
- Bedrock Claude (for license compliance analysis and code similarity detection)

**License Detection Patterns:**
- PROHIBITED (FAIL): GPL, GPLv2, GPLv3, AGPL, SSPL
- ALLOWED (PASS): MIT, Apache-2.0, BSD, ISC
- REVIEW REQUIRED (WARN): LGPL, MPL, Unknown, AI code similarity detected

**Copyright Header Format:**
```python
# Copyright 2024-2025 [Company Name]
# SPDX-License-Identifier: Apache-2.0
```

**Example Output (Phase 2 Triggered):**
```
License Compliance Check: WARN

Scanned 5 source files (3 AI-generated)

- src/auth/token_validator.py: Code similarity detected: 85% similar to jwt-auth-gpl (GPL-3.0) - HIGH confidence
- src/utils/cache.py: No prohibited licenses detected
- src/api/routes.py: New file missing copyright header
```

## Processing Flow

```
SQS Message
     ↓
Parse & Validate (CheckJob schema)
     ↓
Route to Check Handler
     ↓
Execute Check (may call Claude, KB, GitHub)
     ↓
Build CheckResult
     ↓
Store in DynamoDB (initial)
     ↓
Post to GitHub as PR Comment
     ↓
Update DynamoDB with Comment URL
     ↓
Return Success (or batchItemFailures)
```

## GitHub Integration

### Authentication
GitHub Personal Access Token retrieved from SSM Parameter Store:
- Parameter: `/{environment}/{app_name}/github/token`
- Scope required: `repo` (read access for diffs, write for comments)

### API Endpoints Used

**Fetch file diff:**
```
GET /repos/{owner}/{repo}/compare/{base_sha}...{head_sha}
```

**Fetch README diff:**
```
GET /repos/{owner}/{repo}/compare/{base}...{head}
```

**Post comment:**
```
POST /repos/{owner}/{repo}/issues/{pr_number}/comments
```

### Example PR Comments

**PASS:**
```markdown
:white_check_mark: **ADR COMPLIANCE**: All evaluated files follow ADR standards

**Details:**
lambda/new-handler/handler.py: Uses Pydantic schemas
terraform/main.tf: Follows infrastructure conventions

_Check completed at 2025-01-15T10:00:00Z_
```

**WARN:**
```markdown
:warning: **README FRESHNESS**: Documentation not updated

**Details:**
Infrastructure files changed (1 file(s)) but no documentation was updated (looked in README files or docs/, docs/adr/).

_Check completed at 2025-01-15T10:00:00Z_
```

**NOT_EVALUATED:**
```markdown
:information_source: **ADR COMPLIANCE**: Not evaluated: no standards found for Rust modules and libraries

**Details:**
- `src/parser.rs`: not evaluated (no standards found for Rust modules and libraries)

_Check completed at 2025-01-15T10:00:00Z_
```

**WARN (partial read):** ADR compliance is advisory, so its findings are WARN, not FAIL.
```markdown
:warning: **ADR COMPLIANCE**: Found compliance issues in 2 of 2 evaluated files (2 of 3 changed files evaluated)

**Details:**
lambda/new-handler/handler.py: Missing Pydantic schema validation
terraform/main.tf: Does not follow naming conventions
- `src/parser.rs`: not evaluated (no standards found for Rust modules and libraries)

_Check completed at 2025-01-15T10:00:00Z_
```

## DynamoDB Storage

**Check results stored in code-maps table:**

```json
{
  "PK": "PR#123",
  "SK": "CHECK#adr_compliance",
  "checkType": "ADR_COMPLIANCE",
  "status": "PASS",
  "message": "All evaluated files follow ADR standards",
  "details": ["Handler uses Pydantic schemas"],
  "timestamp": "2025-01-15T10:00:00Z",
  "commentUrl": "https://github.com/owner/repo/pull/123#issuecomment-456"
}
```

`status` is one of `PASS`, `WARN`, `FAIL`, `NOT_EVALUATED`.

**Access pattern:**
- Query all check results for a PR: `PK = "PR#123" AND SK BEGINS_WITH "CHECK#"`
- Query specific check result: `PK = "PR#123" AND SK = "CHECK#adr_compliance"`

## Error Handling

**Partial Batch Failures:**
- Failed messages returned in `batchItemFailures`
- SQS automatically retries failed messages
- After 3 retries, messages sent to DLQ

**Error Types:**
- **ValidationError**: Invalid SQS message format
- **ClientError**: AWS service errors (SSM, DynamoDB, Lambda invoke)
- **Exception**: Check execution errors (GitHub API, Bedrock)

**All errors include:**
- Full stack traces in CloudWatch logs
- SQS message ID for tracing
- Check type and PR number for context

## Dependencies

**Python packages:**
- **boto3**: AWS SDK for SSM, DynamoDB, Lambda, Bedrock
- **requests**: GitHub API HTTP client
- **pydantic**: Schema validation

See `lambda/process-pr-check/requirements.txt` for full dependency list.

**AWS Resources:**
- **SSM Parameter Store**: GitHub token
- **DynamoDB**: Check result storage
- **SQS**: Job queue (event source)
- **Lambda**: query-kb invocation
- **Bedrock**: Claude Sonnet 4.5

## CloudWatch Logs

All logs written to: `/aws/lambda/{environment}-{app_name}-process-pr-check`

**Log examples:**

```
INFO - Processing check job: ADR_COMPLIANCE for PR #123
INFO - Running ADR compliance check for PR #123
INFO - Querying KB for ADR standards: "Lambda handler development standards"
INFO - Fetching PR diff from GitHub for 2 files
INFO - Analyzing code with Claude Sonnet 4.5
INFO - Stored check result: PR#123 / CHECK#adr_compliance
INFO - Posted comment to PR #123 in owner/repo
INFO - Check complete: PASS - All evaluated files follow ADR standards
INFO - Successfully processed job: ADR_COMPLIANCE for PR #123
```

## IAM Permissions

**Required permissions:**
- **DynamoDB**: `PutItem`, `UpdateItem`, `GetItem`, `Query` (code-maps table)
- **SSM**: `GetParameter` (GitHub token)
- **KMS**: `Decrypt` (encrypted SSM parameters)
- **Bedrock**: `InvokeModel` (Claude Sonnet 4.5)
- **Lambda**: `InvokeFunction` (query-kb Lambda)
- **SQS**: `ReceiveMessage`, `DeleteMessage`, `GetQueueAttributes` (pr-checks-queue)

## Testing

Comprehensive test suite with 17 unit tests covering:
- Pydantic schema validation (CheckJob, CheckResult)
- GitHub token retrieval from SSM
- GitHub PR comment posting
- DynamoDB result storage
- Check routing logic
- End-to-end job processing
- SQS event handling (success, failures, multiple messages)

Run tests:
```bash
cd lambda/tests
../../venv/bin/python3.12 -m pytest unit/test_process_pr_check.py -v
```

## Performance Considerations

**Timeout:** 10 minutes
- ADR compliance check: ~30-60 seconds per file
- Architectural duplication: ~60-90 seconds (two Claude calls)
- Other checks: ~10-30 seconds

**Memory:** 1024 MB
- Higher memory for Bedrock API calls
- Concurrent HTTP requests to GitHub API

**Concurrency:**
- SQS FIFO ensures ordered processing per PR
- Batch size = 1 (one check at a time)
- Multiple workers can process different PRs concurrently

## Future Enhancements

- [ ] Parallel check execution within a single PR
- [ ] Check result caching to avoid duplicate work
- [ ] Configurable check thresholds via SSM parameters
- [ ] Check result aggregation (overall PR status)
- [ ] Webhooks for external integrations
- [ ] Performance metrics and optimization

## Related Documentation

- [Lambda: Analyze PR](lambda-analyze-pr.md) - Orchestrator that creates check jobs
- [Lambda: Query KB](lambda-query-kb.md) - RAG pipeline used by ADR compliance check
- [Architecture Overview](architecture.md) - System design and data flows
- [ADR-002: Development Workflow](adr/ADR-002-development-workflow.md) - PR analysis workflow
- [ADR-005: Testing Standards](adr/ADR-005-testing-standards.md) - Test patterns

<!-- Confluence sync -->
