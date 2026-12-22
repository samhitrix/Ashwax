"""API-key lookup that survives a blank inherited variable, the Gemini API version pin, and the
key diagnostic (which must never print a key)."""

from __future__ import annotations

import asyncio

import pytest
from src.llm import key_check, providers


@pytest.fixture
def env_file(tmp_path, monkeypatch):
    path = tmp_path / ".env"
    monkeypatch.setattr(providers, "_ENV_FILE", path)
    monkeypatch.delenv("FAKE_KEY", raising=False)
    return path


def test_blank_process_variable_does_not_hide_the_value_in_env_file(env_file, monkeypatch) -> None:
    env_file.write_text("FAKE_KEY=abc123\n", encoding="utf-8")
    monkeypatch.setenv(
        "FAKE_KEY", ""
    )  # what a blank KEY= line inherited from the launcher looks like
    assert providers._env_key("FAKE_KEY") == "abc123"
    assert providers.os.environ["FAKE_KEY"] == "abc123"  # later readers see it too


def test_non_empty_process_value_wins_over_the_file(env_file, monkeypatch) -> None:
    env_file.write_text("FAKE_KEY=from_file\n", encoding="utf-8")
    monkeypatch.setenv("FAKE_KEY", "from_process")
    assert providers._env_key("FAKE_KEY") == "from_process"


def test_missing_everywhere_or_unreadable_file_is_no_key(env_file) -> None:
    assert providers._env_key("FAKE_KEY") == ""  # no file at all
    env_file.write_text("OTHER=1\n", encoding="utf-8")
    assert providers._env_key("FAKE_KEY") == ""


def test_gemini_client_is_pinned_to_v1beta(monkeypatch) -> None:
    import google.genai as genai

    seen: dict = {}

    class Stop(Exception):
        pass

    def fake_client(**kw):
        seen.update(kw)
        raise Stop

    monkeypatch.setattr(genai, "Client", fake_client)
    monkeypatch.setenv("GEMINI_API_KEY", "x")
    client = providers.LLMClient(providers.LLMProvider.GEMINI)
    with pytest.raises(Stop):
        asyncio.run(client._gemini_one("gemini-3-flash-preview", "p", "s", 0.0, 10))
    assert seen["http_options"].api_version == "v1beta"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("GROQ_API_KEY=abcdef\n", "set (6 chars)"),
        ("GROQ_API_KEY=abcdef   # free tier\n", "set (6 chars)"),
        ("GROQ_API_KEY=\n", "empty"),
        ("# GROQ_API_KEY=\n", "commented out (remove the leading #)"),
        ("OTHER=1\n", "missing"),
    ],
)
def test_key_check_classifies_without_printing_the_key(text, expected) -> None:
    out = key_check.file_state(text, "GROQ_API_KEY")
    assert out == expected and "abcdef" not in out


def test_key_check_report_flags_notepad_env_txt(tmp_path) -> None:
    (tmp_path / ".env.txt").write_text("GEMINI_API_KEY=secretvalue\n", encoding="utf-8")
    text = "\n".join(key_check.report(tmp_path))
    assert ".env.txt exists" in text and "NOT FOUND" in text and "secretvalue" not in text
