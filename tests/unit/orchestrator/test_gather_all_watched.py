"""Structure tests: every main-gather entry is watched; critical loops tick."""

from __future__ import annotations

import ast
from pathlib import Path

SRC = Path(__file__).resolve().parents[3] / "src" / "orchestrator.py"
TREE = ast.parse(SRC.read_text(encoding="utf-8"))

CRITICAL = [
    "_crm_loop",
    "_monitor_loop",
    "_reconciliation_loop",
    "_closed_fill_sweep_loop",
    "_intraday_signal_scan_loop",
    "_swing_signal_scan_loop",
    "_options_structure_exit_loop",
    "_flattrade_stop_watchdog_loop",
    "_seller_desk_loop",
    "_seller_desk_fast_exit_loop",
    "_options_intraday_short_premium_loop",
    "_options_trend_call_buyer_loop",
    "_ohlcv_intraday_loop",
    "_equity_loop",
]


def _is_gather(n: ast.AST) -> bool:
    return (
        isinstance(n, ast.Call)
        and isinstance(n.func, ast.Attribute)
        and n.func.attr == "gather"
        and isinstance(n.func.value, ast.Name)
        and n.func.value.id == "asyncio"
    )


def _last_gather_in_run() -> ast.Call:
    run = next(
        n for n in ast.walk(TREE) if isinstance(n, ast.AsyncFunctionDef) and n.name == "_run"
    )
    gathers = [n for n in ast.walk(run) if _is_gather(n)]
    return max(gathers, key=lambda n: n.lineno)


def _static_name(arg: ast.expr) -> str | None:
    if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
        return arg.value
    if isinstance(arg, ast.JoinedStr) and arg.values:  # f"_monitor_loop[{i}]" -> prefix
        first = arg.values[0]
        if isinstance(first, ast.Constant) and isinstance(first.value, str):
            return first.value
    return None


def _watched_name(call: ast.expr) -> str | None:
    if (
        isinstance(call, ast.Call)
        and isinstance(call.func, ast.Name)
        and call.func.id == "watched"
        and call.args
    ):
        return _static_name(call.args[0])
    return None


def _entries(call: ast.Call) -> list[ast.expr]:
    """Each positional arg; a starred list/comprehension contributes its element(s)."""
    out: list[ast.expr] = []
    for a in call.args:
        if not isinstance(a, ast.Starred):
            out.append(a)
            continue
        v = a.value
        if isinstance(v, ast.IfExp):  # *([...] if cond else [])
            v = v.body
        if isinstance(v, ast.List):
            out.extend(v.elts)
        elif isinstance(v, ast.GeneratorExp | ast.ListComp):
            out.append(v.elt)
        else:
            out.append(a)  # unrecognised starred shape: will fail the watched check
    return out


def test_every_gather_entry_is_watched() -> None:
    entries = _entries(_last_gather_in_run())
    assert len(entries) > 50
    names = []
    for e in entries:
        name = _watched_name(e)
        assert name, f"unwatched gather entry at line {getattr(e, 'lineno', '?')}"
        names.append(name)
    assert len(names) == len(set(names)), "duplicate watched names"


def test_critical_loops_tick() -> None:
    funcs = {n.name: n for n in ast.walk(TREE) if isinstance(n, ast.AsyncFunctionDef)}
    for name in CRITICAL:
        fn = funcs[name]
        ticks = [
            c
            for c in ast.walk(fn)
            if isinstance(c, ast.Call)
            and isinstance(c.func, ast.Name)
            and c.func.id == "tick"
            and c.args
            and isinstance(c.args[0], ast.Constant)
            and c.args[0].value == name
        ]
        assert ticks, f"{name} has no tick({name!r})"


def test_ticks_sit_at_the_top_of_the_while_loop() -> None:
    funcs = {n.name: n for n in ast.walk(TREE) if isinstance(n, ast.AsyncFunctionDef)}
    for name in CRITICAL:
        whiles = [w for w in ast.walk(funcs[name]) if isinstance(w, ast.While)]
        first_stmts = [w.body[0] for w in whiles]
        assert any(
            isinstance(s, ast.Expr)
            and isinstance(s.value, ast.Call)
            and isinstance(s.value.func, ast.Name)
            and s.value.func.id == "tick"
            for s in first_stmts
        ), f"{name}: tick is not the first statement of a while loop"
