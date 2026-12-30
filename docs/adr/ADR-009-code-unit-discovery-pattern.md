# ADR-009: Code Unit Discovery Pattern for Code Map Generation

## Status: Superseded by ADR-021 (symbol-graph GSI naming) + ADR-028 (graph-first code-map generation)

> The "code unit discovery" heuristic this ADR defined was the
> pre-symbol-graph approach to finding logical boundaries for
> code-map summarization. The current platform uses the symbol-graph
> extractor (per language) + handler-group / source-module
> classification to determine batch boundaries. Retained for
> historical context; new work should reference ADR-021 and ADR-028.

## Original Status: Accepted

## Context

OutcomeOps generates code maps by analyzing repository structures and creating summaries for logical "code units" - cohesive groups of files that represent a single concern (a service, module, component, etc.).

The challenge is determining **where to draw boundaries** between code units across different languages and architectures:

- **Python Lambda**: `lambda/function-name/` directories are obvious boundaries
- **Java**: Package depth varies - `com/company/service/` vs `com/company/common/core/model/application/`
- **Node.js**: Mix of `src/handlers/`, flat structures, or monorepo patterns
- **Go**: `cmd/`, `pkg/`, `internal/` conventions

We need a generic algorithm that works across languages without hardcoding specific package names or company conventions.

## Decision

### Code Unit Discovery Algorithm

A directory becomes a **code unit** when it meets these criteria:

1. **Contains source files directly** - The directory has source files (`.java`, `.py`, `.ts`, etc.), not just subdirectories
2. **Meets minimum file threshold** - Contains 2+ source files, OR
3. **Matches known boundary patterns** - Directory name matches known suffixes (`service`, `model`, `controller`, `handler`, `api`, `client`, etc.), OR
4. **Is a build module boundary** - Contains build files (`pom.xml`, `build.gradle`, `package.json`, `pyproject.toml`)

### Traversal Strategy

```
1. Start at source root (e.g., src/main/java/, lambda/, src/)
2. For each directory:
   a. Count source files directly in this directory
   b. Check if directory name matches boundary patterns
   c. Check for build module markers
   d. If criteria met -> create CodeUnit, stop descending
   e. If not met -> continue descending into subdirectories
3. Directories with only namespace containers (0-1 files) are traversed through
```

### Boundary Pattern Suffixes

These directory name patterns indicate a logical code unit boundary:

**Service/Business Logic:**
- `service`, `services`
- `handler`, `handlers`
- `controller`, `controllers`
- `api`, `apis`
- `client`, `clients`
- `worker`, `workers`
- `processor`, `processors`
- `listener`, `listeners`

**Data/Models:**
- `model`, `models`
- `entity`, `entities`
- `dto`, `dtos`
- `schema`, `schemas`
- `domain`

**Infrastructure:**
- `repository`, `repositories`
- `dao`, `daos`
- `adapter`, `adapters`
- `gateway`, `gateways`

**Utilities:**
- `util`, `utils`, `utility`, `utilities`
- `helper`, `helpers`
- `common`
- `shared`
- `core`
- `lib`

**Configuration:**
- `config`, `configuration`
- `security`
- `auth`, `authentication`

**Implementation Patterns (common in Java):**
- `impl` - implementation classes
- `internal` - internal/private APIs
- `legacy` - legacy code modules

### Language-Specific Source Extensions

| Language | Source Extensions |
|----------|------------------|
| Python | `.py` |
| Java | `.java` |
| Kotlin | `.kt`, `.kts` |
| JavaScript | `.js`, `.mjs`, `.cjs` |
| TypeScript | `.ts`, `.tsx` |
| Go | `.go` |
| Ruby | `.rb` |
| C# | `.cs` |
| Rust | `.rs` |

### Example: Java Package Discovery

Given this structure:
```
src/main/java/com/apriori/common/
├── applicationkernel/
│   ├── Application.java
│   ├── Kernel.java
│   └── Config.java
├── core/
│   └── model/
│       └── application/
│           ├── AppModel.java
│           └── AppState.java
├── notification/
│   └── email/
│       ├── EmailService.java
│       ├── EmailTemplate.java
│       └── SmtpClient.java
└── restapiclient/
    ├── RestClient.java
    └── HttpConfig.java
```

Discovery results:
- `applicationkernel/` -> CodeUnit (3 files >= 2 threshold)
- `core/` -> traverse (0 files)
- `core/model/` -> traverse (0 files)
- `core/model/application/` -> CodeUnit (2 files >= 2 threshold)
- `notification/` -> traverse (0 files)
- `notification/email/` -> CodeUnit (3 files >= 2 threshold)
- `restapiclient/` -> CodeUnit (2 files >= 2 threshold)

### Build Module Detection

Build module markers that create automatic code unit boundaries:

| Build System | Marker Files |
|--------------|-------------|
| Maven | `pom.xml` |
| Gradle | `build.gradle`, `build.gradle.kts`, `settings.gradle`, `settings.gradle.kts`, `gradle.properties` |
| Node.js | `package.json` (with `main` or `exports`) |
| Python | `pyproject.toml`, `setup.py` |
| Go | `go.mod` |
| Rust | `Cargo.toml` |
| .NET | `*.csproj`, `*.fsproj` |

### Excluded Paths

These paths are always excluded from source code unit discovery (tests are discovered separately):

- Build outputs: `target/`, `build/`, `dist/`, `out/`, `bin/`
- Dependencies: `node_modules/`, `vendor/`, `.venv/`, `venv/`
- IDE/tooling: `.git/`, `.idea/`, `.vscode/`, `__pycache__/`
- Test directories: `src/test/java/`, `src/test/kotlin/`, `src/test/resources/`, `src/integrationTest/`, `src/e2e/`
- Test resources: `test-resources/`, `testdata/`
- Generated code: `generated/`, `gen/`

### Namespace Container Handling

For deep Java package hierarchies like `com/company/project/service/impl/deep/nested`, directories are treated as namespace containers (traversed through, not made into code units) when:

1. They have 0 source files directly in them
2. Their depth relative to source root is > 4
3. All path parts are simple identifiers (alphanumeric)

This prevents creating empty code units for namespace-only directories while still discovering the actual code at the leaf level.

### Special Unit Types

Beyond source code units, backends should also discover:

1. **Infrastructure** - `.tf`, `.yaml` (k8s), `Dockerfile`
2. **Tests** - Grouped by type (unit, integration, e2e)
3. **Documentation** - `.md` files
4. **Configuration** - Application configs, CI/CD

### Zero-config library discovery (generic fallback)

A plain **library** repo — exported source with none of a backend's specialized
shapes (handlers, API routes, frontend components, schemas) — must still be
discovered with **no `.outcomeops.yaml` configuration**. Every backend therefore
runs the generic `discover_source_units()` algorithm above on any source files
**not already claimed by a specialized group**, as a final fallback. A claimed-set
gate means specialized source is never double-counted. This keeps discovery
uniform across languages: Go discovers every package directory, C# every
`.csproj`, Java/ABAP run the generic algorithm unconditionally, and TypeScript and
Python add the fallback so a library "just works".

- **Python** additionally derives **implicit source roots** from the top-level
  directory of each unclaimed source file, so a *flat-layout* package at the repo
  root (`mypkg/`, not only `src/`) is discovered without a `source_roots`
  override. The `lambda/` directory is excluded from the implicit roots — it is
  the Python backend's specialized domain, so a lambda-centric repo's discovery is
  unchanged.
- Discovered library units use the `source-module` storage key
  `summary#module#<name>` (shared across Go/Java/C#/TypeScript/Python) so multiple
  modules never collide on a single key.
- The generic algorithm's thresholds still apply: a **single-file, non-boundary**
  directory is skipped (needs 2+ files, a boundary-pattern name, or a build-module
  marker), so a lone file is not promoted to a code unit.

### `.outcomeops.yaml` is the discovery contract — a change forces a full regen

`.outcomeops.yaml` selects the backend and carries `source_roots`,
`handler_directories`, and symbol-graph settings — it determines **which** code
units exist and **how** they are extracted. Incremental re-ingestion re-extracts
only code units whose **source** changed (content-hash diff), which cannot see a
config change against unchanged source. A change to `.outcomeops.yaml` is
therefore treated as a **full regen**: all code units are re-extracted (rebuilding
code-maps and the symbol graph). This is language-agnostic — the check sits above
the per-language backends — and without it a config edit would silently not take
effect until an unrelated source change.

## Consequences

### Positive

- Works across Java, Python, Node.js, Go, Ruby, .NET without hardcoding
- Respects natural code boundaries (packages, modules)
- Handles variable-depth package structures automatically
- Build modules are always respected as boundaries
- Easy to extend with new languages or patterns

### Tradeoffs

- May create too many small code units in deeply nested structures (mitigated by file threshold)
- May miss boundaries in unconventional project structures
- Suffix matching is heuristic - edge cases may need configuration overrides

## Implementation

### Starting today

1. Extract generic `_discover_source_units()` method to `base.py`
2. Refactor `lambda_backend.py` to use generic discovery
3. Create `java_backend.py` using the generic algorithm
4. Add language configuration (extensions, source roots)

### Configuration Options

Backends should support these config options:

```python
config = {
    # Source roots to scan (language-specific defaults)
    "source_roots": ["src/main/java", "src"],

    # File extensions for this language
    "source_extensions": [".java", ".kt"],

    # Minimum files to form a code unit
    "min_files_threshold": 2,

    # Additional boundary patterns (beyond defaults)
    "custom_boundary_patterns": ["kernel", "facade"],

    # Paths to exclude
    "exclude_patterns": ["generated/", "target/"],
}
```

### Next phases

1. Add Kubernetes backend with manifest-based discovery
2. Add monorepo support (multiple source roots)
3. Add `.outcomeops.yaml` for per-repo configuration overrides
4. Consider ML-based boundary detection for complex cases

## Related ADRs

- ADR-004: Terraform Workflow (infrastructure code maps)

## References

- `lambda/process-repo-summary/backends/base.py` - Backend abstraction
- `lambda/process-repo-summary/backends/python_backend.py` - Python implementation
- `lambda/process-repo-summary/backends/java_backend.py` - Java implementation (this ADR)

The `generate-code-maps` Lambda this ADR was written against was later
removed. Code-unit discovery now runs in `process-repo-summary`, with the
same backend abstraction.

Version History:

- v1.0 (2025-01-26): Initial decision

<!-- Confluence sync -->
