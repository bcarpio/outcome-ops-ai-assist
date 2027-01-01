# ADR-064: PR checks classify every changed file by language and role, and never pass over files they did not read

## Status: Accepted

Date: 2026-12-31. Issue: [#77](https://github.com/bcarpio/outcome-ops-ai-assist/issues/77).

## Context

A PR that changed only Java, C# or TypeScript files could get a PASS from the
ADR compliance check without a single file being read. The checks had drifted
apart on which files they cared about:

- **analyze-pr** triggered checks per repo backend (`.outcomeops.yaml`
  `code_generation.backend`), so a Java or TypeScript repo did queue the ADR
  compliance check for its source files.
- **ADR compliance** then read only `lambda/*/handler.py` and `terraform/*.tf`.
  Every other changed file was filtered out, the check had nothing to judge,
  and it reported PASS.
- **Architectural duplication** searched the knowledge base only for
  `handler-group-summary` documents. The Java, Go and C# backends write their
  entry points under other summary types, so a duplicate Spring controller
  could not be found.
- **README freshness** counted only new `lambda/*/handler.py` files as new
  handlers.
- **Test coverage** picked one set of default test conventions per repo from
  `code_generation.backend` (Python, Java, TypeScript or Go), so a polyglot
  PR was judged by one language's conventions.
- **Breaking changes** ran its low-confidence heuristic only on
  `lambda/*/handler.py` and `terraform/*.tf` files, and its knowledge-base result filter kept only
  `handler-group-summary` results, so code-map summaries for other languages
  and for infrastructure were dropped before they were looked at.
- **Code-map retrieval lanes**: `shared.retrieval.CODE_MAP_TYPES` did not list
  the TypeScript `api-routes`, `frontend`, `config` and `frontend-types`
  summaries, the React backend's component, context, hook, page, state,
  storybook, style, type and utility summaries, or the C# `controllers` and
  `domain` summaries. Retrieval drops any summary type that is in neither
  lane, so those summaries were written at ingest and never returned in chat,
  query-kb, MCP or PR checks.

Each check was written for the Python Lambda and Terraform layout this repo
uses. The platform is meant to review repos in any language (ADR-007), and a
PASS over files nobody read is a false statement, which ADR-032 forbids for
counts and which applies equally to verdicts.

## Decision

### Key Points

1. **One path-only classifier decides what each changed file is.**
   `lambda/shared/source_files.py` returns, for a repository-relative path,
   the file's language, its kind (`source`, `test`, `iac`, `docs`, `config`,
   `vendored`, `other`) and, for source files, its role (`entry_point` or
   `module`), plus an optional framework hint (`aws-lambda`, `spring`,
   `aspnet`, `go-main`). It reads no file content. It classifies each file on
   its own, so a polyglot repo is handled file by file. analyze-pr uses it to
   decide which checks to queue, and every check except license compliance
   uses it to decide which files to read. Rule order, first match wins:
   `exclude_patterns`, vendored or generated, test, infrastructure as code,
   docs, config, source.

2. **Standards are retrieved per language and role, never hardcoded.** ADR
   compliance groups the files it reads by (language, role, framework hint)
   and asks the knowledge base for the standards of each group, for example
   "What are our coding standards for Java entry points such as handlers,
   controllers and API endpoints?". The existing Python Lambda and Terraform
   queries are unchanged. The analysis prompt is language-neutral. Routing a
   file (which language, test or not, entry point or not) is workflow logic and
   lives in code; what the file must comply with always comes from the
   knowledge base (ADR-007). No language-specific compliance rule is added to
   code or prompts.

3. **A check reads the files it was triggered for, or says which it did not
   read.** This is the invariant every check follows:
   - If it read at least one file, it gives its verdict (PASS, WARN, FAIL) over
     the files it read. If any triggered file was not read, the message ends
     with ` ({n_read} of {n_total} changed files evaluated)` and the details
     carry one line per unread file: ``- `{path}`: not evaluated ({reason})``.
   - If it read none, the status is `NOT_EVALUATED` (rendered with the info
     glyph), the message is `Not evaluated: {reasons joined by "; "}`, and the
     same per-file lines follow. It is never PASS.
   - A failure while analyzing one file counts as that file not being read. It
     never leaves the check at PASS on its own.
   - Every count in these messages is computed in code, never by the model
     (ADR-032).

   The reasons are a fixed vocabulary:

   | Reason | Used by |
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

   The role labels are `entry points such as handlers, controllers and API
   endpoints`, `modules and libraries` and `infrastructure as code`.

4. **A per-check file limit bounds cost.** The tfvar
   `pr_check_max_files_per_check` (default 25, minimum 1) reaches
   process-pr-check as `PR_CHECK_MAX_FILES_PER_CHECK`. ADR compliance and
   architectural duplication read at most that many files per check; the rest
   are listed as `over the per-check file limit of {cap}`.

5. **`.outcomeops.yaml` feeds the classifier instead of gating checks.**
   `code_generation.backend` no longer decides which checks run; analyze-pr
   still reads it for logging. `code_generation.source_roots`,
   `code_generation.exclude_patterns`, `infrastructure.directory` and
   `infrastructure.tool` are passed to the classifier. `exclude_patterns`
   force a file to `other`; `source_roots` only widen classification and never
   narrow it. analyze-pr sends these settings on every check job as the
   optional field `classifier_config` (alias `classifierConfig`); a job without
   it, including one queued before the field existed, uses the defaults.

6. **Every code-map summary type has a retrieval lane, enforced by a test.**
   The 15 missing summary types were added to `CODE_MAP_TYPES`.
   `lambda/tests/unit/test_shared_retrieval_lane_types.py` reads the batch
   types every code-map backend emits and fails when one has no lane, so a new
   language or batch type cannot ship with summaries nobody can retrieve.

### What each check does now

- **analyze-pr triggers, per changed file:** ADR compliance on source or IaC;
  README freshness on source or IaC (a docs-only change has nothing new to
  document and queues no check); test coverage on entry points;
  breaking changes on modified or removed source or IaC; architectural
  duplication on added or modified entry points. License compliance is
  unchanged.
- **ADR compliance:** WARN "Found compliance issues in {n_bad} of {n_read}
  evaluated files", or PASS "All evaluated files follow ADR standards", with
  the evaluated clause when some files were not read. A group with no
  standards in the knowledge base is listed as `no standards found for ...`.
- **Architectural duplication:** evaluates entry points in every language and
  searches every code-map type in `CODE_MAP_TYPES`.
- **README freshness:** a new entry point in any language is a documentation
  trigger, and so is any IaC the classifier recognizes (Helm, Kubernetes,
  CloudFormation, Terraform outside the configured infrastructure directory),
  not only files under `infrastructure.directory`. "No new handlers or infrastructure changes detected" stays a PASS
  when there is nothing to document. A documentation change whose diff cannot
  be read is `NOT_EVALUATED` (`diff unavailable`).
- **Breaking changes:** the heuristic plane covers entry points and IaC in
  every language and retrieves entry-point and infrastructure summaries from
  every backend. The heuristic never claims safety on its own (ADR-054): with
  no symbol-graph coverage the PASS reads "No consumers found by the
  low-confidence heuristic (no symbol-graph coverage for these files)", and a
  symbol-graph PASS that also relied on the heuristic for some files appends
  ` (heuristic only for: {paths})`. When consumers cannot be determined the
  check stays WARN "Consumer analysis incomplete - manual review required".
- **Test coverage:** explicit `.outcomeops.yaml` `testing` settings still win.
  Otherwise each changed entry point is checked with its own language's
  default conventions (Python, Java, Kotlin, Scala, C#, TypeScript,
  JavaScript, Go, Ruby, PHP). An entry point in another language is listed as
  `no test convention known for {Language}`. The old "skipped - no testing
  configuration found" WARN is gone.

## Consequences

### Positive

- A PR in any supported language is reviewed against that language's
  standards, or the result says plainly that it was not.
- A PASS means the check read files and found nothing wrong. It never stands
  in for "found nothing to read".
- A language whose standards are missing from the knowledge base shows
  `no standards found for {Language} ...` in the result. That is the signal
  for the owning team to write them, and the fix is an ADR, not a code change.
- One classifier replaces a separate set of path filters in each check, so a
  new language is added in one place.
- Code-map summaries that were written but never retrievable now reach chat,
  query-kb, MCP and PR checks.

### Tradeoffs

- More model calls per PR: ADR compliance now reads files it used to skip.
  The per-check limit bounds this; a PR over the limit gets a partial result
  that names the files it did not read.
- Classification is by path only. A `.yaml` file outside the known IaC
  locations (Helm charts, CloudFormation or `cfn` directories, Kubernetes
  manifest directories, the configured infrastructure directory) is config
  and is not reviewed as IaC. An entry point that does not follow its
  language's naming convention is reviewed as a module. Repos with unusual
  layouts can use `source_roots`, `exclude_patterns` and
  `infrastructure.directory` to adjust.
- `NOT_EVALUATED` is a new status that readers of check results must handle.
  Only process-pr-check reads stored check statuses today.

## Implementation

### Starting today

1. `lambda/shared/source_files.py`: the classifier, `ClassifierConfig`, and
   `max_files_per_check()`.
2. `lambda/analyze-pr/handler.py`: per-file triggers from the classifier;
   `classifier_config` on every check job.
3. `lambda/process-pr-check/handler.py`: `CheckStatus.NOT_EVALUATED`, the
   `classifier_config` job field, passed to every check except license
   compliance.
4. `lambda/process-pr-check/check_handlers/`: each check follows the
   invariant in Decision 3.
5. `lambda/shared/retrieval.py`: the 15 summary types added to
   `CODE_MAP_TYPES`, with the lane test.
6. `terraform/variables.tf`: `pr_check_max_files_per_check`.

### Next phases

- A language with no symbol-graph extractor still gets only the heuristic in
  breaking changes; adding an extractor closes that gap (ADR-054).
- Languages with no default test convention (for example Rust, C, C++,
  Swift) are reported as not evaluated by test coverage until a repo sets
  `testing` in `.outcomeops.yaml` or a default is added.

## Related ADRs

- ADR-007: Documentation-driven decisions (routing in code, standards in the
  knowledge base).
- ADR-031: Line-citation grounding (synthesis does not compute totals).
- ADR-032: List completeness contract (counts come from code; no silent
  omission).
- ADR-033: Dual-channel retrieval (the code-map and doc lanes).
- ADR-054: Breaking-change detection by dependency plane (the heuristic is a
  supplement and never claims safety alone).

## References

- `lambda/shared/source_files.py`
- `lambda/analyze-pr/handler.py` (`parse_changed_files`)
- `lambda/process-pr-check/check_handlers/adr_compliance.py`,
  `architectural_duplication.py`, `breaking_changes.py`,
  `readme_freshness.py`, `test_coverage.py`
- `lambda/tests/unit/test_shared_source_files.py`,
  `lambda/tests/unit/test_shared_retrieval_lane_types.py`

Version History:

- v1.0 (2026-12-31): Initial decision.
