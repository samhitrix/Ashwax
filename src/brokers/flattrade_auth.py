"""
Flattrade Pi API session helper — standalone CLI and TOTP auto login.

Auto login (owner decision, mirrors kite_auth): headless Chromium fills
auth.flattrade.in with the stored password and a TOTP code, then the redirect code is
exchanged for the day's token. Flattrade's terms 2(a)/2(e)/2(f) discourage scripted
login; the owner accepted that risk. Like kite_auth it logs in whenever the token is
dead, every day, from 06:00 IST (Flattrade clears tokens 5-6 AM). The one difference:
credentials that were submitted and did NOT produce a token are not sent again that day,
so a wrong password cannot be retried into an account lock.

Manual login still works: it prints the login URL, takes the redirect URL/code the user
pastes and saves FLATTRADE_ACCESS_TOKEN to .env. Either way the token exchange only
succeeds from the API key's registered static IP.

The API secret, password and TOTP secret live in machine-wide DPAPI storage (the
Windows service account must be able to read them); only the token is written to .env.

One-time credential setup (run once per machine):
    python -m src.brokers.flattrade_auth --setup

Log in now (headless / by hand):
    python -m src.brokers.flattrade_auth --auto
    python -m src.brokers.flattrade_auth
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import getpass
import os
import re
import time
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit
from zoneinfo import ZoneInfo

import keyring
import pyotp
from dotenv import dotenv_values, load_dotenv, set_key

from src.brokers.adapters.flattrade.auth import MANUAL_LOGIN_HINT, FlattradeAuth
from src.brokers.adapters.flattrade.client import FlattradeError
from src.brokers.machine_secrets import get_machine_secret, set_machine_secret
from src.infrastructure.logger import get_logger

logger = get_logger(__name__)

_ENV_PATH = Path(__file__).parent.parent.parent / ".env"
_KEYRING_SERVICE = "flattrade_api_secret"
_EXPIRED_MSG = f"Flattrade token expired; {MANUAL_LOGIN_HINT}"
_PASTE_JUNK = "\"'<>.,;:)( \t"
_API_SECRET_NAME = "FLATTRADE_API_SECRET"  # noqa: S105 — a name
_PASSWORD_NAME = "FLATTRADE_PASSWORD"  # noqa: S105 — a name
_TOTP_NAME = "FLATTRADE_TOTP_SECRET"
# Tokens are cleared between 5 and 6 AM IST; a login before then would be wiped.
_TOKENS_CLEARED_BY_HOUR = 6
# Each wait's ceiling; a normal login takes seconds. launcher.BOOT_LOGIN_TIMEOUT_SECONDS
# caps the whole login at boot.
_BROWSER_TIMEOUT_MS = 30_000
# Typed values must survive this long. The live page's reload wiped them under 1s after typing.
_FORM_QUIET_MS = 3_000
# A login Flattrade refused is retried after this long, at most this many refusals a day: a
# refused TOTP can be clock timing, but a wrong stored password must stay well under the
# broker's lockout count. A login Flattrade never answered is not counted (no lockout risk)
# and is retried at the token loop's next check.
_REFUSED_RETRY_S = 1800.0
_MAX_REFUSALS_PER_DAY = 3
# How _playwright_login starts its message when the page answered the click (a refusal).
_REFUSED_PREFIX = "Flattrade says:"


def _now() -> datetime:
    return datetime.now(ZoneInfo("Asia/Kolkata"))


def _get_api_secret(user_id: str) -> str | None:
    """Machine-wide storage first; the per-user keyring covers setups made before it."""
    secret = get_machine_secret(_API_SECRET_NAME) or keyring.get_password(_KEYRING_SERVICE, user_id)
    return str(secret) if secret else None


def _save_token(env_path: Path, token: str) -> None:
    set_key(str(env_path), "FLATTRADE_ACCESS_TOKEN", token)
    os.environ["FLATTRADE_ACCESS_TOKEN"] = token
    logger.info("flattrade_auth: token saved to .env")


def parse_request_code(pasted: str) -> str:
    """Extract the one-time code from a pasted redirect URL, a `code=`/`request_code=`
    fragment, or a bare code. The docs say `request_code`, the official sample reads
    `code` (findings A2), so both are accepted.

    Raises:
        ValueError: nothing usable was pasted.
    """
    # Terminals and chat apps wrap pasted links in quotes/<...> and drag in a trailing
    # sentence mark; none of those characters can be part of the code itself.
    text = pasted.strip().strip(_PASTE_JUNK).strip()
    if not text:
        raise ValueError("nothing pasted")
    if "=" in text:
        query = urlsplit(text).query if "?" in text else text
        params = parse_qs(query)
        for key in ("request_code", "code"):
            values = params.get(key)
            if values and values[0].strip():
                return values[0].strip()
        raise ValueError("pasted text has no code= or request_code= parameter")
    if any(c.isspace() for c in text) or "/" in text:
        raise ValueError("pasted text is neither a redirect URL nor a code")
    return text


def run_login(env_path: Path = _ENV_PATH) -> str:
    """Interactive manual-assisted login; writes FLATTRADE_ACCESS_TOKEN to env_path."""
    load_dotenv(env_path, override=True)
    api_key = os.environ.get("FLATTRADE_API_KEY", "").strip()
    user_id = os.environ.get("FLATTRADE_USER_ID", "").strip()
    if not api_key or not user_id:
        raise RuntimeError(f"Set FLATTRADE_API_KEY and FLATTRADE_USER_ID in {env_path} first")
    api_secret = _get_api_secret(user_id)
    if not api_secret:
        raise RuntimeError(
            f"No Flattrade API secret in keyring for {user_id!r}; "
            "run python -m src.brokers.flattrade_auth --setup"
        )

    auth = FlattradeAuth(api_key=api_key, user_id=user_id)
    print("\n1. Open this URL in your browser and log in:")
    print(f"   {auth.login_url()}")
    print("2. After the redirect, copy the full address-bar URL (or just the code).")
    print("   The code is valid for a few minutes only; this must run from the registered IP.")
    code = parse_request_code(input("\nPaste redirect URL or code: "))

    token = asyncio.run(auth.exchange_request_code(code, api_secret))
    _save_token(env_path, token)
    print(
        f"\nToken saved to {env_path} (length={len(token)}). "
        "It expires ~5 AM IST (cleared 5-6 AM); log in again after 6 AM."
    )
    return token


def _carries_code(request: Any) -> bool:
    params = parse_qs(urlsplit(request.url).query)
    return bool(("code" in params or "request_code" in params) and request.is_navigation_request())


async def _drop_redirect(route: Any) -> None:
    """The code is all that is needed: never deliver it to the redirect URL's server."""
    if _carries_code(route.request):
        await route.abort()
    else:
        await route.continue_()


async def _playwright_login(
    login_url: str,
    user_id: str,
    password: str,
    totp_secret: str,
    on_submit: Callable[[], None],
) -> str:
    """Headless login on Flattrade's page -> one-time code. `on_submit` runs just before
    the credentials are sent."""
    from playwright.async_api import async_playwright

    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        step, otp, page, before = "opening the login page", "", None, None
        try:
            page = await browser.new_page()
            page.set_default_timeout(_BROWSER_TIMEOUT_MS)
            await page.route("**/*", _drop_redirect)
            await page.goto(login_url, wait_until="networkidle")
            step = "filling the form"
            deadline = time.monotonic() + _BROWSER_TIMEOUT_MS / 1000
            while True:
                otp = pyotp.TOTP(totp_secret).now()
                fields = {
                    'input[placeholder="User ID"]': user_id,
                    'input[placeholder="Password"]': password,
                    'input[placeholder="OTP / TOTP"]': otp,
                }
                for selector, value in fields.items():
                    await page.fill(selector, value)
                # The page reloads itself about a second after opening and can wipe what
                # was typed. Nothing is sent yet, so retyping is free; clicking early is not.
                await page.wait_for_timeout(_FORM_QUIET_MS)
                # The page upper-cases the user id.
                kept = [
                    (await page.input_value(selector)).upper() == value.upper()
                    for selector, value in fields.items()
                ]
                if all(kept):
                    break
                # A blank or half-filled form must not cost the day's one attempt.
                if time.monotonic() >= deadline:
                    raise RuntimeError("Flattrade login form did not keep the typed values")
            before = set((await page.inner_text("body")).splitlines())
            on_submit()
            step = "after pressing Log In"
            async with page.expect_request(_carries_code) as redirect:
                await page.click('button:has-text("Log In")')
            return parse_request_code((await redirect.value).url)
        except Exception as exc:
            notice = ""
            if page is not None and before is not None:
                with contextlib.suppress(Exception):
                    after = (await page.inner_text("body", timeout=2000)).splitlines()
                    # The sentences that appeared since the click are Flattrade's answer.
                    notice = " ".join(
                        line.strip()
                        for line in after
                        if line not in before and len(line.split()) >= 4
                    )
            reason = (str(exc).splitlines() or [""])[0]
            message = f"{step}: {type(exc).__name__}: {reason}"
            if notice:
                message = f"{_REFUSED_PREFIX} {notice[:300]}"
            # This goes to the terminal and the logs: no typed secret may survive in it.
            for secret in (password, totp_secret, otp):
                if secret:
                    message = message.replace(secret, "***")
            raise FlattradeError(re.sub(r"(code=)[^&\s]+", r"\g<1>***", message)) from None
        finally:
            await browser.close()


def _read_refusals(marker: Path, today: str) -> tuple[int, datetime | None]:
    """(refusals today, time of the last one) from the attempt marker; (0, None) for another day.
    An unreadable marker of today counts as the daily limit (fail closed: never risk a lockout)."""
    if not marker.exists():
        return 0, None
    parts = marker.read_text(encoding="utf-8").split()
    if not parts or parts[0] != today:
        return 0, None
    try:
        fields = dict(part.split("=", 1) for part in parts[1:])
        last = fields.get("last", "-")
        return int(fields["refused"]), None if last == "-" else datetime.fromisoformat(last)
    except (KeyError, ValueError):
        return _MAX_REFUSALS_PER_DAY, None


def _auto_login(auth: FlattradeAuth, env_path: Path, *, force: bool) -> str:
    password = get_machine_secret(_PASSWORD_NAME)
    totp_secret = get_machine_secret(_TOTP_NAME)
    api_secret = _get_api_secret(auth.user_id)
    if not (auth.api_key and auth.user_id and password and totp_secret and api_secret):
        raise RuntimeError(
            f"{_EXPIRED_MSG} (auto login needs FLATTRADE_API_KEY and FLATTRADE_USER_ID "
            "in .env, and a one-time --setup)"
        )

    now = _now()
    today = now.date().isoformat()
    # On disk, shared by the launcher, the orchestrator and any restart:
    # "<date> refused=<n> last=<iso time>" = Flattrade answered and refused n logins today.
    # A login Flattrade never answered (site down) is not counted and is retried at the next
    # check (~5 min); a refusal waits _REFUSED_RETRY_S, and after _MAX_REFUSALS_PER_DAY the day
    # is over -- a wrong stored password must not lock the account.
    marker = env_path.parent / "logs" / "flattrade_login_attempt.txt"
    refused, last = _read_refusals(marker, today)
    if not force:
        if now.hour < _TOKENS_CLEARED_BY_HOUR:
            raise RuntimeError(_EXPIRED_MSG)
        if refused >= _MAX_REFUSALS_PER_DAY:
            raise RuntimeError(
                f"Flattrade refused the auto login {refused} times today -- no more tries until "
                f"tomorrow; log in by hand: {MANUAL_LOGIN_HINT}"
            )
        if refused and last is not None and (now - last).total_seconds() < _REFUSED_RETRY_S:
            raise RuntimeError(_EXPIRED_MSG)

    def _write(count: int, at: datetime | None) -> None:
        marker.parent.mkdir(parents=True, exist_ok=True)
        stamp = at.isoformat() if at is not None else "-"
        marker.write_text(f"{today} refused={count} last={stamp}", encoding="utf-8")

    def on_submit() -> None:
        # Counted as refused before the click, so a crash mid-login can never lead to
        # unlimited tries; undone below when Flattrade simply did not answer.
        _write(refused + 1, now)

    step = "browser login"
    try:
        code = asyncio.run(
            _playwright_login(auth.login_url(), auth.user_id, password, totp_secret, on_submit)
        )
        step = "token exchange"
        token = asyncio.run(auth.exchange_request_code(code, api_secret))
    except Exception as exc:  # noqa: BLE001 -- every failure ends in the same manual step
        # Other errors can echo typed values, so only their type is reported.
        detail = str(exc) if isinstance(exc, FlattradeError) else f"{step}: {type(exc).__name__}"
        logger.error("flattrade_auth: auto login failed: %s", detail)
        # Only a page that answered ("Flattrade says: ...") counts as a refusal. Found live
        # earlier: Flattrade's servers were down 05:05-06:30, the one 06:30 login timed out
        # with no answer, and the old once-a-day rule left Flattrade dead the whole session.
        if not detail.startswith(_REFUSED_PREFIX) and _read_refusals(marker, today)[0] > refused:
            _write(refused, last)
        raise RuntimeError(f"Flattrade auto login failed ({detail}); {MANUAL_LOGIN_HINT}") from None
    _save_token(env_path, token)
    marker.unlink(missing_ok=True)  # only a refused login uses up the day
    return token


def auto_refresh(env_path: Path = _ENV_PATH, *, force: bool = False) -> str:
    """Return a token UserDetails accepts, logging in headlessly if one is needed.

    Without stored login credentials (see --setup) it only validates. `force` logs in
    even over a valid token and skips the daily refusal limit and the before-6 AM wait.

    Raises:
        RuntimeError: no valid token and no auto login now -- run the manual login.
        FlattradeError: the token check itself failed (API/network trouble).
    """
    load_dotenv(env_path, override=True)
    token = os.environ.get("FLATTRADE_ACCESS_TOKEN", "").strip()
    auth = FlattradeAuth(
        api_key=os.environ.get("FLATTRADE_API_KEY", ""),
        user_id=os.environ.get("FLATTRADE_USER_ID", ""),
    )
    if token and not force:
        auth.set_access_token(token)
        if asyncio.run(auth.get_session_status()).is_valid:
            logger.info("flattrade_auth: token valid")
            return token
    return _auto_login(auth, env_path, force=force)


def run_setup(env_path: Path = _ENV_PATH) -> None:
    """Interactive one-time setup: stores the login credentials machine-wide."""
    known_id = (dotenv_values(env_path).get("FLATTRADE_USER_ID") or "").strip()
    hint = f" [Enter for {known_id}]" if known_id else ""
    user_id = input(f"Flattrade client id (UCC){hint}: ").strip() or known_id
    api_secret = getpass.getpass(
        "Flattrade API secret (wall.flattrade.in -> Pi; Enter keeps the stored one): "
    ).strip() or (_get_api_secret(user_id) or "")
    password = getpass.getpass("Flattrade login password: ")
    raw = getpass.getpass("TOTP secret key (the setup key, NOT a 6-digit code): ")
    totp_secret = raw.replace(" ", "").replace("-", "").upper()
    if not (user_id and api_secret and password and totp_secret):
        raise RuntimeError("client id, API secret, password and TOTP secret are all required")
    code = pyotp.TOTP(totp_secret).now()
    if input(f"Does your authenticator app show {code} now? [y/N]: ").strip().lower() != "y":
        raise RuntimeError("TOTP not confirmed; nothing was stored")
    set_machine_secret(_API_SECRET_NAME, api_secret)
    set_machine_secret(_PASSWORD_NAME, password)
    set_machine_secret(_TOTP_NAME, totp_secret)
    logger.info("flattrade_setup: login credentials stored (machine-wide DPAPI)")
    print(
        f"\nStored. Keep FLATTRADE_USER_ID={user_id} and FLATTRADE_API_KEY in .env, "
        "then test with:  python -m src.brokers.flattrade_auth --auto"
    )


def _main() -> None:
    import logging as _logging

    _logging.basicConfig(level=_logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    parser = argparse.ArgumentParser(description="Flattrade session helper")
    parser.add_argument("--setup", action="store_true", help="Store the login credentials")
    parser.add_argument("--auto", action="store_true", help="Log in headlessly now")
    args = parser.parse_args()
    try:
        if args.setup:
            run_setup()
        elif args.auto:
            logger.logger.disabled = True  # the single line below already says why
            token = auto_refresh(force=True)
            print(f"Token saved to {_ENV_PATH} (length={len(token)})")
        else:
            run_login()
    except (RuntimeError, ValueError) as exc:
        # An expected failure is one line for the operator, not a traceback.
        raise SystemExit(str(exc)) from None


if __name__ == "__main__":
    _main()
