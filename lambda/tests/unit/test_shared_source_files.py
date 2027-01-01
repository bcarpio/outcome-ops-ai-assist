# Copyright 2025-2026 OutcomeOps
# SPDX-License-Identifier: Apache-2.0
"""Unit tests for shared/source_files.py (path-only file classifier, ADR-064)."""

import logging
import os
import sys

import pytest

_LAMBDA_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "../.."))
if _LAMBDA_ROOT not in sys.path:
    sys.path.insert(0, _LAMBDA_ROOT)

from shared import source_files as sf  # noqa: E402
from shared.source_files import (  # noqa: E402
    KIND_CONFIG,
    KIND_DOCS,
    KIND_IAC,
    KIND_OTHER,
    KIND_SOURCE,
    KIND_TEST,
    KIND_VENDORED,
    ROLE_ENTRY_POINT,
    ROLE_MODULE,
    ROLE_NONE,
    ClassifiedFile,
    ClassifierConfig,
    classify_file,
    classify_files,
    display_language,
    entry_point_name,
    is_entry_point,
    is_evaluable,
    max_files_per_check,
)


# ============================================================================
# classify_file: one row per language / kind
# ============================================================================

# (path, language, kind, role, framework_hint)
CLASSIFY_CASES = [
    # Python
    ("lambda/chat/handler.py", "python", KIND_SOURCE, ROLE_ENTRY_POINT, "aws-lambda"),
    ("lambda/shared/retrieval.py", "python", KIND_SOURCE, ROLE_MODULE, None),
    ("lambda/tests/unit/test_x.py", "python", KIND_TEST, ROLE_NONE, None),
    ("app/lambda_function.py", "python", KIND_SOURCE, ROLE_ENTRY_POINT, "aws-lambda"),
    ("services/api/main.py", "python", KIND_SOURCE, ROLE_ENTRY_POINT, None),
    ("pkg/conftest.py", "python", KIND_TEST, ROLE_NONE, None),
    ("pkg/orders_test.py", "python", KIND_TEST, ROLE_NONE, None),
    ("pkg/__pycache__/x.cpython-312.pyc", None, KIND_VENDORED, ROLE_NONE, None),
    ("api/orders_pb2.py", "python", KIND_VENDORED, ROLE_NONE, None),
    # Terraform
    ("terraform/main.tf", "terraform", KIND_IAC, ROLE_NONE, None),
    ("infra/network/main.tf", "terraform", KIND_IAC, ROLE_NONE, None),
    ("terraform/prd.tfvars.example", None, KIND_CONFIG, ROLE_NONE, None),
    ("terraform/x.tfvars", None, KIND_CONFIG, ROLE_NONE, None),
    ("terraform/.terraform.lock.hcl", None, KIND_VENDORED, ROLE_NONE, None),
    # Java / Kotlin / Scala
    ("src/main/java/com/acme/OrderController.java", "java", KIND_SOURCE, ROLE_ENTRY_POINT, "spring"),
    ("src/main/java/com/acme/OrderApplication.java", "java", KIND_SOURCE, ROLE_ENTRY_POINT, "spring"),
    ("src/main/java/com/acme/OrderResource.java", "java", KIND_SOURCE, ROLE_ENTRY_POINT, None),
    ("src/main/java/com/acme/OrderService.java", "java", KIND_SOURCE, ROLE_MODULE, None),
    ("src/main/java/com/acme/Latest.java", "java", KIND_SOURCE, ROLE_MODULE, None),
    ("src/test/java/com/acme/OrderServiceTest.java", "java", KIND_TEST, ROLE_NONE, None),
    ("it/com/acme/OrderFlowIT.java", "java", KIND_TEST, ROLE_NONE, None),
    ("app/src/main/kotlin/OrderHandler.kt", "kotlin", KIND_SOURCE, ROLE_ENTRY_POINT, None),
    ("app/OrderServiceTest.kt", "kotlin", KIND_TEST, ROLE_NONE, None),
    ("build.gradle.kts", None, KIND_CONFIG, ROLE_NONE, None),
    ("src/main/scala/Orders.scala", "scala", KIND_SOURCE, ROLE_MODULE, None),
    ("pom.xml", None, KIND_CONFIG, ROLE_NONE, None),
    ("target/classes/Order.class", None, KIND_VENDORED, ROLE_NONE, None),
    # C#
    ("src/Ordering.API/Controllers/OrdersController.cs", "csharp", KIND_SOURCE, ROLE_ENTRY_POINT, "aspnet"),
    ("src/Ordering.API/Program.cs", "csharp", KIND_SOURCE, ROLE_ENTRY_POINT, "aspnet"),
    ("src/Ordering.API/OrderEndpoints.cs", "csharp", KIND_SOURCE, ROLE_ENTRY_POINT, "aspnet"),
    ("src/Ordering.API/NotificationsHub.cs", "csharp", KIND_SOURCE, ROLE_ENTRY_POINT, None),
    ("tests/Ordering.UnitTests/OrderTests.cs", "csharp", KIND_TEST, ROLE_NONE, None),
    ("src/Ordering.FunctionalTests/Flow.cs", "csharp", KIND_TEST, ROLE_NONE, None),
    ("src/Ordering.Domain/OrderTest.cs", "csharp", KIND_TEST, ROLE_NONE, None),
    ("src/Ordering.Domain/Order.cs", "csharp", KIND_SOURCE, ROLE_MODULE, None),
    ("src/Ordering.Domain/Contest.cs", "csharp", KIND_SOURCE, ROLE_MODULE, None),
    ("src/Ordering.Domain/Form1.Designer.cs", "csharp", KIND_VENDORED, ROLE_NONE, None),
    ("src/Ordering.Domain/Order.g.cs", "csharp", KIND_VENDORED, ROLE_NONE, None),
    ("src/Ordering.API/obj/Debug/x.cs", "csharp", KIND_VENDORED, ROLE_NONE, None),
    ("src/Ordering.API/Ordering.API.csproj", None, KIND_CONFIG, ROLE_NONE, None),
    ("Ordering.sln", None, KIND_CONFIG, ROLE_NONE, None),
    # Go
    ("cmd/server/main.go", "go", KIND_SOURCE, ROLE_ENTRY_POINT, "go-main"),
    ("cmd/worker/run.go", "go", KIND_SOURCE, ROLE_ENTRY_POINT, None),
    ("internal/orders/orders_handler.go", "go", KIND_SOURCE, ROLE_ENTRY_POINT, None),
    ("internal/handlers/orders.go", "go", KIND_SOURCE, ROLE_ENTRY_POINT, None),
    ("internal/orders/service.go", "go", KIND_SOURCE, ROLE_MODULE, None),
    ("internal/orders/service_test.go", "go", KIND_TEST, ROLE_NONE, None),
    ("internal/orders/testdata/fixture.go", "go", KIND_TEST, ROLE_NONE, None),
    ("api/orders.pb.go", "go", KIND_VENDORED, ROLE_NONE, None),
    ("vendor/github.com/x/y.go", "go", KIND_VENDORED, ROLE_NONE, None),
    ("go.sum", None, KIND_VENDORED, ROLE_NONE, None),
    ("go.mod", None, KIND_CONFIG, ROLE_NONE, None),
    # TypeScript / JavaScript
    ("src/routes/orders.ts", "typescript", KIND_SOURCE, ROLE_ENTRY_POINT, None),
    ("src/lib/math.ts", "typescript", KIND_SOURCE, ROLE_MODULE, None),
    ("src/lib/math.test.ts", "typescript", KIND_TEST, ROLE_NONE, None),
    ("src/lib/math.spec.tsx", "typescript", KIND_TEST, ROLE_NONE, None),
    ("src/__tests__/math.ts", "typescript", KIND_TEST, ROLE_NONE, None),
    ("src/orders/orders.controller.ts", "typescript", KIND_SOURCE, ROLE_ENTRY_POINT, None),
    ("app/api/orders/route.ts", "typescript", KIND_SOURCE, ROLE_ENTRY_POINT, None),
    ("web/pages/api/orders.js", "javascript", KIND_SOURCE, ROLE_ENTRY_POINT, None),
    ("ui/server/index.js", "javascript", KIND_SOURCE, ROLE_ENTRY_POINT, None),
    ("ui/src/lib/api.mjs", "javascript", KIND_SOURCE, ROLE_MODULE, None),
    ("ui/node_modules/react/index.js", "javascript", KIND_VENDORED, ROLE_NONE, None),
    ("ui/public/app.min.js", "javascript", KIND_VENDORED, ROLE_NONE, None),
    ("ui/dist/bundle.js", "javascript", KIND_VENDORED, ROLE_NONE, None),
    ("ui/package-lock.json", None, KIND_VENDORED, ROLE_NONE, None),
    ("package.json", None, KIND_CONFIG, ROLE_NONE, None),
    ("ui/tsconfig.node.json", None, KIND_CONFIG, ROLE_NONE, None),
    # ABAP
    ("src/zcl_order.clas.abap", "abap", KIND_SOURCE, ROLE_MODULE, None),
    # Ruby / PHP / Rust / C / C++ / Swift / shell
    ("app/controllers/orders_controller.rb", "ruby", KIND_SOURCE, ROLE_ENTRY_POINT, None),
    ("config.ru", "ruby", KIND_SOURCE, ROLE_ENTRY_POINT, None),
    ("app/models/order.rb", "ruby", KIND_SOURCE, ROLE_MODULE, None),
    ("lib/order_spec.rb", "ruby", KIND_TEST, ROLE_NONE, None),
    ("src/Http/OrderController.php", "php", KIND_SOURCE, ROLE_ENTRY_POINT, None),
    ("public/index.php", "php", KIND_SOURCE, ROLE_ENTRY_POINT, None),
    ("src/OrderTest.php", "php", KIND_TEST, ROLE_NONE, None),
    ("src/main.rs", "rust", KIND_SOURCE, ROLE_ENTRY_POINT, None),
    ("src/orders.rs", "rust", KIND_SOURCE, ROLE_MODULE, None),
    ("Cargo.lock", None, KIND_VENDORED, ROLE_NONE, None),
    ("src/orders.c", "c", KIND_SOURCE, ROLE_MODULE, None),
    ("include/orders.h", "c", KIND_SOURCE, ROLE_MODULE, None),
    ("src/orders.cpp", "cpp", KIND_SOURCE, ROLE_MODULE, None),
    ("Sources/Orders.swift", "swift", KIND_SOURCE, ROLE_MODULE, None),
    ("scripts/deploy.sh", "shell", KIND_SOURCE, ROLE_MODULE, None),
    # Helm / Kubernetes / CloudFormation / Docker
    ("charts/api/templates/deployment.yaml", "helm", KIND_IAC, ROLE_NONE, None),
    ("charts/api/templates/NOTES.txt", "helm", KIND_IAC, ROLE_NONE, None),
    ("charts/api/Chart.yaml", "helm", KIND_IAC, ROLE_NONE, None),
    ("k8s/deployment.yaml", "kubernetes", KIND_IAC, ROLE_NONE, None),
    ("deploy/overlays/prod/kustomization.yaml", "kubernetes", KIND_IAC, ROLE_NONE, None),
    ("template.yaml", "cloudformation", KIND_IAC, ROLE_NONE, None),
    ("stacks/network.template.json", "cloudformation", KIND_IAC, ROLE_NONE, None),
    ("cfn/vpc.yml", "cloudformation", KIND_IAC, ROLE_NONE, None),
    ("Dockerfile", "dockerfile", KIND_IAC, ROLE_NONE, None),
    ("docker/api.dockerfile", "dockerfile", KIND_IAC, ROLE_NONE, None),
    ("Dockerfile.dev", "dockerfile", KIND_IAC, ROLE_NONE, None),
    # Docs / config / other
    ("docs/adr/ADR-001.md", None, KIND_DOCS, ROLE_NONE, None),
    ("docs/diagrams/flow.drawio", None, KIND_DOCS, ROLE_NONE, None),
    ("README.rst", None, KIND_DOCS, ROLE_NONE, None),
    ("LICENSE", None, KIND_DOCS, ROLE_NONE, None),
    ("notes.txt", None, KIND_DOCS, ROLE_NONE, None),
    ("lambda/chat/requirements.txt", None, KIND_CONFIG, ROLE_NONE, None),
    ("pyproject.toml", None, KIND_CONFIG, ROLE_NONE, None),
    (".github/workflows/ci.yml", None, KIND_CONFIG, ROLE_NONE, None),
    ("src/main/resources/application.properties", None, KIND_CONFIG, ROLE_NONE, None),
    ("Makefile", None, KIND_OTHER, ROLE_NONE, None),
    ("assets/logo.png", None, KIND_OTHER, ROLE_NONE, None),
]


@pytest.mark.parametrize("path,language,kind,role,hint", CLASSIFY_CASES)
def test_classify_file(path, language, kind, role, hint):
    cf = classify_file(path)
    assert cf == ClassifiedFile(path, language, kind, role, hint)


# ============================================================================
# entry_point_name
# ============================================================================

ENTRY_POINT_NAME_CASES = [
    ("lambda/chat/handler.py", "chat"),
    ("app/lambda_function.py", "lambda_function"),
    ("services/api/main.py", "main"),
    ("src/main/java/com/acme/OrderController.java", "OrderController"),
    ("src/main/java/com/acme/OrderApplication.java", "OrderApplication"),
    ("src/Ordering.API/Controllers/OrdersController.cs", "OrdersController"),
    ("src/Ordering.API/Program.cs", "Ordering.API"),
    ("cmd/server/main.go", "server"),
    ("cmd/worker/run.go", "worker"),
    ("internal/orders/orders_handler.go", "orders_handler"),
    ("src/routes/orders.ts", "orders"),
    ("src/orders/orders.controller.ts", "orders.controller"),
    ("app/api/orders/route.ts", "route"),
    ("app/controllers/orders_controller.rb", "orders_controller"),
    ("config.ru", "config"),
    ("src/Http/OrderController.php", "OrderController"),
    ("src/main.rs", "main"),
]


@pytest.mark.parametrize("path,expected", ENTRY_POINT_NAME_CASES)
def test_entry_point_name(path, expected):
    cf = classify_file(path)
    assert is_entry_point(cf)
    assert entry_point_name(cf) == expected


def test_entry_point_name_program_cs_at_root_falls_back_to_stem():
    assert entry_point_name(classify_file("Program.cs")) == "Program"


def test_entry_point_name_never_empty():
    assert entry_point_name(ClassifiedFile(".env", None, KIND_OTHER, ROLE_NONE)) == ".env"
    assert entry_point_name(ClassifiedFile("", None, KIND_OTHER, ROLE_NONE)) == "unknown"
    assert entry_point_name(ClassifiedFile("lambda/handler.py", "python", KIND_SOURCE, ROLE_ENTRY_POINT)) == "handler"


# ============================================================================
# Config-driven behavior
# ============================================================================


def test_exclude_patterns_force_other():
    cfg = ClassifierConfig(exclude_patterns=("src/generated/*", "*.gen.ts"))
    assert classify_file("src/generated/orders.py", cfg).kind == KIND_OTHER
    assert classify_file("src/lib/a.gen.ts", cfg) == ClassifiedFile("src/lib/a.gen.ts", None, KIND_OTHER, ROLE_NONE)
    assert classify_file("src/lib/a.ts", cfg).kind == KIND_SOURCE


def test_exclude_patterns_win_over_iac_and_tests():
    cfg = ClassifierConfig(exclude_patterns=("terraform/*", "tests/*"))
    assert classify_file("terraform/main.tf", cfg).kind == KIND_OTHER
    assert classify_file("tests/test_a.py", cfg).kind == KIND_OTHER


def test_non_terraform_infra_tool_marks_infra_dir_as_iac():
    cfg = ClassifierConfig(infra_dir="infra", infra_tool="Pulumi")
    cfg = ClassifierConfig.from_dict(cfg.to_dict())
    assert classify_file("infra/index.ts", cfg) == ClassifiedFile("infra/index.ts", "pulumi", KIND_IAC, ROLE_NONE)
    assert classify_file("infra/Pulumi.yaml", cfg).language == "pulumi"
    # Docs and tests under the infra dir are not IaC; .tf stays Terraform.
    assert classify_file("infra/README.md", cfg).kind == KIND_DOCS
    assert classify_file("infra/tests/index.test.ts", cfg).kind == KIND_TEST
    assert classify_file("infra/legacy/main.tf", cfg).language == "terraform"
    # Outside the infra dir, classification is unchanged.
    assert classify_file("src/index.ts", cfg).kind == KIND_SOURCE


def test_terraform_infra_tool_does_not_claim_infra_dir():
    assert classify_file("terraform/scripts/helper.py").kind == KIND_SOURCE


def test_source_roots_do_not_narrow_classification():
    cfg = ClassifierConfig(source_roots=("services",))
    assert classify_file("lib/orders.py", cfg).kind == KIND_SOURCE
    assert classify_file("services/orders/handler.py", cfg).kind == KIND_SOURCE


def test_source_roots_widen_over_vendored_and_docs_segments():
    cfg = ClassifierConfig(source_roots=("tools/build", "docs"))
    assert classify_file("tools/build/compile.py").kind == KIND_VENDORED
    assert classify_file("tools/build/compile.py", cfg).kind == KIND_SOURCE
    assert classify_file("docs/gen/site.py").kind == KIND_DOCS
    assert classify_file("docs/gen/site.py", cfg).kind == KIND_SOURCE
    # A vendored segment below the root still counts.
    assert classify_file("tools/build/node_modules/x.js", cfg).kind == KIND_VENDORED


def test_polyglot_repo_classifies_each_file_by_its_own_language():
    paths = ["lambda/chat/handler.py", "ui/src/App.tsx", "cmd/api/main.go", "terraform/main.tf"]
    results = classify_files(paths)
    assert [r.path for r in results] == paths
    assert [r.language for r in results] == ["python", "typescript", "go", "terraform"]
    assert [is_evaluable(r) for r in results] == [True, True, True, True]


# ============================================================================
# Input handling / edge cases
# ============================================================================


def test_path_normalization_keeps_original_path():
    cf = classify_file("./lambda\\chat\\handler.py")
    assert cf.path == "./lambda\\chat\\handler.py"
    assert cf.kind == KIND_SOURCE and cf.framework_hint == "aws-lambda"
    assert classify_file("/terraform/main.tf").kind == KIND_IAC


def test_blank_path_is_other():
    assert classify_file("") == ClassifiedFile("", None, KIND_OTHER, ROLE_NONE)
    assert classify_file("   ").kind == KIND_OTHER


@pytest.mark.parametrize("bad", [None, 3, ["a.py"]])
def test_non_string_path_raises(bad):
    with pytest.raises(TypeError):
        classify_file(bad)


def test_classify_files_empty_and_none():
    assert classify_files([]) == []
    assert classify_files(None) == []


def test_classify_files_accepts_generator_and_config():
    cfg = ClassifierConfig(exclude_patterns=("*.py",))
    out = classify_files((p for p in ["a.py", "b.go"]), cfg)
    assert [c.kind for c in out] == [KIND_OTHER, KIND_SOURCE]


def test_is_evaluable_and_is_entry_point():
    assert is_evaluable(classify_file("terraform/main.tf"))
    assert is_evaluable(classify_file("lambda/shared/retrieval.py"))
    assert not is_evaluable(classify_file("docs/x.md"))
    assert not is_evaluable(classify_file("lambda/tests/unit/test_x.py"))
    assert not is_entry_point(classify_file("lambda/shared/retrieval.py"))
    assert not is_entry_point(classify_file("terraform/main.tf"))


# ============================================================================
# ClassifierConfig
# ============================================================================


def test_from_dict_none_and_empty_give_defaults():
    assert ClassifierConfig.from_dict(None) == ClassifierConfig()
    assert ClassifierConfig.from_dict({}) == ClassifierConfig()
    assert ClassifierConfig.from_dict({"unknown": 1}) == ClassifierConfig()


def test_defaults():
    cfg = ClassifierConfig()
    assert cfg.source_roots == ()
    assert cfg.exclude_patterns == ()
    assert cfg.infra_dir == "terraform"
    assert cfg.infra_tool == "terraform"


def test_to_dict_round_trips_and_is_json_safe():
    import json

    cfg = ClassifierConfig(
        source_roots=("src", "lib"), exclude_patterns=("*.gen.py",), infra_dir="infra", infra_tool="pulumi",
    )
    d = cfg.to_dict()
    assert d == {
        "source_roots": ["src", "lib"],
        "exclude_patterns": ["*.gen.py"],
        "infra_dir": "infra",
        "infra_tool": "pulumi",
    }
    assert json.loads(json.dumps(d)) == d
    assert ClassifierConfig.from_dict(d) == cfg


def test_from_dict_invalid_values_fall_back_and_log(caplog):
    with caplog.at_level(logging.WARNING):
        cfg = ClassifierConfig.from_dict({
            "source_roots": 5,
            "exclude_patterns": ["ok/*", 7, ""],
            "infra_dir": "",
            "infra_tool": 3,
        })
    assert cfg.source_roots == ()
    assert cfg.exclude_patterns == ("ok/*",)
    assert cfg.infra_dir == "terraform"
    assert cfg.infra_tool == "terraform"
    assert "[source-files]" in caplog.text
    assert "source_roots" in caplog.text


def test_from_dict_string_value_and_slash_normalization():
    cfg = ClassifierConfig.from_dict({"source_roots": "./src/", "infra_dir": "/infra/", "infra_tool": " CDK "})
    assert cfg.source_roots == ("src",)
    assert cfg.infra_dir == "infra"
    assert cfg.infra_tool == "cdk"


def test_from_dict_non_dict_gives_defaults(caplog):
    with caplog.at_level(logging.WARNING):
        assert ClassifierConfig.from_dict(["x"]) == ClassifierConfig()
    assert "[source-files]" in caplog.text


def test_from_repo_config_with_default_repo_config():
    from shared.repo_config import get_default_config

    assert ClassifierConfig.from_repo_config(get_default_config()) == ClassifierConfig()


def test_from_repo_config_with_populated_repo_config():
    from shared.repo_config import RepoConfig

    rc = RepoConfig(
        code_generation={"source_roots": ["services"], "exclude_patterns": ["*.generated.py"]},
        infrastructure={"tool": "cloudformation", "directory": "stacks"},
    )
    assert ClassifierConfig.from_repo_config(rc) == ClassifierConfig(
        source_roots=("services",),
        exclude_patterns=("*.generated.py",),
        infra_dir="stacks",
        infra_tool="cloudformation",
    )


def test_from_repo_config_with_raw_dict():
    raw = {
        "code_generation": {"source_roots": ["pkg"], "exclude_patterns": ["gen/*"]},
        "infrastructure": {"tool": "pulumi", "directory": "infra"},
    }
    assert ClassifierConfig.from_repo_config(raw) == ClassifierConfig(
        source_roots=("pkg",), exclude_patterns=("gen/*",), infra_dir="infra", infra_tool="pulumi",
    )


def test_from_repo_config_with_partial_or_malformed_raw_dict():
    assert ClassifierConfig.from_repo_config({"infrastructure": None}) == ClassifierConfig()
    assert ClassifierConfig.from_repo_config({"code_generation": "x", "infrastructure": []}) == ClassifierConfig()


def test_from_repo_config_with_flat_dict_uses_from_dict():
    d = ClassifierConfig(infra_dir="infra", infra_tool="pulumi").to_dict()
    assert ClassifierConfig.from_repo_config(d) == ClassifierConfig(infra_dir="infra", infra_tool="pulumi")


def test_from_repo_config_with_none_and_unrelated_object():
    assert ClassifierConfig.from_repo_config(None) == ClassifierConfig()
    assert ClassifierConfig.from_repo_config(object()) == ClassifierConfig()


# ============================================================================
# display_language
# ============================================================================


@pytest.mark.parametrize("language,expected", [
    ("python", "Python"), ("typescript", "TypeScript"), ("javascript", "JavaScript"),
    ("java", "Java"), ("kotlin", "Kotlin"), ("scala", "Scala"), ("csharp", "C#"),
    ("go", "Go"), ("abap", "ABAP"), ("ruby", "Ruby"), ("php", "PHP"), ("rust", "Rust"),
    ("c", "C"), ("cpp", "C++"), ("swift", "Swift"), ("shell", "shell"),
    ("terraform", "Terraform"), ("cloudformation", "CloudFormation"),
    ("kubernetes", "Kubernetes"), ("helm", "Helm"), ("dockerfile", "Dockerfile"),
    (None, "other"), ("", "other"), ("cobol", "other"),
])
def test_display_language(language, expected):
    assert display_language(language) == expected


# ============================================================================
# max_files_per_check
# ============================================================================


@pytest.mark.parametrize("value,expected", [
    (None, 25), ("10", 10), (" 7 ", 7), ("0", 25), ("-3", 25), ("abc", 25), ("", 25),
])
def test_max_files_per_check(monkeypatch, value, expected):
    if value is None:
        monkeypatch.delenv("PR_CHECK_MAX_FILES_PER_CHECK", raising=False)
    else:
        monkeypatch.setenv("PR_CHECK_MAX_FILES_PER_CHECK", value)
    assert max_files_per_check() == expected


def test_max_files_per_check_logs_invalid_value(monkeypatch, caplog):
    monkeypatch.setenv("PR_CHECK_MAX_FILES_PER_CHECK", "abc")
    with caplog.at_level(logging.WARNING):
        assert max_files_per_check() == 25
    assert "PR_CHECK_MAX_FILES_PER_CHECK" in caplog.text


def test_module_imports_only_stdlib():
    import ast

    with open(sf.__file__) as fh:
        tree = ast.parse(fh.read())
    roots = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            roots.update(a.name.split(".")[0] for a in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            roots.add(node.module.split(".")[0])
    assert roots <= {"__future__", "fnmatch", "logging", "os", "dataclasses", "typing"}
