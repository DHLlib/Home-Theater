"""领域包依赖方向护栏（阶段 1）。

这些断言只约束已经拆出的 services 子包，防止后续重构把 API 或上层编排
反向依赖写回基础领域。扁平模块将在后续阶段继续迁移。
"""
from __future__ import annotations

import ast
from pathlib import Path

import pytest

SERVICES = Path(__file__).resolve().parents[1] / "app" / "services"

# key = 当前包；value = 禁止依赖的 services 子包
FORBIDDEN = {
    "shared": {
        "sources",
        "catalog",
        "playback",
        "downloads",
        "ingest",
        "sites",
        "operations",
        "settings",
    },
    "sources": {
        "catalog",
        "playback",
        "downloads",
        "ingest",
        "sites",
        "operations",
        "settings",
    },
    "playback": {
        "catalog",
        "downloads",
        "ingest",
        "sites",
        "operations",
        "settings",
    },
    "downloads": {"catalog", "ingest", "sites", "operations", "settings"},
    "catalog": {"downloads", "ingest", "sites", "operations", "settings"},
    "ingest": {"downloads", "sites", "settings"},
    "sites": {"downloads", "ingest", "operations", "settings", "playback"},
    "operations": {"catalog", "downloads", "sites", "settings"},
    "settings": {"sources", "catalog", "downloads", "ingest", "sites", "operations"},
}


def _service_imports(package: str) -> set[str]:
    imported: set[str] = set()
    for path in (SERVICES / package).rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module:
                module = node.module
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    _collect_import(alias.name, imported)
                continue
            else:
                continue
            _collect_import(module, imported)
    return imported


def _collect_import(module: str, imported: set[str]) -> None:
    parts = module.split(".")
    if len(parts) >= 3 and parts[0] == "app" and parts[1] == "services":
        imported.add(parts[2])


@pytest.mark.parametrize("package", sorted(FORBIDDEN))
def test_domain_does_not_import_forbidden_package(package: str) -> None:
    imports = _service_imports(package)
    forbidden = sorted(imports & FORBIDDEN[package])
    assert not forbidden, f"{package} 不得依赖 {forbidden}"


def test_service_root_has_no_flat_modules() -> None:
    flat = [
        path.name
        for path in SERVICES.glob("*.py")
        if path.name != "__init__.py"
    ]
    assert not flat, f"services 根目录仍有未迁移模块：{flat}"


def test_domains_do_not_import_api() -> None:
    for package in FORBIDDEN:
        for path in (SERVICES / package).rglob("*.py"):
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for node in ast.walk(tree):
                modules: list[str] = []
                if isinstance(node, ast.ImportFrom) and node.module:
                    modules.append(node.module)
                elif isinstance(node, ast.Import):
                    modules.extend(alias.name for alias in node.names)
                for module in modules:
                    assert not module.startswith("app.api"), (
                        f"{path.relative_to(SERVICES)} 不得依赖 API 层：{module}"
                    )
