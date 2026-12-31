# OutcomeOps: an organizational knowledge layer for your code

[![Quality Gate Status](https://sonarcloud.io/api/project_badges/measure?project=bcarpio_outcome-ops-ai-assist&metric=alert_status)](https://sonarcloud.io/summary/new_code?id=bcarpio_outcome-ops-ai-assist)
[![Coverage](https://sonarcloud.io/api/project_badges/measure?project=bcarpio_outcome-ops-ai-assist&metric=coverage)](https://sonarcloud.io/summary/new_code?id=bcarpio_outcome-ops-ai-assist)
[![Maintainability Rating](https://sonarcloud.io/api/project_badges/measure?project=bcarpio_outcome-ops-ai-assist&metric=sqale_rating)](https://sonarcloud.io/summary/new_code?id=bcarpio_outcome-ops-ai-assist)
[![Security Rating](https://sonarcloud.io/api/project_badges/measure?project=bcarpio_outcome-ops-ai-assist&metric=security_rating)](https://sonarcloud.io/summary/new_code?id=bcarpio_outcome-ops-ai-assist)
[![Reliability Rating](https://sonarcloud.io/api/project_badges/measure?project=bcarpio_outcome-ops-ai-assist&metric=reliability_rating)](https://sonarcloud.io/summary/new_code?id=bcarpio_outcome-ops-ai-assist)
[![CI/CD](https://github.com/bcarpio/outcome-ops-ai-assist/actions/workflows/cicd.yml/badge.svg)](https://github.com/bcarpio/outcome-ops-ai-assist/actions/workflows/cicd.yml)
[![Python 3.12](https://img.shields.io/badge/python-3.12-blue.svg)](https://www.python.org/downloads/)
[![License: Apache 2.0](https://img.shields.io/badge/License-Apache%202.0-blue.svg)](LICENSE)

**OutcomeOps AI Assist** answers questions about how your systems actually work: what
calls this code across your repos, which services talk to each other, which repo already
does this, and what breaks if you change it. It indexes your repositories alongside sources
like Confluence, Jira and SharePoint, and cites where each answer came from. In chat, when
it finds the docs and the code disagreeing on a specific value, it goes with the code and
says the docs are out of date.
The same knowledge powers pull request review against your ADRs, ticket-to-PR code
generation, and an MCP server for your own coding agents. It runs entirely in your AWS
account.

The platform is **open source under the [Apache License 2.0](LICENSE)**; see
[CONTRIBUTING.md](CONTRIBUTING.md) to get involved. Security reports go through
[SECURITY.md](SECURITY.md).

> **Trademark:** "OutcomeOps" and the OutcomeOps logo are trademarks of OutcomeOps LLC.
> The Apache-2.0 license grants no trademark rights, so forks and derivatives must use a
> different name.

---

## The Organizational Intelligence Layer

OutcomeOps is the knowledge layer underneath the AI tools your teams use: your ADRs,
standards, and code from 14 source integrations, anchored to the current state of the
code, with retrievals cited and interactions audited in your own AWS account. PR review,
chat, code generation, and your own coding agents all draw on the same layer.

**Global workspaces** hold standards that apply across the organization. Only an org admin
can create a workspace or mark one global. Once a workspace is global, any signed-in user
can read it without a grant: every PR check except README freshness includes it, any user
can select it in chat, and MCP searches include it by default
([ADR-037](docs/adr/ADR-037-workspace-scope-is-bidirectional.md)).

<p align="center">
  <a href="https://www.outcomeops.ai/videos/intelligence-layer.mp4">
    <img src="docs/images/intelligence-layer-play.jpg" alt="What a Good Organizational Intelligence Layer Looks Like (5 Pillars)" width="80%">
  </a>
  <br>
  <b>Watch: What a Good Organizational Intelligence Layer Looks Like (5 Pillars)</b>
</p>

---

## See It in Action

<table>
  <tr>
    <td width="50%" align="center">
      <a href="https://www.youtube.com/watch?v=WwUy339C_q0">
        <img src="docs/images/demo-org-intelligence-play.jpg" alt="OutcomeOps Demo: Organizational Intelligence Across Your Codebase" width="100%">
      </a>
      <br>
      <b>Watch: Organizational Intelligence Across Your Codebase</b>
    </td>
    <td width="50%" align="center">
      <a href="https://www.youtube.com/watch?v=RpCEbzA0_Zs">
        <img src="docs/images/demo-infosec-play.jpg" alt="Audit. Cost. Control. Why InfoSec Picks OutcomeOps" width="100%">
      </a>
      <br>
      <b>Watch: Audit. Cost. Control. Why InfoSec Picks OutcomeOps</b>
    </td>
  </tr>
</table>

More walkthroughs on the [OutcomeOps YouTube channel](https://www.youtube.com/@OutcomeOps).

### Pull Request Review

Every pull request opened from a branch of this repository is reviewed by OutcomeOps itself, against the repo's own ADRs. Pull requests from forks are not, because GitHub withholds the repository secrets the review workflow needs to reach AWS:

<p align="center">
  <a href="https://github.com/bcarpio/outcome-ops-ai-assist/pull/19">
    <img src="docs/images/pr-review-license-compliance.png" alt="OutcomeOps PR review: License Compliance check returns WARN, citing ADR-008" width="760">
  </a>
</p>

A real review, quoted verbatim: the license check reads the repo's ADR-008 and decides a missing copyright header on a Markdown doc is a WARN, not a FAIL. [See the pull request](https://github.com/bcarpio/outcome-ops-ai-assist/pull/19).

---

## How OutcomeOps Works

**1. Ingest.** Repositories and sources (Confluence, Jira, SharePoint and the other
integrations) sync into a workspace. By default, personal data is redacted before anything is embedded.

**2. Code maps and the symbol graph.** An AI-written summary is stored for each code unit:
what it does, what it depends on, and how it talks to other services. Definitions, calls,
imports and interface implementations are extracted into a symbol graph.

**3. Retrieval.** Vector search plus Cohere Rerank finds the relevant ADRs, docs and code
maps. Structural questions ("who calls this?") are answered from the symbol graph and
cited at file and line.

**4. Surfaces.** Chat, the MCP server, pull request review against your ADRs, and code
generation from a labeled GitHub issue or Jira story all use the same retrieval.

[See detailed architecture →](docs/architecture.md)

---

## Beyond Vector Search

Vector search is good at "how do we usually do this?" It cannot reliably answer "what breaks if I change this function?", and on its own it does nothing to keep personal data out of the model's context. OutcomeOps adds two layers for that.

**A symbol graph for exact answers.** While generating code-maps, OutcomeOps extracts every definition, call, import, and interface implementation into a symbol graph stored in DynamoDB. Structural questions are answered from the graph, not from text similarity:
- `callers`, `importers`, `implementers`, and `definitions` of a symbol, each with file path and line
- References resolve across repositories, so a consumer in another repo, or in a workspace that was granted access, is found too ([ADR-055](docs/adr/ADR-055-symbol-graph-cross-module-resolution.md), [ADR-056](docs/adr/ADR-056-cross-repo-symbol-resolution.md))
- The pull-request breaking-changes check uses it to list the consumers it can resolve in other repos
- Chat, code generation, and PR review query the graph alongside vector search, and the same lookups are available as MCP tools (`find_callers`, `find_importers`, `find_implementers`, `find_definitions`)
- When there are no callers, the answer is an empty list, not a guess

**PII redaction at ingest.** Before a document is embedded, Amazon Comprehend `DetectPiiEntities` runs inside your AWS account and replaces names, Social Security numbers, phone numbers, account numbers, and other personal identifiers with `[REDACTED:TYPE]` placeholders. In a `STRICT` workspace (the default), the vector store, and every chunk retrieved from it, holds only the redacted text ([ADR-051](docs/adr/ADR-051-pii-redaction-at-ingest.md)).
- Technical identifiers developers need (URLs, IP addresses, MAC addresses, timestamps) are kept by default; the skip list is the `pii_redaction_skip_types` tfvar
- Every workspace is `STRICT` by default. An admin can set one to `NONE` (for example HR or support content where redaction defeats the purpose), and that change is written to the audit log with the old and new mode
- `pii_redaction_enabled` is the org-wide kill switch
- With `audit_stream_export_enabled`, the audit log streams through Kinesis as OCSF v1.3.0 events to your SIEM
- Redaction covers what is stored in the vector index. Source code is read as written wherever exact code matters: code-map generation, PR checks, code generation, chat's source-line citations and `read_source`. The raw source copy in your S3 bucket is also left unredacted. So a name or ID hardcoded in a source file can reach the model; this is a deliberate tradeoff for working from the real code ([ADR-051](docs/adr/ADR-051-pii-redaction-at-ingest.md))

---

## Limits

- AWS only.
- Bedrock usage costs money; see [Cost Estimation](docs/deployment-guide.md#cost-estimation).
- The symbol graph covers code dependencies: definitions, imports, calls and interface
  implementations. It does not yet model runtime coupling through queues, events or HTTP
  ([ADR-054](docs/adr/ADR-054-breaking-change-detection-by-dependency-plane.md)), so
  questions about which services talk to each other are answered from the code maps by
  retrieval, not from graph edges.
- ABAP definitions and references are in the graph, but ABAP has no resolver, so its
  references are not bound to their definitions, within a repo or across repos.
- Chat checks its answers against source lines; the MCP search tools do not yet
  ([#67](https://github.com/bcarpio/outcome-ops-ai-assist/issues/67)).

---

## Get Started

**Prerequisites:**
- GitHub repo with some code
- AWS account (for Lambda deployment)
- ADRs or architectural docs (see [Getting Started with ADRs](docs/getting-started-with-adrs.md))
- AWS CLI v2, Terraform 1.5+, and Docker installed
- See [Getting Started](docs/getting-started.md) for the full prerequisite
  list (VPC, domain/cert, Azure AD). The chat UI and MCP server deploy by
  default and need all three; for a headless deploy (CLI and PR checks
  only) set both `deploy_ui = false` and `mcp_server_enabled = false`.

**Ready to get started?**

OutcomeOps is open source under the [Apache License 2.0](LICENSE). Clone the repo and deploy it into your own AWS account, no license or sign-up required.

A first deployment takes roughly 30 to 45 minutes (most of it building the Lambda layers and container images, see [Getting Started](docs/getting-started.md)):
- Deploy infrastructure to your AWS account
- For code generation from GitHub issues, add a repo webhook ([Configure the code-generation trigger](docs/getting-started.md#configure-the-code-generation-trigger))
- For pull request review, add the CI workflow, which calls the analyzer over OIDC with no public webhook ([Trigger PR analysis](docs/getting-started.md#trigger-pr-analysis-ci-no-public-webhook))
- Create a test issue with the label "approved-for-generation" and watch OutcomeOps open a PR

**New to ADRs?** [Start here →](docs/getting-started-with-adrs.md)


---

## OutcomeOps vs Other AI Coding Tools

**GitHub Copilot, Cursor, Claude Code:** they can search and index code, including across
several repos if you set that up. They don't keep a written map of what every repo does,
linked to a cross-repo symbol graph.

**OutcomeOps:** keeps that map. It writes a code map for every repo, links code
dependencies across repos in a symbol graph (Python, TypeScript, Java, C# and Go), and
serves both to those same tools over MCP.

---

## Who Built This

OutcomeOps was created by Brian Carpio, who previously built:

- **Golden Pipelines (2014)** - Took deployment from 6 weeks → 1 week at Aetna
- **AWS ProServe** - Led largest Healthcare & Life Sciences engagement in ProServe history
- **Platform Engineering** - Before it had a name, building self-service infrastructure at Pearson (2012), Aetna (2014), Comcast (2018)

OutcomeOps applies the same playbook to AI-assisted development:
- Make the easy path the right path
- Bake standards into infrastructure
- Create velocity through automation
- **This is golden pipelines for code generation**

[Read the full story →](docs/backstory.md)

---

## Documentation

**Getting Started**
- [Getting Started Guide](docs/getting-started.md) - Prerequisites, setup, first steps
- [Getting Started with ADRs](docs/getting-started-with-adrs.md) - Learn about Architecture Decision Records

**Core Documentation**
- [Architecture Overview](docs/architecture.md) - System design and data flows
- [Technical Reference](docs/technical-reference.md) - Detailed technical documentation
- [CLI Usage Guide](docs/cli-usage.md) - Using the outcome-ops-assist CLI
- [Deployment Guide](docs/deployment-guide.md) - Operations and troubleshooting

**Integrations**
- [OutcomeOps MCP Server](docs/mcp-server.md) - Connect Claude Code, VS Code, and other MCP clients
- [SonarQube MCP Server](docs/sonarqube-mcp.md) - Code quality and security tools via MCP

**Compliance**
- [AI Disclosure Modal](docs/ai-disclosure-modal.md) - Pre-use AI transparency notice for regulatory compliance

**Lambda Documentation**
- [Lambda: Query KB](docs/lambda-query-kb.md) - RAG orchestrator (vector search + reranking + answer generation)
- [Lambda: Ask Claude](docs/lambda-ask-claude.md) - RAG answer generation
- [Lambda: Generate Code](docs/lambda-generate-code.md) - AI-powered code generation from issues
- [Lambda: Analyze PR](docs/lambda-analyze-pr.md) - PR analysis orchestration
- [Lambda: Process PR Check](docs/lambda-process-pr-check.md) - PR check worker
- [Lambda: Run Tests](docs/lambda-run-tests.md) - Executes `make test` for generated branches

**Architecture Decision Records**
- [ADR-001: Creating ADRs](docs/adr/ADR-001-create-adrs.md) - How to document architectural decisions
- [ADR Template](docs/adr/TEMPLATE.md) - Template for new ADRs

**For Developers**
- [Contributing](CONTRIBUTING.md) - Setup, conventions, and how the backlog works
- [Backlog (GitHub Issues)](https://github.com/bcarpio/outcome-ops-ai-assist/issues) - Planned work, follow-ups and tracked debt ([ADR-062](docs/adr/ADR-062-backlog-in-github-issues.md))
- [Claude Guidance](CLAUDE.md) - AI assistant development best practices
- [Backstory](docs/backstory.md) - Why OutcomeOps exists

---

## Resources

**Ready to deploy OutcomeOps?**

- **[Learn the Methodology](https://www.outcomeops.ai)** - Understand the OutcomeOps approach
- **[YouTube Channel](https://www.youtube.com/@OutcomeOps)** - Demos and walkthroughs
- **[Learn ADRs](docs/getting-started-with-adrs.md)** - New to Architecture Decision Records?
- **[Technical Documentation](docs/getting-started.md)** - Deployment and implementation guide
- **[Contributing](CONTRIBUTING.md)** - How to get involved
- **Questions & Support** - open an [issue or discussion](https://github.com/bcarpio/outcome-ops-ai-assist/issues)

---

**Built for engineering velocity.**

Outcome-driven development. Infrastructure by code. Engineering outcomes by AI. Your vision, automated execution.

