"""Unit tests for src/brokers/adapters/flattrade/auth.py and src/brokers/flattrade_auth.py.

Two logins: manual (paste the redirect URL) and the TOTP auto login (owner decision
earlier). All HTTP goes through injected fakes; the browser test drives a local copy of
the login form, never auth.flattrade.in.
"""

from __future__ import annotations

import hashlib
import json
import logging
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from src.brokers import flattrade_auth
from src.brokers.adapters.flattrade.auth import FlattradeAuth
from src.brokers.adapters.flattrade.client import (
    FlattradeClient,
    FlattradeError,
    FlattradeSessionExpired,
)

_TOKEN = "SECRET-JKEY-feedface"
_SECRET = "API-SECRET-cafebabe"


@pytest.fixture(autouse=True)
def _isolate_env(monkeypatch: pytest.MonkeyPatch) -> None:
    # The CLI load_dotenv()s into os.environ; setenv first so monkeypatch restores it.
    for k in ("FLATTRADE_API_KEY", "FLATTRADE_USER_ID", "FLATTRADE_ACCESS_TOKEN"):
        monkeypatch.setenv(k, "")
    # Never read this machine's real stored secrets: with them a test could log in for real.
    monkeypatch.setattr(flattrade_auth, "get_machine_secret", lambda name: None, raising=False)
    monkeypatch.setattr(flattrade_auth.keyring, "get_password", lambda s, u: None)


class FakeTransport:
    def __init__(self, response: Any) -> None:
        self.response = response
        self.calls: list[tuple[str, dict[str, Any], dict[str, str]]] = []

    async def __call__(self, url: str, body: dict[str, Any], headers: dict[str, str]) -> Any:
        self.calls.append((url, body, headers))
        if isinstance(self.response, Exception):
            raise self.response
        return self.response


class NoLimit:
    async def acquire(self, category: str = "general", tokens: float = 1.0) -> float:
        return 0.0


def _auth(
    *, api_response: Any = None, exchange_response: Any = None, token: str = ""
) -> tuple[FlattradeAuth, FakeTransport, FakeTransport]:
    api = FakeTransport(api_response)
    exch = FakeTransport(exchange_response)
    client = FlattradeClient(transport=api, limiter=NoLimit(), user_id="FZ00000")
    auth = FlattradeAuth(api_key="APIKEY1", user_id="FZ00000", client=client, transport=exch)
    if token:
        auth.set_access_token(token)
    return auth, api, exch


# ── construction ──────────────────────────────────────────────────────────────


def test_from_env_reads_key_user_and_token(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FLATTRADE_API_KEY", "k1")
    monkeypatch.setenv("FLATTRADE_USER_ID", "FZ11111")
    monkeypatch.setenv("FLATTRADE_ACCESS_TOKEN", _TOKEN)
    auth = FlattradeAuth.from_env()
    assert auth.api_key == "k1"
    assert auth.user_id == "FZ11111"
    assert auth.access_token == _TOKEN
    assert auth.client.has_token


def test_from_env_missing_key_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("FLATTRADE_API_KEY", raising=False)
    monkeypatch.setenv("FLATTRADE_USER_ID", "FZ11111")
    with pytest.raises(KeyError):
        FlattradeAuth.from_env()


def test_repr_hides_token() -> None:
    auth, _, _ = _auth(token=_TOKEN)
    assert _TOKEN not in repr(auth)


# ── login / refresh are manual-assisted ───────────────────────────────────────


async def test_login_raises_with_cli_instruction() -> None:
    auth, api, exch = _auth()
    with pytest.raises(RuntimeError, match=r"python -m src\.brokers\.flattrade_auth"):
        await auth.login()
    assert api.calls == [] and exch.calls == []


async def test_refresh_token_raises_with_cli_instruction() -> None:
    auth, api, exch = _auth(token=_TOKEN)
    with pytest.raises(RuntimeError, match=r"python -m src\.brokers\.flattrade_auth"):
        await auth.refresh_token()
    assert api.calls == [] and exch.calls == []


def test_login_url() -> None:
    auth, _, _ = _auth()
    assert auth.login_url() == "https://auth.flattrade.in/?app_key=APIKEY1"


# ── get_session_status ────────────────────────────────────────────────────────


async def test_session_status_valid_via_user_details() -> None:
    resp = {"stat": "Ok", "actid": "FZ00000", "exarr": ["NSE"], "orarr": ["LMT"]}
    auth, api, _ = _auth(api_response=resp, token=_TOKEN)
    status = await auth.get_session_status()
    assert status.is_valid and status.user_id == "FZ00000"
    url, body, _ = api.calls[0]
    assert url.endswith("/UserDetails")
    assert json.loads(body["jData"])["uid"] == "FZ00000"


async def test_session_status_expired_is_invalid() -> None:
    resp = {"stat": "Not_Ok", "emsg": "Session Expired : Invalid Session Key"}
    auth, _, _ = _auth(api_response=resp, token=_TOKEN)
    status = await auth.get_session_status()
    assert not status.is_valid
    assert "Session Expired" in status.message


async def test_session_status_without_token_is_invalid_and_offline() -> None:
    auth, api, _ = _auth(api_response={"stat": "Ok"})
    status = await auth.get_session_status()
    assert not status.is_valid
    assert api.calls == []


async def test_session_status_other_errors_propagate() -> None:
    auth, _, _ = _auth(api_response={"stat": "Not_Ok", "emsg": "Server Timeout :  "}, token=_TOKEN)
    with pytest.raises(FlattradeError):
        await auth.get_session_status()
    auth2, _, _ = _auth(api_response=OSError("network down"), token=_TOKEN)
    with pytest.raises(OSError):
        await auth2.get_session_status()


# ── request-code exchange ─────────────────────────────────────────────────────


def test_hash_vector() -> None:
    expected = hashlib.sha256(b"APIKEY1" + b"REQCODE9" + _SECRET.encode()).hexdigest()
    assert FlattradeAuth.secret_hash("APIKEY1", "REQCODE9", _SECRET) == expected
    assert len(expected) == 64


@pytest.mark.parametrize("stat_key", ["stat", "status"])
async def test_exchange_success_both_stat_spellings(stat_key: str) -> None:
    resp = {"token": _TOKEN, "client": "FZ00000", stat_key: "Ok", "emsg": ""}
    auth, _, exch = _auth(exchange_response=resp)
    token = await auth.exchange_request_code("REQCODE9", _SECRET)
    assert token == _TOKEN
    assert auth.access_token == _TOKEN and auth.client.has_token
    url, body, _ = exch.calls[0]
    assert url == "https://authapi.flattrade.in/trade/apitoken"
    assert body == {
        "api_key": "APIKEY1",
        "request_code": "REQCODE9",
        "api_secret": hashlib.sha256(f"APIKEY1REQCODE9{_SECRET}".encode()).hexdigest(),
    }
    assert _SECRET not in json.dumps(body)


@pytest.mark.parametrize(
    "resp",
    [
        {"stat": "Not_Ok", "emsg": "Invalid request code"},
        {"status": "Ok", "emsg": ""},  # no token
        {"token": _TOKEN, "stat": "Not_Ok", "emsg": "x"},
        {"token": _TOKEN, "stat": "Ok", "client": "FZ99999"},  # someone else's account
        ["not", "a", "dict"],
    ],
)
async def test_exchange_failure_raises(resp: Any) -> None:
    auth, _, _ = _auth(exchange_response=resp)
    with pytest.raises(FlattradeError) as ei:
        await auth.exchange_request_code("REQCODE9", _SECRET)
    assert _TOKEN not in str(ei.value) and _SECRET not in str(ei.value)
    assert not auth.client.has_token


async def test_exchange_error_shows_reply_fields_without_the_token() -> None:
    resp = {
        "stat": "Not_Ok",
        "message": "Invalid api secret",
        "token": _TOKEN,
        "susertoken": "SESSIONSECRET123",
    }
    auth, _, _ = _auth(exchange_response=resp)
    with pytest.raises(FlattradeError) as ei:
        await auth.exchange_request_code("REQCODE9", _SECRET)
    assert "Invalid api secret" in str(ei.value)
    assert "susertoken" in str(ei.value) and "SESSIONSECRET123" not in str(ei.value)
    assert _TOKEN not in str(ei.value) and _SECRET not in str(ei.value)


async def test_exchange_never_logs_secrets(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    resp = {"token": _TOKEN, "client": "FZ00000", "stat": "Ok"}
    auth, _, _ = _auth(exchange_response=resp)
    await auth.exchange_request_code("REQCODE9", _SECRET)
    for rec in caplog.records:
        text = rec.getMessage() + str(rec.__dict__)
        assert _TOKEN not in text and _SECRET not in text


# ── CLI: pasted code parsing ──────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("pasted", "expected"),
    [
        ("https://127.0.0.1:5000/cb?code=abc123", "abc123"),
        ("https://example.com/redirect?request_code=xyz789&client=FZ00000", "xyz789"),
        ("code=abc123", "abc123"),
        ("request_code=xyz789", "xyz789"),
        ("  plaincode42  ", "plaincode42"),
    ],
)
def test_parse_request_code(pasted: str, expected: str) -> None:
    assert flattrade_auth.parse_request_code(pasted) == expected


@pytest.mark.parametrize("pasted", ["", "   ", "https://example.com/redirect?client=FZ1", "a b"])
def test_parse_request_code_rejects_garbage(pasted: str) -> None:
    with pytest.raises(ValueError):
        flattrade_auth.parse_request_code(pasted)


# ── CLI: manual-assisted login writes the token ───────────────────────────────


def _env_file(tmp_path: Path, extra: str = "") -> Path:
    env = tmp_path / ".env"
    env.write_text(f"FLATTRADE_API_KEY=APIKEY1\nFLATTRADE_USER_ID=FZ00000\n{extra}", "utf-8")
    return env


def _patch_auth_factory(
    monkeypatch: pytest.MonkeyPatch, api_response: Any = None, exchange_response: Any = None
) -> list[FlattradeAuth]:
    built: list[FlattradeAuth] = []

    def factory(api_key: str, user_id: str) -> FlattradeAuth:
        client = FlattradeClient(
            transport=FakeTransport(api_response), limiter=NoLimit(), user_id=user_id
        )
        auth = FlattradeAuth(
            api_key=api_key,
            user_id=user_id,
            client=client,
            transport=FakeTransport(exchange_response),
        )
        built.append(auth)
        return auth

    monkeypatch.setattr(flattrade_auth, "FlattradeAuth", factory)
    return built


def test_run_login_exchanges_pasted_url_and_writes_env(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    env = _env_file(tmp_path)
    _patch_auth_factory(
        monkeypatch, exchange_response={"token": _TOKEN, "client": "FZ00000", "stat": "Ok"}
    )
    monkeypatch.setattr(flattrade_auth, "_get_api_secret", lambda user_id: _SECRET)
    monkeypatch.setattr("builtins.input", lambda prompt="": "https://x.test/cb?code=abc123")

    token = flattrade_auth.run_login(env)

    assert token == _TOKEN
    assert f"FLATTRADE_ACCESS_TOKEN='{_TOKEN}'" in env.read_text("utf-8") or (
        f"FLATTRADE_ACCESS_TOKEN={_TOKEN}" in env.read_text("utf-8")
    )
    out = capsys.readouterr().out
    assert "https://auth.flattrade.in/?app_key=APIKEY1" in out
    assert "5 AM IST" in out
    assert _TOKEN not in out


def test_run_login_without_secret_points_to_setup(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    env = _env_file(tmp_path)
    _patch_auth_factory(monkeypatch)
    monkeypatch.setattr(flattrade_auth, "_get_api_secret", lambda user_id: None)
    with pytest.raises(RuntimeError, match="--setup"):
        flattrade_auth.run_login(env)


# ── auto_refresh without stored login credentials never logs in ───────────────


def test_auto_refresh_returns_valid_token(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    env = _env_file(tmp_path, f"FLATTRADE_ACCESS_TOKEN={_TOKEN}\n")
    built = _patch_auth_factory(monkeypatch, api_response={"stat": "Ok", "actid": "FZ00000"})
    assert flattrade_auth.auto_refresh(env) == _TOKEN
    assert built[0].access_token == _TOKEN


@pytest.mark.parametrize(
    ("env_extra", "force"),
    [
        (f"FLATTRADE_ACCESS_TOKEN={_TOKEN}\n", False),  # expired per UserDetails
        ("", False),  # no token at all
        (f"FLATTRADE_ACCESS_TOKEN={_TOKEN}\n", True),  # forced: still cannot log in
    ],
)
def test_auto_refresh_never_logs_in(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, env_extra: str, force: bool
) -> None:
    env = _env_file(tmp_path, env_extra)
    built = _patch_auth_factory(
        monkeypatch,
        api_response={"stat": "Not_Ok", "emsg": "Session Expired : Invalid Session Key"},
        exchange_response=AssertionError("token exchange must never run"),
    )
    monkeypatch.setattr(
        "builtins.input", lambda prompt="": pytest.fail("auto_refresh must not prompt")
    )
    with pytest.raises(RuntimeError, match=r"run python -m src\.brokers\.flattrade_auth"):
        flattrade_auth.auto_refresh(env, force=force)
    for auth in built:
        assert auth._transport.calls == []  # type: ignore[attr-defined]  # noqa: SLF001


def test_auto_refresh_propagates_non_session_errors(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    env = _env_file(tmp_path, f"FLATTRADE_ACCESS_TOKEN={_TOKEN}\n")
    _patch_auth_factory(monkeypatch, api_response={"stat": "Not_Ok", "emsg": "Server Timeout :  "})
    with pytest.raises(FlattradeError) as ei:
        flattrade_auth.auto_refresh(env)
    assert not isinstance(ei.value, FlattradeSessionExpired)


# ── review fixes: paste cleanup (M1), actid check (M6), typed exchange errors (I2) ─


@pytest.mark.parametrize(
    "pasted",
    [
        '"https://x.test/cb?code=abc123"',
        "'https://x.test/cb?code=abc123'",
        "<https://x.test/cb?code=abc123>",
        "  https://x.test/cb?code=abc123.  ",
        "https://x.test/cb?code=abc123,",
        '"abc123"',
        "<abc123>;",
    ],
)
def test_parse_request_code_strips_wrapping_and_trailing_punctuation(pasted: str) -> None:
    assert flattrade_auth.parse_request_code(pasted) == "abc123"


async def test_session_status_actid_mismatch_is_invalid() -> None:
    auth, _, _ = _auth(api_response={"stat": "Ok", "actid": "FZ99999"}, token=_TOKEN)
    status = await auth.get_session_status()
    assert not status.is_valid
    assert "FZ99999" in status.message and "FZ00000" in status.message


async def test_session_status_actid_case_insensitive_match_is_valid() -> None:
    auth, _, _ = _auth(api_response={"stat": "Ok", "actid": "fz00000"}, token=_TOKEN)
    assert (await auth.get_session_status()).is_valid


class _ExchFakeSession:
    outcome: Any = None

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        pass

    async def __aenter__(self) -> _ExchFakeSession:
        return self

    async def __aexit__(self, *exc: object) -> None:
        return None

    def post(self, url: str, **kwargs: Any) -> Any:
        outcome = _ExchFakeSession.outcome

        class _Ctx:
            async def __aenter__(self) -> Any:
                raise outcome

            async def __aexit__(self, *exc: object) -> None:
                return None

        return _Ctx()


@pytest.mark.parametrize(("exc_name", "ambiguous"), [("timeout", True), ("connect", False)])
async def test_exchange_transport_errors_are_typed(
    monkeypatch: pytest.MonkeyPatch, exc_name: str, ambiguous: bool
) -> None:
    from unittest.mock import MagicMock

    import aiohttp
    from src.brokers.adapters.flattrade.client import FlattradeTransportError

    key = MagicMock()
    key.ssl = None
    _ExchFakeSession.outcome = (
        TimeoutError()
        if exc_name == "timeout"
        else aiohttp.ClientConnectorError(key, OSError(11001, "getaddrinfo failed"))
    )
    monkeypatch.setattr(aiohttp, "ClientSession", _ExchFakeSession)
    auth = FlattradeAuth(api_key="APIKEY1", user_id="FZ00000")  # default transports
    with pytest.raises(FlattradeTransportError) as ei:
        await auth.exchange_request_code("REQCODE9", _SECRET)
    assert ei.value.ambiguous is ambiguous
    assert _SECRET not in str(ei.value) and "REQCODE9" not in str(ei.value)


# ── TOTP auto login ───────────────────────────────────────────────────────────

_PASSWORD = "PASSWORD-0ddba11"
_TOTP = "JBSWY3DPEHPK3PXP"
_IST = ZoneInfo("Asia/Kolkata")
_TUESDAY_0700 = datetime(2026, 10, 13, 7, 0, tzinfo=_IST)
_EXPIRED_REPLY = {"stat": "Not_Ok", "emsg": "Session Expired : Invalid Session Key"}


def _store(monkeypatch: pytest.MonkeyPatch, **secrets: str) -> None:
    monkeypatch.setattr(flattrade_auth, "get_machine_secret", secrets.get)


def _auto_setup(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    *,
    fail: str = "",
    now: datetime = _TUESDAY_0700,
) -> tuple[Path, list[str]]:
    """An expired token, stored credentials and a fake browser. `fail` is "" (works),
    "before_submit" (page never loaded) or "after_submit" (login refused)."""
    env = _env_file(tmp_path, f"FLATTRADE_ACCESS_TOKEN={_TOKEN}-OLD\n")
    _patch_auth_factory(
        monkeypatch,
        api_response=_EXPIRED_REPLY,
        exchange_response={"token": _TOKEN, "client": "FZ00000", "stat": "Ok"},
    )
    _store(
        monkeypatch,
        FLATTRADE_PASSWORD=_PASSWORD,
        FLATTRADE_TOTP_SECRET=_TOTP,
        FLATTRADE_API_SECRET=_SECRET,
    )
    monkeypatch.setattr(flattrade_auth, "_now", lambda: now)
    logins: list[str] = []

    async def fake_login(
        login_url: str, user_id: str, password: str, totp_secret: str, on_submit: Any
    ) -> str:
        logins.append(login_url)
        if fail == "before_submit":
            raise TimeoutError("page did not load")
        on_submit()
        if fail == "after_submit":
            # Playwright call logs can echo typed values.
            raise TimeoutError(f'fill("{password}") waiting for redirect')
        if fail == "refused":
            raise FlattradeError("Flattrade says: Invalid credentials, please try again")
        return "CODE1"

    monkeypatch.setattr(flattrade_auth, "_playwright_login", fake_login)
    return env, logins


def test_auto_refresh_logs_in_and_saves_the_token(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    env, logins = _auto_setup(monkeypatch, tmp_path)
    assert flattrade_auth.auto_refresh(env) == _TOKEN
    assert logins == ["https://auth.flattrade.in/?app_key=APIKEY1"]
    assert _TOKEN in env.read_text("utf-8")


def test_a_valid_token_never_opens_the_login_page(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    env, logins = _auto_setup(monkeypatch, tmp_path)
    _patch_auth_factory(monkeypatch, api_response={"stat": "Ok", "actid": "FZ00000"})
    assert flattrade_auth.auto_refresh(env) == f"{_TOKEN}-OLD"
    assert logins == []


def _at(monkeypatch: pytest.MonkeyPatch, minutes: int) -> None:
    monkeypatch.setattr(flattrade_auth, "_now", lambda: _TUESDAY_0700 + timedelta(minutes=minutes))


def test_refusals_retry_every_half_hour_then_stop_at_three(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    env, logins = _auto_setup(monkeypatch, tmp_path, fail="refused")
    for minute in (0, 10, 29, 30, 45, 60, 90, 300):
        _at(monkeypatch, minute)
        with pytest.raises(RuntimeError, match=r"python -m src\.brokers\.flattrade_auth") as ei:
            flattrade_auth.auto_refresh(env)
        assert not isinstance(ei.value, FlattradeError)  # the token loop alerts on this
    assert len(logins) == 3  # at 0, 30 and 60 min; then the day is over
    assert "refused the auto login 3 times" in str(ei.value)


def test_an_unanswered_login_retries_at_every_check(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # Found live earlier Flattrade's site was down, the 06:30 login timed out with no
    # answer, and the old once-a-day rule kept Flattrade dead all session.
    env, logins = _auto_setup(monkeypatch, tmp_path, fail="after_submit")
    for minute in range(0, 50, 5):
        _at(monkeypatch, minute)
        with pytest.raises(RuntimeError) as ei:
            flattrade_auth.auto_refresh(env)
        assert _PASSWORD not in str(ei.value) and _TOTP not in str(ei.value)
    assert len(logins) == 10  # never counted as a refusal: no lockout risk


def test_an_unreadable_marker_of_today_fails_closed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    env, logins = _auto_setup(monkeypatch, tmp_path)
    marker = tmp_path / "logs" / "flattrade_login_attempt.txt"
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text("2026-10-13 garbage", encoding="utf-8")  # unreadable today = fail closed
    with pytest.raises(RuntimeError):
        flattrade_auth.auto_refresh(env)
    assert logins == []


def test_a_page_that_never_loaded_does_not_use_up_the_attempt(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    env, logins = _auto_setup(monkeypatch, tmp_path, fail="before_submit")
    for _ in range(2):
        with pytest.raises(RuntimeError):
            flattrade_auth.auto_refresh(env)
    assert len(logins) == 2


def test_no_auto_login_before_the_broker_has_cleared_tokens(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    now = datetime(2026, 10, 13, 5, 59, tzinfo=_IST)  # tokens are cleared 5-6 AM
    env, logins = _auto_setup(monkeypatch, tmp_path, now=now)
    with pytest.raises(RuntimeError):
        flattrade_auth.auto_refresh(env)
    assert logins == []


def test_auto_login_runs_on_a_weekend_like_kite(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    saturday = datetime(2026, 10, 17, 7, 0, tzinfo=_IST)
    env, logins = _auto_setup(monkeypatch, tmp_path, now=saturday)
    assert flattrade_auth.auto_refresh(env) == _TOKEN
    assert len(logins) == 1


def test_a_successful_login_does_not_use_up_the_day(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    env, logins = _auto_setup(monkeypatch, tmp_path)  # the broker keeps calling it expired
    assert flattrade_auth.auto_refresh(env) == _TOKEN
    assert flattrade_auth.auto_refresh(env) == _TOKEN
    assert len(logins) == 2


def test_force_logs_in_despite_a_valid_token_and_the_daily_limit(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    saturday = datetime(2026, 10, 17, 3, 0, tzinfo=_IST)
    env, logins = _auto_setup(monkeypatch, tmp_path, now=saturday)
    assert flattrade_auth.auto_refresh(env, force=True) == _TOKEN
    assert flattrade_auth.auto_refresh(env, force=True) == _TOKEN
    assert len(logins) == 2


def test_api_secret_prefers_machine_store_then_keyring(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(flattrade_auth.keyring, "get_password", lambda s, u: "from-keyring")
    assert flattrade_auth._get_api_secret("FZ00000") == "from-keyring"
    _store(monkeypatch, FLATTRADE_API_SECRET="from-machine")
    assert flattrade_auth._get_api_secret("FZ00000") == "from-machine"


@pytest.mark.parametrize(("typed", "stored_secret"), [(_SECRET, _SECRET), ("", "from-keyring")])
def test_run_setup_stores_everything_machine_wide(
    monkeypatch: pytest.MonkeyPatch, typed: str, stored_secret: str
) -> None:
    """A blank API secret keeps the one an earlier setup put in the keyring."""
    stored: dict[str, str] = {}
    monkeypatch.setattr(flattrade_auth, "set_machine_secret", stored.__setitem__)
    monkeypatch.setattr(flattrade_auth.keyring, "get_password", lambda s, u: "from-keyring")
    answers = iter(["FZ00000", "y"])
    monkeypatch.setattr("builtins.input", lambda prompt="": next(answers))
    hidden = iter([typed, _PASSWORD, "jbsw y3dp ehpk 3pxp"])
    monkeypatch.setattr(flattrade_auth.getpass, "getpass", lambda prompt="": next(hidden))
    flattrade_auth.run_setup()
    assert stored == {
        "FLATTRADE_API_SECRET": stored_secret,
        "FLATTRADE_PASSWORD": _PASSWORD,
        "FLATTRADE_TOTP_SECRET": _TOTP,
    }


@pytest.mark.parametrize(
    ("env_text", "typed", "used"),
    [
        ("FLATTRADE_USER_ID=FZ11111\n", "", "FZ11111"),
        ("FLATTRADE_USER_ID=FZ11111\n", "FZ00000", "FZ00000"),
        ("#FLATTRADE_USER_ID=FZ11111\n", "FZ00000", "FZ00000"),
    ],
)
def test_run_setup_offers_the_client_id_from_env(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, env_text: str, typed: str, used: str
) -> None:
    """Enter keeps the .env client id; a commented-out line is not offered."""
    env = tmp_path / ".env"
    env.write_text(env_text, encoding="utf-8")
    keyring_users: list[str] = []
    monkeypatch.setattr(flattrade_auth, "set_machine_secret", lambda name, value: None)
    monkeypatch.setattr(
        flattrade_auth.keyring, "get_password", lambda s, u: keyring_users.append(u) or _SECRET
    )
    prompts: list[str] = []
    answers = iter([typed, "y"])
    monkeypatch.setattr("builtins.input", lambda p="": (prompts.append(p), next(answers))[1])
    hidden = iter(["", _PASSWORD, _TOTP])
    monkeypatch.setattr(flattrade_auth.getpass, "getpass", lambda prompt="": next(hidden))
    flattrade_auth.run_setup(env)
    assert keyring_users == [used]
    assert ("FZ11111" in prompts[0]) is not env_text.startswith("#")


_FAKE_FORM = """<!doctype html><html><body>
<input placeholder="User ID"><input type="password" placeholder="Password">
<input type="password" placeholder="OTP / TOTP">
<button onclick="go()">Log In</button>
<script>
function go() {
  const v = [...document.querySelectorAll("input")].map(i => i.value);
  if (v[0] === "FZ00000" && v[1] === "@PASSWORD@" && /^[0-9]{6}$/.test(v[2])) {
    window.location = "http://127.0.0.1:9/cb?code=abc123&client=FZ00000";
  }
}
</script></body></html>""".replace("@PASSWORD@", _PASSWORD)


async def test_playwright_login_fills_the_form_and_captures_the_code(tmp_path: Path) -> None:
    page = tmp_path / "login.html"
    page.write_text(_FAKE_FORM, encoding="utf-8")
    submitted: list[int] = []
    code = await flattrade_auth._playwright_login(
        page.as_uri(), "FZ00000", _PASSWORD, _TOTP, lambda: submitted.append(1)
    )
    assert code == "abc123"
    assert submitted == [1]


def test_no_login_attempt_without_a_user_id_in_env(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    env, logins = _auto_setup(monkeypatch, tmp_path)
    env.write_text("FLATTRADE_API_KEY=APIKEY1\n", encoding="utf-8")
    monkeypatch.setenv("FLATTRADE_USER_ID", "")
    with pytest.raises(RuntimeError, match="FLATTRADE_USER_ID"):
        flattrade_auth.auto_refresh(env, force=True)
    assert logins == []


async def test_playwright_login_waits_for_the_page_to_finish_redrawing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The live page rewrites its URL and redraws the form shortly after first showing it."""
    monkeypatch.setattr(flattrade_auth, "_BROWSER_TIMEOUT_MS", 5000)
    redraw = "<script>setTimeout(() => document.querySelectorAll('input')"
    redraw += ".forEach(i => { i.value = '' }), 300)</script></body>"
    page = tmp_path / "login.html"
    page.write_text(_FAKE_FORM.replace("</body>", redraw), encoding="utf-8")
    code = await flattrade_auth._playwright_login(
        page.as_uri(), "FZ00000", _PASSWORD, _TOTP, lambda: None
    )
    assert code == "abc123"


async def test_a_rejected_login_reports_only_what_flattrade_said(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(flattrade_auth, "_BROWSER_TIMEOUT_MS", 3000)
    reject = "<div>Footer that was always on the page</div><script>function go() {"
    reject += " const v = document.querySelectorAll('input');"
    reject += " const d = document.createElement('div');"
    reject += " d.textContent = 'Invalid Password ' + v[1].value + ' ' + v[2].value"
    reject += " + ' code=zzz999'; document.body.append(d) }</script></body>"
    page = tmp_path / "login.html"
    page.write_text(_FAKE_FORM.replace("</body>", reject), encoding="utf-8")
    with pytest.raises(flattrade_auth.FlattradeError) as err:
        await flattrade_auth._playwright_login(
            page.as_uri(), "FZ00000", _PASSWORD, _TOTP, lambda: None
        )
    assert str(err.value) == "Flattrade says: Invalid Password *** *** code=***"


def test_the_command_line_shows_only_the_issue(monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(**kwargs: Any) -> str:
        raise RuntimeError("the issue")

    monkeypatch.setattr(flattrade_auth, "auto_refresh", fail)
    monkeypatch.setattr(flattrade_auth.logger.logger, "disabled", False)
    monkeypatch.setattr("sys.argv", ["flattrade_auth", "--auto"])
    with pytest.raises(SystemExit) as err:
        flattrade_auth._main()
    assert err.value.code == "the issue"


@pytest.mark.parametrize("delay_ms", [0, 700])
async def test_a_form_wiped_once_by_a_late_redraw_is_filled_again(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, delay_ms: int
) -> None:
    """The live page reloads about a second after opening, sometimes after the typing.
    A click before that reload is lost, so this page only answers a click made after it."""
    monkeypatch.setattr(flattrade_auth, "_BROWSER_TIMEOUT_MS", 8000)
    redraw = "<script>const f = document.querySelectorAll('input'); let armed = true;"
    redraw += "const wipe = () => { f.forEach(i => { i.value = '' }); window.redrawn = true };"
    redraw += "f[2].oninput = () => { if (armed) { armed = false;"
    redraw += f" {delay_ms} ? setTimeout(wipe, {delay_ms}) : wipe() }} }};"
    redraw += "const login = go; go = () => { if (window.redrawn) login() }</script></body>"
    page = tmp_path / "login.html"
    page.write_text(_FAKE_FORM.replace("</body>", redraw), encoding="utf-8")
    submitted: list[int] = []
    code = await flattrade_auth._playwright_login(
        page.as_uri(), "FZ00000", _PASSWORD, _TOTP, lambda: submitted.append(1)
    )
    assert code == "abc123"
    assert submitted == [1]


async def test_a_form_that_lost_its_values_is_never_submitted(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(flattrade_auth, "_BROWSER_TIMEOUT_MS", 5000)
    wipe = "<script>document.querySelectorAll('input')[2].oninput = () => "
    wipe += "{ document.querySelectorAll('input')[0].value = '' }</script></body>"
    page = tmp_path / "login.html"
    page.write_text(_FAKE_FORM.replace("</body>", wipe), encoding="utf-8")
    submitted: list[int] = []
    with pytest.raises(RuntimeError, match="did not keep"):
        await flattrade_auth._playwright_login(
            page.as_uri(), "FZ00000", _PASSWORD, _TOTP, lambda: submitted.append(1)
        )
    assert submitted == []
