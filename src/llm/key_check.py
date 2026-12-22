"""Why does the dashboard say NO_KEY? Run:  python -m src.llm.key_check

Prints, for each LLM key variable, what the project ``.env`` file contains and what this process
sees, plus the usual mistakes (a commented line, ``.env.txt``, a blank line masking a value). It
NEVER prints a key: only "set (N chars)", "empty", "commented out" or "missing".
"""

from __future__ import annotations

import os
import re
from pathlib import Path

ROOT = Path(__file__).parent.parent.parent
KEYS = (
    "GEMINI_API_KEY",
    "GROQ_API_KEY",
    "ANTHROPIC_API_KEY",
    "CLOUDFLARE_API_TOKEN",
    "CLOUDFLARE_ACCOUNT_ID",
)


def file_state(text: str, name: str) -> str:
    """State of ``name`` in .env text: 'set (N chars)', 'empty', 'commented out' or 'missing'."""
    live = re.search(rf"^[ \t]*{name}[ \t]*=(.*)$", text, re.M)
    if live:
        value = live.group(1).split(" #", 1)[0].strip().strip("\"'")
        return f"set ({len(value)} chars)" if value else "empty"
    if re.search(rf"^[ \t]*#[ \t]*{name}[ \t]*=", text, re.M):
        return "commented out (remove the leading #)"
    return "missing"


def report(root: Path = ROOT) -> list[str]:
    """The lines to print. Pure apart from reading files and the environment."""
    lines: list[str] = []
    env = root / ".env"
    text = env.read_text(encoding="utf-8", errors="replace") if env.exists() else ""
    lines.append(f".env read: {env} ({'found' if env.exists() else 'NOT FOUND'})")
    for stray in (".env.txt", ".env.example.txt", ".env.env"):
        if (root / stray).exists():
            lines.append(f"WARNING: {stray} exists. Notepad adds .txt; AshwaX only reads '.env'.")
    for name in KEYS:
        proc = os.environ.get(name, None)
        seen = "missing" if proc is None else ("empty" if not proc.strip() else "set")
        lines.append(f"{name:24} in .env: {file_state(text, name):38} this process: {seen}")
    lines.append(
        "A key added to .env is read when AshwaX starts: restart the service/launcher after editing."
    )
    return lines


def main() -> None:
    from dotenv import load_dotenv

    load_dotenv(ROOT / ".env")
    print("\n".join(report()))


if __name__ == "__main__":
    main()
