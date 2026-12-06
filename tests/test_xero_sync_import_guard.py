"""AC1 of .agents/specs/xero_sync.md: no request handler can run Xero sync code.

The founder's rule: "a standalone service that handles all xero syncing so we don't use app threads". So
``app.features.crm.services.xero_sync_service`` (``XeroSyncService``) must not be importable from any module
that defines a Flask route, directly or through any chain of imports, including imports inside functions
(the pattern every lazy import in this codebase uses). It is imported only by the worker, the CLI, and
``costing/enable.py`` (which the CLI alone calls).

Static, over the source: it sees a lazy import on a branch no test exercises, which a runtime check would not.
"""

from __future__ import annotations

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
APP = ROOT / "app"
SYNC_MODULE = "app.features.crm.services.xero_sync_service"
ALLOWED_IMPORTERS = {
    "app.features.xero_sync.services.runner",
    "app.features.costing.enable",
}


def _module_name(path: Path) -> str:
    rel = path.relative_to(ROOT).with_suffix("")
    parts = list(rel.parts)
    if parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts)


def _modules() -> dict[str, Path]:
    return {_module_name(p): p for p in APP.rglob("*.py") if "__pycache__" not in p.parts}


def _resolve(current: str, is_pkg: bool, node: ast.ImportFrom) -> str:
    if node.level == 0:
        return node.module or ""
    base = current.split(".") if is_pkg else current.split(".")[:-1]
    base = base[: len(base) - (node.level - 1)]
    return ".".join([*base, node.module] if node.module else base)


def _imports(name: str, path: Path, known: set[str]) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    is_pkg = path.name == "__init__.py"
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                found.add(alias.name)
        elif isinstance(node, ast.ImportFrom):
            target = _resolve(name, is_pkg, node)
            found.add(target)
            for alias in node.names:
                sub = f"{target}.{alias.name}"
                if sub in known:  # ``from pkg import module``
                    found.add(sub)
    # Importing a.b.c runs a and a.b too.
    closed: set[str] = set()
    for mod in found:
        parts = mod.split(".")
        for i in range(1, len(parts) + 1):
            prefix = ".".join(parts[:i])
            if prefix in known:
                closed.add(prefix)
    return closed


def _graph() -> dict[str, set[str]]:
    modules = _modules()
    known = set(modules)
    return {name: _imports(name, path, known) for name, path in modules.items()}


def _route_modules(modules: dict[str, Path]) -> set[str]:
    routes = set()
    for name, path in modules.items():
        source = path.read_text(encoding="utf-8")
        if ".route(" in source or "add_url_rule(" in source:
            routes.add(name)
    return routes


def _path_to(graph, start: str, target: str) -> list[str] | None:
    seen = {start}
    stack = [(start, [start])]
    while stack:
        node, path = stack.pop()
        if node == target:
            return path
        for nxt in graph.get(node, ()):
            if nxt not in seen:
                seen.add(nxt)
                stack.append((nxt, [*path, nxt]))
    return None


def test_ac1_no_route_module_can_reach_the_xero_sync_code():
    modules = _modules()
    graph = _graph()
    routes = _route_modules(modules)
    assert len(routes) > 50, "expected to find the app's route modules"
    offenders = {}
    for route_module in sorted(routes):
        path = _path_to(graph, route_module, SYNC_MODULE)
        if path:
            offenders[route_module] = " -> ".join(path)
    assert not offenders, "A request handler can reach XeroSyncService:\n" + "\n".join(offenders.values())


def test_ac1_only_the_worker_and_the_cli_import_the_sync_code():
    graph = _graph()
    importers = {name for name, deps in graph.items() if SYNC_MODULE in deps and name != SYNC_MODULE}
    unexpected = {m for m in importers if m not in ALLOWED_IMPORTERS and not m.startswith("app.cli")}
    assert not unexpected, f"unexpected importers of {SYNC_MODULE}: {sorted(unexpected)}"
    assert "app.features.xero_sync.services.runner" in importers


def test_ac1_the_guard_sees_a_lazy_import_inside_a_function(tmp_path):
    """[CONTROL] the parser must see ``from x import y`` inside a function body, or the guard is blind."""
    module = tmp_path / "probe.py"
    module.write_text(
        "def handler():\n    from app.features.crm.services.xero_sync_service import XeroSyncService\n",
        encoding="utf-8",
    )
    assert SYNC_MODULE in _imports("probe", module, {SYNC_MODULE, "app", "app.features"} | set(_modules()))
