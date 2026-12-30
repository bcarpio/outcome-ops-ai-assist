# Technical Reference

Complete technical documentation for OutcomeOps AI Assist system internals, deployment, and operations.

## Table of Contents

- [Tech Stack](#tech-stack)
- [Project Structure](#project-structure)
- [Core Features](#core-features)
- [Repository Configuration (.outcomeops.yaml)](#repository-configuration-outcomeopsyaml)
- [Environment Configuration](#environment-configuration)
- [Resource Tagging](#resource-tagging)
- [Deployment](#deployment)
- [Monitoring](#monitoring)
- [Testing](#testing)
- [Solo Developer Workflow](#solo-developer-workflow)
- [Common Tasks](#common-tasks)
- [Troubleshooting](#troubleshooting)
- [Contributing & Extending](#contributing--extending)
- [Architecture Principles](#architecture-principles)

---

## Tech Stack

| Component | Technology | Notes |
|-----------|-----------|-------|
| **Compute** | AWS Lambda (Python 3.12), Fargate | Lambdas for pipelines and APIs; Fargate for the chat UI and MCP server |
| **Models** | Amazon Bedrock | Embeddings, rerank, and advanced/basic chat models, all set in tfvars (`bedrock_*_model_id`) |
| **Vector Storage** | S3 Vectors | Semantic search over docs and code maps |
| **State** | DynamoDB | Workspaces, per-pipeline commit SHAs (ADR-061), symbol graph, chat, audit |
| **Document Storage** | S3 | Normalized documents and code-map summaries |
| **Messaging** | SQS (FIFO and standard) | Sync, ingestion and code-map work queues |
| **Infrastructure** | Terraform | All AWS resources |
| **Source Control** | GitHub App, GitLab, Azure DevOps | Read-only repo access per workspace connection |
| **CI** | GitHub Actions | Tests, security scans, Terraform validate, SonarCloud, PR checks. Deploys are a manual `terraform apply` |

---

## Project Structure

```
outcome-ops-ai-assist/
├── docs/                 # Customer-facing docs; ADRs under docs/adr/
├── lambda/               # One directory per Lambda (handler.py + requirements.txt)
│   ├── shared/           # Code bundled into every Lambda that uses it
│   └── tests/            # Centralized pytest suite (unit/, integration/)
├── terraform/            # Infrastructure; *.tfvars.example are the templates
├── containers/           # Container-only MCP servers
├── scripts/              # outcome-ops-assist CLI and operator scripts
├── ui/                   # React frontend and Express proxy
└── Makefile              # Build, test, audit and layer/image targets
```

The Lambdas this reference mentions most:

- **Sync:** `github-sync`, `gitlab-sync`, `azure-devops-sync` (and a scheduler for each) read a workspace's repos and queue the work.
- **Documents:** `file-ingestion` writes normalized files to the knowledge-base bucket; `process-documents` embeds them into S3 Vectors.
- **Code maps:** `process-repo-summary` discovers code units (pluggable backends in `lambda/process-repo-summary/backends/`); `process-batch-summary` writes each unit's summary.
- **Query and chat:** `query-kb`, `ask-claude`, `chat`, and the MCP server (`lambda/mcp-server/`, runs on Fargate).
- **PR checks:** `analyze-pr` (orchestration) and `process-pr-check` (check workers).

For every Lambda, see its `docs/lambda-*.md` page.

---

## Core Features

### 1. Knowledge Base Ingestion

Repositories and other sources (Confluence, Jira, SharePoint and the rest) are connected to a **workspace** in the UI. Each connection syncs on a schedule, or immediately with **Sync now**.

For a repository, the sync reads the tree at HEAD and:

- sends documentation files (ADRs, READMEs, `docs/**/*.md`, classified by `.outcomeops.yaml` `ingestion` settings) through `file-ingestion` to the knowledge-base bucket, where `process-documents` embeds them into S3 Vectors;
- queues the repo for code-map generation (below);
- updates the symbol graph for supported languages.

Each pipeline records the last commit it completed (`last_docs_sha`, `last_code_map_sha`, `last_gkg_sha`; ADR-061), so later syncs process only what changed.

**Full details:** [lambda-github-sync.md](lambda-github-sync.md)

### 2. Code Map Generation

Code maps are AI summaries of your code's structure: handlers, infrastructure, tests and how they fit together. They are generated when a repository syncs, not by a command.

- `process-repo-summary` writes an architectural summary for the repo and discovers its **code units** with a language backend (Python, TypeScript, Java, C#, Go, ABAP and React; chosen with `code_generation.backend` in `.outcomeops.yaml`).
- `process-batch-summary` summarizes each code unit and stores it in S3 Vectors.
- The first sync summarizes every code unit. Later syncs re-summarize only the units whose files changed.
- Summaries describe structure and behavior and leave out literal values (ADR-027); exact values come from source at answer time (ADR-030).

**Full details:** [lambda-process-repo-summary.md](lambda-process-repo-summary.md), [lambda-process-batch-summary.md](lambda-process-batch-summary.md)

### 3. Query Knowledge Base

Ask questions about your patterns via CLI:

```bash
outcome-ops-assist "How should Lambda error handling work?"
outcome-ops-assist "What are our Terraform module standards?"
outcome-ops-assist "Show me examples of DynamoDB patterns"
```

**How it works:**
1. Generates query embedding via Bedrock Titan v2
2. Vector searches S3 Vectors for candidate documents (<100ms)
3. Reranks candidates with Cohere Rerank 3.5 for precision ranking
4. Passes top reranked results to the configured Bedrock chat model
5. Returns grounded answer with source citations

**See:** [CLI Usage Guide](cli-usage.md) for installation, options, examples, and troubleshooting

---

### 4. Code Generation

Guide Claude to generate code using your patterns:

```bash
# In Claude Code (Claude's native IDE):
# 1. Chat: "Create a new Lambda handler for listing users following ADR-001"
# 2. Claude queries knowledge base for your handler patterns
# 3. Claude generates handler code that matches YOUR conventions
# 4. You review the outcome (business logic), not the implementation
```

Claude can:
- Generate Lambda handler boilerplate with error handling
- Create Terraform infrastructure modules
- Write test fixtures matching your patterns
- Generate database schemas and migrations

---

## Repository Configuration (.outcomeops.yaml)

Each repository can have a `.outcomeops.yaml` file at the root to configure code generation, testing, and auto-fix behavior.

### Full Configuration Reference

```yaml
# .outcomeops.yaml - Repository configuration for OutcomeOps AI Assist
version: "1.0"

# Ingestion settings - controls how files are classified during sync
ingestion:
  # Directories containing standards/ADRs (files here get doc_type="adr")
  # Used by generate-code for standards context
  # Default: ["docs/adr"]
  standards_paths:
    - "docs/adr"
    - "decisions"
    - "engineering-standards"

# Code generation settings
code_generation:
  # Backend type: "python", "java", "typescript", "csharp", "go",
  # "react", or "abap" (selects the code-map / symbol-graph backend;
  # code *generation* ships for python / java / typescript / react).
  backend: "python"

  # Custom guidelines for this repository (included in every plan)
  custom_guidelines: |
    Follow ADR-034 for Python dependency management (pin exact versions).
    Use Pydantic for all request/response validation.
    All Lambda handlers must follow the pattern in existing handlers.

  # Additional KB queries to run for every plan
  additional_kb_queries:
    - "Lambda handler patterns"
    - "Bedrock Claude integration"

  # Python-specific configuration (when backend: "python")
  python:
    # Directories containing local modules (for auto-fix module detection)
    source_paths:
      - "src"
      - "app"
      - "myproject"

    # Regex patterns for local module names (skip pip install, use Claude fix)
    local_module_patterns:
      - "^mycompany_"
      - "^internal_"

  # Java-specific configuration (when backend: "java")
  java:
    # Directories containing Java source files
    source_paths:
      - "src/main/java"
      - "src/test/java"
      - "app/src/main/java"

  # TypeScript-specific configuration (when backend: "typescript")
  typescript:
    # Directories containing TypeScript/JavaScript source files
    source_paths:
      - "src"
      - "lib"
      - "packages/core/src"  # monorepo

# Project context for plan generation
project_context: |
  This is a Django web application with the following structure:
  - myproject/ - Django project settings
  - users/ - User management app
  - orders/ - Order processing app
  - api/ - REST API endpoints

# Testing configuration
testing:
  framework: "pytest"  # or "junit", "jest"
  test_directory: "tests/"  # or "lambda/tests/unit", "src/test/java"
  min_coverage: 80

# Infrastructure configuration
infrastructure:
  tool: "terraform"  # or "cloudformation", "pulumi"
  directory: "terraform"

# ADRs to always include in context
required_adrs:
  # ADRs from this repository
  repo:
    - "ADR-001-authentication"
    - "ADR-002-database-patterns"
  # ADRs from global/organization ADR repositories
  global:
    - "ADR-001-terraform-infrastructure-patterns"
    - "ADR-004-lambda-handler-standards"
```

### Python Backend Configuration

For Python projects (Lambda, Flask, Django, etc.), the `python` section controls auto-fix behavior:

```yaml
code_generation:
  backend: "python"
  python:
    # Where to look for local modules
    source_paths:
      - "src"           # src/mymodule/
      - "app"           # app/models.py
      - "myproject"     # myproject/__init__.py

    # Patterns that indicate a local module (not PyPI)
    local_module_patterns:
      - "^mycompany_"   # mycompany_utils, mycompany_auth
      - "^internal_"    # internal_services
```

**Default source paths** (always included, combined with config):
- Root directory
- `src/`, `app/`, `apps/`, `lib/`
- `lambda/`, `lambdas/`, `functions/`
- `django/`, `flask_app/`

**Default local module patterns** (always included, combined with config):
- `^lambda_` - Lambda function modules
- `^test_` - Test modules
- `_handler$` - Handler modules
- `_service$` - Service modules
- `_utils$`, `_helpers$` - Utility modules
- `_models$`, `_views$` - Django/Flask modules

### Java Backend Configuration

For Java/Kotlin projects (Spring Boot, Gradle, Maven):

```yaml
code_generation:
  backend: "java"
  java:
    # Where to look for Java source files
    source_paths:
      - "src/main/java"
      - "src/test/java"
      - "app/src/main/java"  # Android
```

**Default source paths** (always included, combined with config):
- `src/main/java`, `src/test/java`
- `src/main/kotlin`, `src/test/kotlin`
- `*/src/main/java` (multi-module)
- `app/src/main/java` (Android)

### TypeScript Backend Configuration

For TypeScript/JavaScript projects (Next.js, React, Node.js):

```yaml
code_generation:
  backend: "typescript"
  typescript:
    # Where to look for TypeScript/JavaScript source files
    source_paths:
      - "src"
      - "lib"
      - "packages/core/src"  # monorepo
```

**Default source paths** (always included, combined with config):
- Root directory
- `src/`, `lib/`, `app/`, `pages/`, `components/`
- `utils/`, `services/`
- `test/`, `tests/`, `__tests__/`, `spec/`

**Supported package managers**: npm, yarn, pnpm (auto-detected)
**Supported test runners**: Jest, Vitest, Mocha (auto-detected)

### Auto-Fix Behavior

When tests fail with import/compilation errors, OutcomeOps:

1. **Detects error type**: import_error, syntax_error, or logic_error
2. **For import errors**:
   - Checks if module is local (using `source_paths` and `local_module_patterns`)
   - **Local module**: Uses Claude to analyze and fix the import
   - **External package**: Tries `pip install` first, falls back to Claude if it fails
3. **For syntax errors**: Uses Claude to fix the syntax
4. **For logic errors**: Creates PR and notifies humans (no auto-fix)

**Example auto-fix flow for Python:**

```
Error: ModuleNotFoundError: No module named 'users.models'

1. Check source_paths: Found 'users/' in configured paths → LOCAL
2. Skip pip install (it's not a PyPI package)
3. Query knowledge base for:
   - "Python import patterns and module structure"
   - "Python testing import patterns and conventions"
4. Send to Claude with:
   - File content
   - Error message
   - Knowledge base context
5. Apply Claude's fix
6. Re-run tests
```

---

## Architecture Decision Records (ADRs)

Store your architectural decisions in `docs/adr/`:

```markdown
# ADR-001: Error Handling in Lambda Functions

## Status: Accepted

## Context
Lambda handlers need consistent error handling across the platform.

## Decision
All handlers will use a standard error wrapper that:
- Catches exceptions
- Logs to CloudWatch with correlation IDs
- Returns consistent error format
- Includes user-friendly messages

## Consequences
- Handlers are more maintainable
- Debugging is faster with structured logs
- Errors are consistent across platform

## Example Implementation
[Link to working handler example]
```

As you build your project, document decisions here. The knowledge base ingests these automatically.

---

## ADR Ingestion Pipeline

ADRs are documents like any other, so they follow the document path:

```
docs/adr/*.md in a connected repo
     ↓  repo sync (github-sync / gitlab-sync / azure-devops-sync)
file-ingestion  →  knowledge-base S3 bucket
     ↓  S3 event
process-documents  →  embeddings (Bedrock)  →  S3 Vectors
     ↓
Available to chat, MCP, query-kb and PR checks
```

---

## Environment Configuration

### Required Parameters

Copy `terraform/prd.tfvars.example` to `prd.tfvars` and fill it in. The example file is the reference for every variable; [Getting Started](getting-started.md) walks through the ones a first deploy needs (VPC, domain and certificate, Azure AD, GitHub App) and [Deployment Guide](deployment-guide.md) covers the rest.

Repositories are not listed in tfvars. They are added to a workspace in the UI after the GitHub App (or a GitLab or Azure DevOps connection) is set up ([github-app-setup.md](github-app-setup.md)).

### Resource Tagging

All AWS resources are automatically tagged with default tags for cost allocation, compliance, and resource management. You can also add custom tags for your organization's requirements.

**Default Tags (Applied Automatically)**

All resources created by Terraform include these tags:

| Tag Key | Value | Purpose |
|---------|-------|---------|
| `Environment` | `dev` or `prd` | Environment identification |
| `Application` | `outcome-ops-ai-assist` | Application/cost center grouping |
| `ManagedBy` | `Terraform` | Infrastructure management tracking |

**Adding Custom Tags**

Add custom tags in your `prd.tfvars`:

```hcl
# Additional Tags
# Add custom tags here - they will be merged with default tags
tags = {
  CostCenter  = "engineering"
  Team        = "platform"
  Owner       = "devops@company.com"
  Project     = "ai-assist"
  Compliance  = "sox"
}
```

**Enterprise Tag Examples**

Common enterprise tagging patterns:

```hcl
# Cost allocation
tags = {
  CostCenter   = "12345"
  BusinessUnit = "engineering"
  Project      = "outcome-ops"
}

# Compliance and governance
tags = {
  DataClassification = "internal"
  Compliance         = "hipaa"
  Owner              = "security-team"
}

# Operations
tags = {
  SupportTeam  = "platform-engineering"
  OnCallGroup  = "devops-oncall"
  BackupPolicy = "daily"
}
```

**Tag Naming Convention**

Follow PascalCase for tag keys (e.g., `CostCenter`, `BusinessUnit`, `DataClassification`) to maintain consistency with AWS best practices and the default tags.

---

### Secrets Management

Integration credentials (GitHub App private key, OAuth client secrets, database passwords) are stored as SSM SecureString parameters or come from the OAuth flows in the UI. They are never written to tfvars. See [Getting Started](getting-started.md) for the parameters a deploy needs.

## Deployment

Deploys are a manual, full `terraform apply` from the operator's machine. CI validates and tests but does not apply.

```bash
cd terraform
terraform plan -var-file=prd.tfvars
terraform apply -var-file=prd.tfvars
```

Build the Lambda layers and container images first when they changed (`make build-all-layers`, `make build-mcp-server-image`, and so on). See [Deployment Guide](deployment-guide.md).

---

## Monitoring

### CloudWatch Logs

Every Lambda logs to `/aws/lambda/<environment>-<app_name>-<function>`. The ones to check first:

- `github-sync` (and `gitlab-sync`, `azure-devops-sync`): repo syncs and what they queued
- `process-documents`: document embedding
- `process-repo-summary`, `process-batch-summary`: code-map generation
- `chat`, `query-kb`, `ask-claude`: answers
- `analyze-pr`, `process-pr-check`: PR checks

### CloudWatch Alarms

Set up alerts for:
- Lambda error rates
- DynamoDB throttling
- SQS queue depth
- Bedrock API errors

```bash
# View recent errors
aws logs tail /aws/lambda/prd-outcome-ops-ai-assist-ask-claude --follow
```

---

## Testing

```bash
source venv/bin/activate
make test-unit        # Lambda unit tests
make test-ui          # UI tests (Node 20+)
make coverage-new     # coverage of changed lines, same gate as SonarCloud
```

### Manual Testing

After a deploy, connect a repo to a workspace, run **Sync now**, then ask a question:

```bash
outcome-ops-assist "How should I structure a new Lambda handler?"
outcome-ops-assist "Show me examples of database query patterns" --topK 10
```

**See:** [CLI Usage Guide](cli-usage.md) for complete documentation and examples

---

## Solo Developer Workflow

As the solo developer, here's the recommended flow:

1. **Define outcome in Claude Code:**
   ```
   "Create a Lambda handler for user profile updates that:
    - Validates input with Pydantic
    - Updates DynamoDB following our patterns
    - Returns consistent error format
    - Includes proper logging"
   ```

2. **Claude queries knowledge base:**
   - Searches for error handling patterns (ADR-001)
   - Finds similar handler examples from code maps
   - Retrieves validation schema standards

3. **Claude generates code:**
   - Creates handler matching your conventions
   - Includes tests following your fixtures
   - Adds Terraform for deployment

4. **You review for:**
   - Business logic correctness
   - Outcome achievement
   - Any patterns you want to refine

5. **Refine patterns if needed:**
   - Update ADR if decision changes
   - Update code map if structure shifts
   - Commit and redeploy

This way, you focus on architecture and outcomes. The system handles consistency.

---

## Common Tasks

### Query Knowledge Base from Terminal

```bash
outcome-ops-assist "What's our standard for error handling?"
outcome-ops-assist "How should I structure Terraform for a new service?"
outcome-ops-assist "Show me examples of database query patterns" --topK 10
```

**See:** [CLI Usage Guide](cli-usage.md) for complete documentation and examples

### Add a New Repository

1. Make sure the GitHub App is installed on the repository (or the GitLab or Azure DevOps connection can see it).
2. Add the repository to a workspace in the UI.
3. The first sync runs on the schedule, or click **Sync now**. It ingests the repo's docs and generates code maps for every code unit.

### Create a New ADR

1. Create `docs/adr/ADR-NNN-title.md` in a connected repo, following `docs/adr/TEMPLATE.md`
2. Commit to the repo's default branch
3. The next sync ingests it

### Update an Existing Pattern

1. Update the ADR or the code and commit to the default branch.
2. The next sync re-ingests changed docs and re-summarizes the code units whose files changed.

A sync does not regenerate code units whose files did not change. There is no supported way yet to force a full code-map regeneration for one repository (tracked in [#69](https://github.com/bcarpio/outcome-ops-ai-assist/issues/69)).

## Troubleshooting

### Knowledge base returns no results

1. Check that the repo or connection synced: its last sync status in the UI, or the sync Lambda's logs:
   ```bash
   aws logs tail /aws/lambda/prd-outcome-ops-ai-assist-github-sync --since 1h
   ```

2. Check that documents were embedded:
   ```bash
   aws logs tail /aws/lambda/prd-outcome-ops-ai-assist-process-documents --since 1h
   ```

3. Confirm you are querying the workspace the repo belongs to (`list_workspaces` over MCP). An unknown workspace id returns "No relevant documents found", not an error.

### Code generation feels off-pattern

1. Check that the code map is current: the repo's last sync in the UI, and `process-batch-summary` logs for that repo.
2. Review and update relevant ADRs for clarity.
3. Add code examples to ADRs showing expected patterns.

### Bedrock API throttling

Code-map and document work runs through SQS queues with capped Lambda concurrency, so bursts queue instead of hitting Bedrock limits. Failed messages retry and then land in each queue's DLQ.

Check queue depth:
```bash
aws sqs get-queue-attributes \
  --queue-url <queue-url> \
  --attribute-names ApproximateNumberOfMessages
```

---

## Contributing & Extending

### Adding New Lambda Functions

1. Create handler in `lambda/my-handler/`
2. Add Terraform in `terraform/`, with the secondary-region mirror (`make check-ha-parity`)
3. Add tests in `lambda/tests/unit/`
4. Deploy with a full `terraform apply`

### Modifying Knowledge Base Schema

1. Update the table or index in Terraform
2. Re-sync the affected repos or connections if stored data must change
3. Test with existing queries

---

## Architecture Principles

1. **Knowledge drives generation** - The better your ADRs and code maps, the better Claude generates code
2. **Patterns matter** - Consistent patterns = better code generation
3. **You own the outcome** - Claude handles consistency, you own business logic
4. **Iterate together** - Each pattern you refine improves future generations
5. **Stay grounded** - RAG ensures answers reference your actual patterns

---

## External Resources

- **AWS Bedrock Documentation**: https://docs.aws.amazon.com/bedrock/
- **Anthropic Claude**: https://www.anthropic.com/claude
- **Terraform AWS Lambda Module**: https://registry.terraform.io/modules/terraform-aws-modules/lambda/aws/

<!-- Confluence sync -->
