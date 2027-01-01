# Copyright 2025-2026 OutcomeOps
# SPDX-License-Identifier: Apache-2.0
"""Path-only source-file classifier shared by every PR-check component.

Decides, from a repository-relative PATH alone (no file content is fetched),
a changed file's language, its kind (source, test, IaC, docs, config,
vendored, other) and, for source files, its role (entry point or module).
Classification is per file, so a polyglot repository classifies each file by
its own language.

Rule order (first match wins):

1. ``exclude_patterns`` (``.outcomeops.yaml`` ``code_generation``) force
   ``KIND_OTHER``.
2. Vendored / generated files.
3. Tests.
4. Infrastructure as code.
5. Docs, then config.
6. Source (role assigned per language).

This is file ROUTING, which is workflow logic and therefore lives in code
(ADR-007). What a file must comply WITH is never decided here: the checks
retrieve that from the knowledge base. Do not add language-specific
compliance rules to this module. The contract and the reasoning for it are
recorded in ADR-064.

Only the standard library is imported: this module ships in the ``shared/``
bundle of both analyze-pr and process-pr-check.
"""

from __future__ import annotations

import fnmatch
import logging
import os
from dataclasses import dataclass
from typing import Any, Dict, Iterable, List, Optional, Tuple

logger = logging.getLogger(__name__)

_LOG_PREFIX = "[source-files]"

# =============================================================================
# Public constants
# =============================================================================

KIND_SOURCE = "source"
KIND_TEST = "test"
KIND_IAC = "iac"
KIND_DOCS = "docs"
KIND_CONFIG = "config"
KIND_VENDORED = "vendored"
KIND_OTHER = "other"

ROLE_ENTRY_POINT = "entry_point"
ROLE_MODULE = "module"
ROLE_NONE = "none"

_DEFAULT_MAX_FILES_PER_CHECK = 25
_MAX_FILES_ENV = "PR_CHECK_MAX_FILES_PER_CHECK"
_DEFAULT_INFRA_DIR = "terraform"
_DEFAULT_INFRA_TOOL = "terraform"

# =============================================================================
# Rule tables
# =============================================================================

# Extension -> language. Merged from the code-extension sets used by
# process-pr-check (breaking_changes plane-1 code extensions, test_coverage
# BACKEND_DEFAULTS) and the ingestion CODE_EXTENSIONS, extended to every
# language the platform supports. ``.tf`` is handled by the IaC rules and
# ``.tfvars`` is config, so neither appears here.
_EXTENSION_LANGUAGE: Dict[str, str] = {
    ".py": "python",
    ".ts": "typescript", ".tsx": "typescript", ".mts": "typescript", ".cts": "typescript",
    ".js": "javascript", ".jsx": "javascript", ".mjs": "javascript", ".cjs": "javascript",
    ".java": "java",
    ".kt": "kotlin", ".kts": "kotlin",
    ".scala": "scala",
    ".cs": "csharp",
    ".go": "go",
    ".abap": "abap",
    ".rb": "ruby",
    ".php": "php",
    ".rs": "rust",
    ".c": "c", ".h": "c",
    ".cpp": "cpp", ".cc": "cpp", ".hpp": "cpp", ".hh": "cpp",
    ".swift": "swift",
    ".sh": "shell", ".bash": "shell",
}

# Exact basenames that carry a language without a mapped extension
# (Rack's rackup file is Ruby).
_BASENAME_LANGUAGE: Dict[str, str] = {
    "config.ru": "ruby",
}

# Vendored / generated directory segments. From the exclude lists in
# test_coverage BACKEND_DEFAULTS (node_modules, venv, __pycache__, vendor) plus
# the standard build-output and tool-cache directories of each ecosystem.
_VENDORED_SEGMENTS = frozenset({
    "node_modules", "vendor", "dist", "build", "target", "bin", "obj",
    ".venv", "venv", "__pycache__", ".git", ".terraform",
})

# Vendored / generated basenames (compared lowercased): minified bundles,
# protobuf/gRPC stubs, C# designer and source-generator output, lock files.
_VENDORED_BASENAME_PATTERNS: Tuple[str, ...] = (
    "*.min.js", "*.pb.go", "*_pb2.py", "*_pb2_grpc.py", "*.g.cs", "*.designer.cs",
    "*.generated.*", "*.pyc",
)
_LOCK_FILES = frozenset({
    "package-lock.json", "yarn.lock", "pnpm-lock.yaml", "poetry.lock", "go.sum",
    "cargo.lock", ".terraform.lock.hcl",
})

# Test directory segments (compared lowercased). From breaking_changes
# _is_plane1_test_file (tests/, test/), analyze-pr BACKEND_PATTERNS and
# test_coverage BACKEND_DEFAULTS, plus Jest (__tests__), RSpec (spec) and Go
# (testdata). ``src/test/`` (Maven/Gradle) is covered by the ``test`` segment.
_TEST_SEGMENTS = frozenset({"tests", "test", "__tests__", "spec", "testdata"})

# C# test-project directory suffixes (compared lowercased).
_CSHARP_TEST_PROJECT_SUFFIXES: Tuple[str, ...] = (
    ".tests", ".unittests", ".integrationtests", ".functionaltests",
)

# Test basenames compared LOWERCASED (plane-1 lowercases).
_TEST_BASENAME_PATTERNS_CI: Tuple[str, ...] = (
    "test_*.py", "*_test.py", "conftest.py", "*_test.go",
    "*.test.ts", "*.test.tsx", "*.test.js", "*.test.jsx",
    "*.test.mts", "*.test.cts", "*.test.mjs", "*.test.cjs",
    "*.spec.ts", "*.spec.tsx", "*.spec.js", "*.spec.jsx",
    "*.spec.mts", "*.spec.cts", "*.spec.mjs", "*.spec.cjs",
    "*_spec.rb",
)

# Test basenames compared CASE-SENSITIVELY: CamelCase suffixes where
# lowercasing would misfire (``Latest.java`` or ``Contest.cs`` is not a test;
# ``GIT.java`` would match ``*it.java``). From test_coverage BACKEND_DEFAULTS
# (Java) and plane-1 (C#), plus the Surefire/Failsafe, Kotlin and PHPUnit
# conventions.
_TEST_BASENAME_PATTERNS_CS: Tuple[str, ...] = (
    "*Test.java", "*Tests.java", "*IT.java", "*Test.kt", "*Tests.kt",
    "*Tests.cs", "*Test.cs", "*Test.php",
)

# CloudFormation / SAM.
_CFN_TEMPLATE_BASENAMES = frozenset({"template.yaml", "template.yml", "template.json"})
_CFN_TEMPLATE_SUFFIXES: Tuple[str, ...] = (
    ".template.json", ".template.yaml", ".template.yml",
)
_CFN_SEGMENTS = frozenset({"cloudformation", "cfn"})
_CFN_EXTENSIONS = frozenset({".yaml", ".yml", ".json"})

# Kubernetes manifests.
_K8S_SEGMENTS = frozenset({"k8s", "kubernetes", "manifests", "deploy", "kustomize"})
_K8S_BASENAMES = frozenset({"kustomization.yaml", "kustomization.yml"})
_YAML_EXTENSIONS = frozenset({".yaml", ".yml"})

# Docs.
_DOC_EXTENSIONS = frozenset({".md", ".mdx", ".rst", ".adoc", ".txt"})
_DOC_SEGMENTS = frozenset({"docs"})
_DOC_BASENAMES = frozenset({
    "license", "notice", "changelog", "readme", "authors", "contributing",
})

# Config. Extensions and manifest/build-file basenames (compared lowercased).
_CONFIG_EXTENSIONS = frozenset({
    ".json", ".yaml", ".yml", ".toml", ".ini", ".cfg", ".xml", ".properties",
    ".tfvars", ".csproj", ".sln", ".slnx", ".gradle",
})
_CONFIG_BASENAME_PATTERNS: Tuple[str, ...] = (
    "pom.xml", "build.gradle*", "settings.gradle*", "*.gradle.kts", "package.json",
    "tsconfig*.json", "requirements*.txt", "pyproject.toml", "go.mod",
    "*.tfvars.*",
)
# Example/sample copies of a file are config, never source or IaC.
_CONFIG_EXAMPLE_SUFFIXES: Tuple[str, ...] = (".example", ".sample", ".dist")

# Entry-point basenames per language (fnmatch; case-sensitive unless noted).
# Python and TS/JS from the handler.py convention already used by
# analyze-pr / test_coverage, extended to the common framework entry files.
_PY_ENTRY_BASENAMES = frozenset({
    "handler.py", "main.py", "app.py", "__main__.py", "wsgi.py", "asgi.py",
    "manage.py", "lambda_function.py",
})
_JVM_ENTRY_STEM_SUFFIXES: Tuple[str, ...] = (
    "Controller", "Application", "Handler", "Resource", "Endpoint", "Function",
)
_JVM_SPRING_STEM_SUFFIXES: Tuple[str, ...] = ("Controller", "Application")
_JS_ENTRY_STEMS = frozenset({"handler", "index", "main", "app", "server"})
_JS_ENTRY_BASENAME_PATTERNS: Tuple[str, ...] = ("*.controller.*", "*.handler.*", "route.*")
_JS_ENTRY_SEGMENTS = frozenset({"routes", "controllers", "handlers"})
_JS_ENTRY_SEGMENT_PAIRS: Tuple[Tuple[str, str], ...] = (("pages", "api"), ("app", "api"))
_CSHARP_ENTRY_PATTERNS: Tuple[str, ...] = (
    "*Controller.cs", "*Api.cs", "Program.cs", "*Handler.cs", "*Endpoints.cs",
    "*Function.cs", "*Hub.cs",
)
_CSHARP_ASPNET_PATTERNS: Tuple[str, ...] = ("*Controller.cs", "Program.cs", "*Endpoints.cs")
_RUBY_ENTRY_PATTERNS: Tuple[str, ...] = ("*_controller.rb", "config.ru")
_PHP_ENTRY_PATTERNS: Tuple[str, ...] = ("*Controller.php", "index.php")
_RUST_ENTRY_BASENAMES = frozenset({"main.rs", "lib.rs"})

# Human-readable language names for check messages.
_DISPLAY_LANGUAGE: Dict[str, str] = {
    "python": "Python",
    "typescript": "TypeScript",
    "javascript": "JavaScript",
    "java": "Java",
    "kotlin": "Kotlin",
    "scala": "Scala",
    "csharp": "C#",
    "go": "Go",
    "abap": "ABAP",
    "ruby": "Ruby",
    "php": "PHP",
    "rust": "Rust",
    "c": "C",
    "cpp": "C++",
    "swift": "Swift",
    "shell": "shell",
    "terraform": "Terraform",
    "cloudformation": "CloudFormation",
    "kubernetes": "Kubernetes",
    "helm": "Helm",
    "dockerfile": "Dockerfile",
}


# =============================================================================
# Data types
# =============================================================================


def _str_tuple(value: Any, key: str) -> Tuple[str, ...]:
    """Coerce a list-of-strings config value; invalid input logs and yields ()."""
    if value is None:
        return ()
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, (list, tuple)):
        logger.warning(f"{_LOG_PREFIX} Ignoring classifier config {key}: expected a list, got {type(value).__name__}")
        return ()
    out = []
    for item in value:
        if isinstance(item, str) and item.strip():
            out.append(_normalize_path(item))
        else:
            logger.warning(f"{_LOG_PREFIX} Ignoring non-string entry in classifier config {key}: {item!r}")
    return tuple(p for p in out if p)


def _str_value(value: Any, default: str, key: str) -> str:
    if value is None:
        return default
    if not isinstance(value, str) or not value.strip():
        logger.warning(f"{_LOG_PREFIX} Ignoring classifier config {key}={value!r}; using {default!r}")
        return default
    return value.strip()


@dataclass(frozen=True)
class ClassifierConfig:
    """Per-repository classifier inputs, taken from ``.outcomeops.yaml``."""

    source_roots: Tuple[str, ...] = ()      # code_generation.source_roots
    exclude_patterns: Tuple[str, ...] = ()  # code_generation.exclude_patterns (fnmatch on full path)
    infra_dir: str = _DEFAULT_INFRA_DIR     # infrastructure.directory
    infra_tool: str = _DEFAULT_INFRA_TOOL   # infrastructure.tool

    @classmethod
    def from_dict(cls, d: Optional[Dict[str, Any]]) -> "ClassifierConfig":
        """Build from ``to_dict()`` output. None/{} give defaults; unknown keys
        are ignored; invalid values fall back to their defaults (logged)."""
        if not d:
            return cls()
        if not isinstance(d, dict):
            logger.warning(f"{_LOG_PREFIX} Ignoring classifier config of type {type(d).__name__}; using defaults")
            return cls()
        infra_dir = _normalize_path(_str_value(d.get("infra_dir"), _DEFAULT_INFRA_DIR, "infra_dir"))
        return cls(
            source_roots=_str_tuple(d.get("source_roots"), "source_roots"),
            exclude_patterns=_str_tuple(d.get("exclude_patterns"), "exclude_patterns"),
            infra_dir=infra_dir or _DEFAULT_INFRA_DIR,
            infra_tool=_str_value(d.get("infra_tool"), _DEFAULT_INFRA_TOOL, "infra_tool").lower(),
        )

    def to_dict(self) -> Dict[str, Any]:
        """JSON-safe form (lists, not tuples) for the SQS check job."""
        return {
            "source_roots": list(self.source_roots),
            "exclude_patterns": list(self.exclude_patterns),
            "infra_dir": self.infra_dir,
            "infra_tool": self.infra_tool,
        }

    @classmethod
    def from_repo_config(cls, cfg: Any) -> "ClassifierConfig":
        """Build from a ``shared.repo_config.RepoConfig``, a raw
        ``.outcomeops.yaml`` dict, or None (defaults).

        Duck-typed so this module never imports ``shared.repo_config``.
        A dict without ``code_generation``/``infrastructure`` keys is treated
        as ``to_dict()`` output.
        """
        if cfg is None:
            return cls()
        if isinstance(cfg, dict):
            if "code_generation" not in cfg and "infrastructure" not in cfg:
                return cls.from_dict(cfg)
            code_gen = cfg.get("code_generation") or {}
            infra = cfg.get("infrastructure") or {}
            if not isinstance(code_gen, dict):
                code_gen = {}
            if not isinstance(infra, dict):
                infra = {}
            return cls.from_dict({
                "source_roots": code_gen.get("source_roots"),
                "exclude_patterns": code_gen.get("exclude_patterns"),
                "infra_dir": infra.get("directory"),
                "infra_tool": infra.get("tool"),
            })
        code_gen = getattr(cfg, "code_generation", None)
        infra = getattr(cfg, "infrastructure", None)
        return cls.from_dict({
            "source_roots": getattr(code_gen, "source_roots", None),
            "exclude_patterns": getattr(code_gen, "exclude_patterns", None),
            "infra_dir": getattr(infra, "directory", None),
            "infra_tool": getattr(infra, "tool", None),
        })


@dataclass(frozen=True)
class ClassifiedFile:
    """Classification of one changed file."""

    path: str
    language: Optional[str]
    kind: str
    role: str
    framework_hint: Optional[str] = None


# =============================================================================
# Helpers
# =============================================================================


def _normalize_path(path: str) -> str:
    p = path.strip().replace("\\", "/")
    while p.startswith("./"):
        p = p[2:]
    return p.strip("/")


def _split_ext(basename: str) -> str:
    return os.path.splitext(basename)[1].lower()


def _matches_any(name: str, patterns: Iterable[str]) -> bool:
    return any(fnmatch.fnmatchcase(name, pat) for pat in patterns)


def _under(path: str, root: str) -> bool:
    return bool(root) and (path == root or path.startswith(root + "/"))


def _scannable_dirs(dirs: List[str], path: str, config: ClassifierConfig) -> List[str]:
    """Directory segments that the vendored/docs segment rules may look at.

    ``source_roots`` never narrows classification. They only widen it: the
    segments that make up a configured source root (for example ``tools/build``)
    are not treated as vendored or docs directories.
    """
    skip = 0
    for root in config.source_roots:
        if _under(path, root):
            skip = max(skip, len(root.split("/")))
    return dirs[skip:]


def _language_for(basename: str) -> Optional[str]:
    if basename in _BASENAME_LANGUAGE:
        return _BASENAME_LANGUAGE[basename]
    return _EXTENSION_LANGUAGE.get(_split_ext(basename))


def _is_dockerfile(lower_base: str) -> bool:
    return (
        lower_base == "dockerfile"
        or lower_base.startswith("dockerfile.")
        or lower_base.endswith(".dockerfile")
    )


def _is_vendored(lower_dirs: List[str], lower_base: str) -> bool:
    if any(seg in _VENDORED_SEGMENTS for seg in lower_dirs):
        return True
    if lower_base in _LOCK_FILES:
        return True
    return _matches_any(lower_base, _VENDORED_BASENAME_PATTERNS)


def _is_test(lower_dirs: List[str], basename: str, lower_base: str) -> bool:
    if any(seg in _TEST_SEGMENTS for seg in lower_dirs):
        return True
    if any(seg.endswith(_CSHARP_TEST_PROJECT_SUFFIXES) for seg in lower_dirs):
        return True
    if _matches_any(lower_base, _TEST_BASENAME_PATTERNS_CI):
        return True
    return _matches_any(basename, _TEST_BASENAME_PATTERNS_CS)


def _is_doc(scan_dirs_lower: List[str], lower_base: str) -> bool:
    if _split_ext(lower_base) in _DOC_EXTENSIONS:
        return True
    if lower_base in _DOC_BASENAMES:
        return True
    return any(seg in _DOC_SEGMENTS for seg in scan_dirs_lower)


def _iac_language(
    norm: str, lower_dirs: List[str], lower_base: str, config: ClassifierConfig, is_doc: bool,
) -> Optional[str]:
    """Return the IaC language for the path, or None when it is not IaC."""
    ext = _split_ext(lower_base)
    if ext == ".tf":
        return "terraform"
    # Helm: anything under charts/<name>/templates/, or a Chart.yaml.
    if lower_base == "chart.yaml":
        return "helm"
    for i, seg in enumerate(lower_dirs):
        if seg == "charts" and i + 2 < len(lower_dirs) and lower_dirs[i + 2] == "templates":
            return "helm"
    # CloudFormation / SAM.
    if lower_base in _CFN_TEMPLATE_BASENAMES or lower_base.endswith(_CFN_TEMPLATE_SUFFIXES):
        return "cloudformation"
    if ext in _CFN_EXTENSIONS and any(seg in _CFN_SEGMENTS for seg in lower_dirs):
        return "cloudformation"
    # Kubernetes manifests.
    if lower_base in _K8S_BASENAMES:
        return "kubernetes"
    if ext in _YAML_EXTENSIONS and any(seg in _K8S_SEGMENTS for seg in lower_dirs):
        return "kubernetes"
    if _is_dockerfile(lower_base):
        return "dockerfile"
    # A non-Terraform IaC tool owns every non-doc file in its directory.
    tool = (config.infra_tool or _DEFAULT_INFRA_TOOL).lower()
    if tool != "terraform" and not is_doc and _under(norm, config.infra_dir):
        return tool
    return None


def _is_config(lower_base: str) -> bool:
    if lower_base.endswith(_CONFIG_EXAMPLE_SUFFIXES):
        return True
    if _matches_any(lower_base, _CONFIG_BASENAME_PATTERNS):
        return True
    return _split_ext(lower_base) in _CONFIG_EXTENSIONS


def _source_role(language: str, dirs: List[str], basename: str) -> Tuple[str, Optional[str]]:
    """Return (role, framework_hint) for a source file."""
    stem = os.path.splitext(basename)[0]
    lower_dirs = [d.lower() for d in dirs]

    if language == "python":
        if basename in _PY_ENTRY_BASENAMES:
            hint = None
            if basename == "lambda_function.py" or (
                basename == "handler.py" and len(dirs) >= 2 and dirs[-2] == "lambda"
            ):
                hint = "aws-lambda"
            return ROLE_ENTRY_POINT, hint
        return ROLE_MODULE, None

    if language in ("java", "kotlin", "scala"):
        if stem.endswith(_JVM_ENTRY_STEM_SUFFIXES):
            hint = "spring" if stem.endswith(_JVM_SPRING_STEM_SUFFIXES) else None
            return ROLE_ENTRY_POINT, hint
        return ROLE_MODULE, None

    if language in ("typescript", "javascript"):
        if stem.lower() in _JS_ENTRY_STEMS:
            return ROLE_ENTRY_POINT, None
        if _matches_any(basename.lower(), _JS_ENTRY_BASENAME_PATTERNS):
            return ROLE_ENTRY_POINT, None
        if any(seg in _JS_ENTRY_SEGMENTS for seg in lower_dirs):
            return ROLE_ENTRY_POINT, None
        for a, b in _JS_ENTRY_SEGMENT_PAIRS:
            for i in range(len(lower_dirs) - 1):
                if lower_dirs[i] == a and lower_dirs[i + 1] == b:
                    return ROLE_ENTRY_POINT, None
        return ROLE_MODULE, None

    if language == "csharp":
        if _matches_any(basename, _CSHARP_ENTRY_PATTERNS):
            hint = "aspnet" if _matches_any(basename, _CSHARP_ASPNET_PATTERNS) else None
            return ROLE_ENTRY_POINT, hint
        return ROLE_MODULE, None

    if language == "go":
        if basename == "main.go":
            return ROLE_ENTRY_POINT, "go-main"
        if _go_cmd_name(dirs) is not None:
            return ROLE_ENTRY_POINT, None
        if basename.endswith("_handler.go") or "handlers" in lower_dirs:
            return ROLE_ENTRY_POINT, None
        return ROLE_MODULE, None

    if language == "ruby":
        if _matches_any(basename, _RUBY_ENTRY_PATTERNS):
            return ROLE_ENTRY_POINT, None
        return ROLE_MODULE, None

    if language == "php":
        if _matches_any(basename, _PHP_ENTRY_PATTERNS):
            return ROLE_ENTRY_POINT, None
        return ROLE_MODULE, None

    if language == "rust":
        if basename in _RUST_ENTRY_BASENAMES:
            return ROLE_ENTRY_POINT, None
        return ROLE_MODULE, None

    # abap and every other language: always a module.
    return ROLE_MODULE, None


def _go_cmd_name(dirs: List[str]) -> Optional[str]:
    """``cmd/<x>/...`` -> ``<x>`` (the file must sit inside ``<x>``)."""
    for i, seg in enumerate(dirs):
        if seg == "cmd" and i + 1 < len(dirs):
            return dirs[i + 1]
    return None


# =============================================================================
# Public API
# =============================================================================


def classify_file(path: str, config: Optional[ClassifierConfig] = None) -> ClassifiedFile:
    """Classify one repository-relative path. Path only; no content is read.

    ``ClassifiedFile.path`` is the input path unchanged so callers can map the
    result back. Raises ``TypeError`` when ``path`` is not a string; a blank
    path classifies as ``KIND_OTHER``.
    """
    if not isinstance(path, str):
        raise TypeError(f"path must be a str, got {type(path).__name__}")
    cfg = config or ClassifierConfig()
    norm = _normalize_path(path)
    if not norm:
        return ClassifiedFile(path, None, KIND_OTHER, ROLE_NONE)

    parts = norm.split("/")
    dirs, basename = parts[:-1], parts[-1]
    lower_dirs = [d.lower() for d in dirs]
    lower_base = basename.lower()
    language = _language_for(basename)

    # 1. Explicit repo exclusions.
    if cfg.exclude_patterns and _matches_any(norm, cfg.exclude_patterns):
        return ClassifiedFile(path, None, KIND_OTHER, ROLE_NONE)

    scan_dirs_lower = [d.lower() for d in _scannable_dirs(dirs, norm, cfg)]

    # 2. Vendored / generated.
    if _is_vendored(scan_dirs_lower, lower_base):
        return ClassifiedFile(path, language, KIND_VENDORED, ROLE_NONE)

    # 3. Tests.
    if _is_test(lower_dirs, basename, lower_base):
        return ClassifiedFile(path, language, KIND_TEST, ROLE_NONE)

    # 4. Infrastructure as code.
    is_doc = _is_doc(scan_dirs_lower, lower_base)
    iac = _iac_language(norm, lower_dirs, lower_base, cfg, is_doc)
    if iac is not None:
        return ClassifiedFile(path, iac, KIND_IAC, ROLE_NONE)

    # 5. Config manifests that would otherwise look like docs (requirements.txt).
    if _matches_any(lower_base, _CONFIG_BASENAME_PATTERNS):
        return ClassifiedFile(path, None, KIND_CONFIG, ROLE_NONE)
    if is_doc:
        return ClassifiedFile(path, None, KIND_DOCS, ROLE_NONE)
    if _is_config(lower_base):
        return ClassifiedFile(path, None, KIND_CONFIG, ROLE_NONE)

    # 6. Source.
    if language is not None:
        role, hint = _source_role(language, dirs, basename)
        return ClassifiedFile(path, language, KIND_SOURCE, role, hint)

    return ClassifiedFile(path, None, KIND_OTHER, ROLE_NONE)


def classify_files(
    paths: Iterable[str], config: Optional[ClassifierConfig] = None,
) -> List[ClassifiedFile]:
    """Classify every path, preserving input order."""
    cfg = config or ClassifierConfig()
    return [classify_file(p, cfg) for p in (paths or ())]


def is_evaluable(cf: ClassifiedFile) -> bool:
    """True for files a PR check reads against standards (source or IaC)."""
    return cf.kind in (KIND_SOURCE, KIND_IAC)


def is_entry_point(cf: ClassifiedFile) -> bool:
    return cf.kind == KIND_SOURCE and cf.role == ROLE_ENTRY_POINT


def entry_point_name(cf: ClassifiedFile) -> str:
    """Human name of the unit a file belongs to.

    ``lambda/<fn>/handler.py`` -> ``<fn>``; ``cmd/<x>/main.go`` -> ``<x>``;
    ``Program.cs`` -> its parent directory; otherwise the file stem. Never
    empty: falls back to the basename, then the raw path.
    """
    norm = _normalize_path(cf.path or "")
    parts = norm.split("/") if norm else []
    if not parts:
        return cf.path or "unknown"
    dirs, basename = parts[:-1], parts[-1]

    name = ""
    if basename == "handler.py" and len(dirs) >= 2 and dirs[-2] == "lambda":
        name = dirs[-1]
    elif cf.language == "go" and _go_cmd_name(dirs) is not None:
        name = _go_cmd_name(dirs) or ""
    elif basename == "Program.cs" and dirs:
        name = dirs[-1]
    else:
        name = os.path.splitext(basename)[0]
    return name or basename or norm


def display_language(language: Optional[str]) -> str:
    """Human-readable language name; unknown or None -> ``"other"``."""
    if not language:
        return "other"
    return _DISPLAY_LANGUAGE.get(language, "other")


def max_files_per_check() -> int:
    """Per-check file cap: ``PR_CHECK_MAX_FILES_PER_CHECK`` when it is an
    integer >= 1, else 25."""
    raw = os.environ.get(_MAX_FILES_ENV)
    if raw is None or not raw.strip():
        return _DEFAULT_MAX_FILES_PER_CHECK
    try:
        value = int(raw.strip())
    except ValueError:
        logger.warning(f"{_LOG_PREFIX} Invalid {_MAX_FILES_ENV}={raw!r}; using {_DEFAULT_MAX_FILES_PER_CHECK}")
        return _DEFAULT_MAX_FILES_PER_CHECK
    if value < 1:
        logger.warning(f"{_LOG_PREFIX} {_MAX_FILES_ENV}={value} is below 1; using {_DEFAULT_MAX_FILES_PER_CHECK}")
        return _DEFAULT_MAX_FILES_PER_CHECK
    return value
