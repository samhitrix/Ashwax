"""The watcher is read-only: it must never import an order path."""

from __future__ import annotations

import ast
import subprocess
import sys
from pathlib import Path

FORBIDDEN = (
    "src.brokers",
    "src.execution",
    "src.orchestrator",
    "src.paper_trading",
    "src.options",
    "kiteconnect",
)
PKG = Path(__file__).resolve().parents[3] / "src" / "watcher"


def _violations() -> list[str]:
    bad: list[str] = []
    for path in PKG.rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            mods: list[str] = []
            if isinstance(node, ast.Import):
                mods = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom):
                mods = [node.module or ""]
                # `from src import brokers` style
                mods += [f"{node.module}.{a.name}" for a in node.names if node.module]
            for m in mods:
                if any(m == f or m.startswith(f + ".") for f in FORBIDDEN):
                    bad.append(f"{path.name}:{node.lineno} imports {m}")
    return bad


def test_watcher_imports_no_order_paths() -> None:
    assert list(PKG.rglob("*.py")), "src/watcher not found"
    assert _violations() == []


def test_importing_the_watcher_pulls_in_no_order_path_transitively() -> None:
    """The AST test above sees only direct imports; this one sees what really loads."""
    code = (
        "import sys; sys.path.insert(0, sys.argv[1]); import src.watcher.__main__;"
        f"names = {FORBIDDEN!r};"
        "bad = sorted(m for m in sys.modules if any(m == f or m.startswith(f + '.') for f in names));"
        "print(' '.join(bad))"
    )
    out = subprocess.run(  # noqa: S603 - fixed argv, no untrusted input
        [sys.executable, "-I", "-c", code, str(PKG.parents[1])],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert out.returncode == 0, out.stderr[-500:]
    assert out.stdout.strip() == "", f"importing src.watcher.__main__ loads: {out.stdout.split()}"
