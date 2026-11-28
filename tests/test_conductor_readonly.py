"""Stage 1 of the conductor only watches and plans: no code path from it may
write to PVE or PBS, and its model, planner and resolver stay pure (AST rule)."""

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent / "app" / "services"
WRITERS = {"api_send", "api_upload", "_send_body"}
# What the observer and the dry run read through: GET helpers only.
READ_PATHS = ["conductor/observer.py", "conductor/dryrun.py", "pbs.py", "proxmox.py", "proxmox_progress.py"]
PURE = ["conductor/model.py", "conductor/planner.py", "conductor/settings.py"]


def _tree(relative: str) -> ast.Module:
    return ast.parse((ROOT / relative).read_text(encoding="utf-8"))


def _names(tree: ast.Module) -> set[str]:
    found = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Name):
            found.add(node.id)
        elif isinstance(node, ast.Attribute):
            found.add(node.attr)
        elif isinstance(node, ast.ImportFrom):
            found |= {alias.name for alias in node.names}
            found.add(node.module or "")
        elif isinstance(node, ast.Import):
            found |= {alias.name for alias in node.names}
    return found


def test_observer_and_its_read_paths_never_write():
    for relative in READ_PATHS:
        names = _names(_tree(relative))
        assert not names & WRITERS, f"{relative} uses {sorted(names & WRITERS)}"
        assert not any("restore_server" in n or "restore_orchestrator" in n for n in names), relative


def test_model_planner_and_settings_are_pure():
    for relative in PURE:
        modules = set()
        for node in ast.walk(_tree(relative)):
            if isinstance(node, ast.ImportFrom):
                modules.add(node.module or "")
            elif isinstance(node, ast.Import):
                modules |= {alias.name for alias in node.names}
        app_modules = {m for m in modules if m.startswith("app")}
        assert app_modules <= {"app.services.conductor.model", "app.services.conductor.settings"}, (
            relative,
            app_modules,
        )
