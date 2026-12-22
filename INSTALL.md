# Installation guide

This guide takes you from a fresh machine to a running **paper-trading** AshwaX with the
dashboard open. Plan on 20–30 minutes; the first market-data backfill runs in the background
after that.

- [1. Prerequisites](#1-prerequisites)
- [2. Get the code](#2-get-the-code)
- [3. Python environment](#3-python-environment)
- [4. PostgreSQL](#4-postgresql)
- [5. Environment file (.env)](#5-environment-file-env)
- [6. Broker connection (Kite Connect, static IP)](#6-broker-connection-kite-connect-angel-one-flattrade)
- [7. LLM providers](#7-llm-providers)
- [8. Telegram alerts (optional)](#8-telegram-alerts-optional)
- [9. Dashboard](#9-dashboard)
- [10. First run](#10-first-run)
- [11. Run as a Windows service (optional)](#11-run-as-a-windows-service-optional)
- [12. Verify the install](#12-verify-the-install)
- [13. Troubleshooting](#13-troubleshooting)
- [14. Before you ever go live](#14-before-you-ever-go-live)
- [Docker](#docker)

---

## 1. Prerequisites

| Tool | Version | Needed for |
|---|---|---|
| Python | **3.13+** | everything |
| PostgreSQL | 14+ | **required** — all state lives here |
| Node.js | 20.19+ or 22+ | dashboard only (Vite) |
| Git | any | cloning |
| Redis | 5+ | *optional* — news dedup and chain cache fall back to in-memory |
| An account with **at least one supported broker**: Zerodha **Kite Connect app (paid market-data plan)**, Angel One or Flattrade | — | **required, even for paper trading** — live prices and history come from a broker. **Kite itself is optional**, but options paper trading and the breadth/sector panels still need it. See [section 6](#6-broker-connection-kite-connect-angel-one-flattrade) |
| **Registered static public IP address** | IPv4 | **required for LIVE trading only** — Zerodha rejects API orders from any other address. Not needed for paper trading |
| At least one LLM API key | — | required for the AI second opinion and news tagging; free tiers work (Gemini, Groq, Cloudflare) |
| Telegram bot | — | *optional* — mobile alerts |
| Docker with Compose v2 | — | *optional* — replaces the Python, PostgreSQL, Redis and Node installs |

AshwaX is developed and run on **Windows 11** (PowerShell). Linux and macOS work for paper
trading; the Windows-service step in §11 is Windows-only.

## 2. Get the code

```bash
git clone https://github.com/samhitrix/Ashwax.git AshwaX
cd AshwaX
```

## 3. Python environment

```bash
python -m venv .venv
# Windows (PowerShell):  .venv\Scripts\Activate.ps1
# Linux / macOS:         source .venv/bin/activate

pip install -e ".[dev]"            # core + test/lint tools
# or, without the editable install:  pip install -r requirements.txt
```

Optional extras (each feature switches itself off cleanly when its extra is missing):

```bash
pip install -e ".[redis]"          # Redis-backed news dedup / chain cache
pip install -e ".[anthropic]"      # Claude as an LLM provider
pip install -e ".[fundamentals]"   # yfinance fundamentals snapshot
pip install -e ".[autologin]"      # Playwright for automated Kite login
python -m playwright install chromium   # only if you installed [autologin]; downloads the browser
```

## 4. PostgreSQL

Create one empty database. AshwaX creates every table itself.

```bash
createdb ashwax
# or in psql:  CREATE DATABASE ashwax;
```

The schema lives in `migrations/*.sql` and is applied **automatically at startup**. You can
also apply it by hand:

```bash
python -m src.db.migrate
```

## 5. Environment file (.env)

```bash
cp .env.example .env
```

At minimum, set the database URL:

```ini
DB_URL=postgresql://postgres:<your-password>@localhost:5432/ashwax
```

Every other key in `.env.example` is optional and documented inline. `.env` is git-ignored;
**never commit it.**

## 6. Broker connection (Kite Connect, Angel One, Flattrade)

Paper mode simulates every order locally, so no order ever reaches a broker, but it still takes
live prices and history from a broker. **You need credentials for at least one of Kite Connect,
Angel One or Flattrade**; the system refuses to start only when no data provider is usable.
**Kite is optional**, but it is the only broker run end to end and the only one that supplies
option chains and previous-close data, so options paper trading and the market-breadth and
sector panels need it. Flattrade has passed a live equity order test (options, GTT-style
backups and partial fills are not yet verified live; log in with `python -m src.brokers.flattrade_auth --setup`
once, then `--auto`) and Angel One is unit-tested only, so treat both as experimental. Which broker serves data is set in
`config/global.json` under `market_data.providers`; a broker with no credentials in `.env` is
skipped at startup. The rest of this section covers Kite Connect, the reference broker.

### 6.1 What you need from Zerodha

| Goal | Plan you need | Static IP |
|---|---|---|
| **Paper trading** (market data only, no orders sent) | **Kite Connect paid plan** — the free Personal plan has no live or historical market data | Not needed |
| **Live trading** (real orders) | Paid plan, plus a Zerodha account with API access | **Required** — see 6.3 |

At the time of writing Zerodha lists the Personal plan as free (orders, GTT, portfolio, no market
data) and the Connect plan as ₹500 per month per API key (adds live and historical data).
Prices and terms change; confirm on Zerodha's
[Kite Connect page](https://support.zerodha.com/category/trading-and-markets/general-kite/kite-api/articles/how-do-i-sign-up-for-kite-connect).

### 6.2 Create the Kite Connect account and app

1. You need a **Zerodha trading account** (client ID). The app form asks for it.
2. Go to <https://developers.kite.trade/signup> and register with the email linked to your
   Zerodha account (name, password, mobile number, state).
3. Choose and pay for a plan (see 6.1). For AshwaX's market data you need the paid one.
4. Open **My Apps → Create New App** and fill in:
   - **App name:** anything, for example `AshwaX`
   - **Zerodha client ID:** your own ID — a wrong one gives "User not enabled for the app"
   - **Redirect URL:** `http://127.0.0.1:8000` (copy it exactly). See the box below.
   - **Postback URL:** leave it **empty**. See the box below.

   > **What goes in the two URL fields**
   >
   > | Field | Enter | Why |
   > |---|---|---|
   > | Redirect URL | `http://127.0.0.1:8000` | After you log in, Zerodha sends the one-time `request_token` to this address. AshwaX only reads the token out of that URL, so it must be a local address (`127.0.0.1` or `localhost`) and nothing has to be listening on that port. In a manual login the browser may then say "this site can't be reached"; that is expected, and the token is in the address bar. |
   > | Postback URL | *(leave empty)* | Zerodha uses it to push order updates to a public HTTPS address. AshwaX does not use it: order status comes from polling the broker. |
   >
   > A wrong **Zerodha client ID** gives "User not enabled for the app". If you change the Redirect
   > URL later, edit the app on developers.kite.trade; no change to `.env` is needed.

5. After creating it you get an **API key** and an **API secret**. Keep the secret private.
6. Turn on TOTP two-factor login for your Zerodha account if you want automated daily login (see
   Zerodha's support pages), and keep the secret key shown when you set it up.

### 6.3 Static IP (needed to place real orders)

**Live trading will not work without a registered static IP.** Zerodha rejects every API order
that does not come from a registered static public IP. Paper trading needs none.

Under the retail algo-trading rules that apply to API trading in India, Zerodha only accepts API
**order** requests from an **IP address you have registered**, and that address must be
**static** — a fixed public IPv4 address that does not change. Facts from Zerodha's own
documentation and staff forum replies:

- It applies to **placing orders** only. Market data, positions and the order book work from any
  IP. That is why **paper trading needs no static IP**.
- Register it in the Developer Console at <https://developers.kite.trade> → your profile →
  **IP Whitelist**. Zerodha allows one primary and one optional secondary IP, and the IP can be
  changed about once a week.
- Zerodha checks the IP the request **actually leaves from**. A home connection with a changing
  IP, a mobile hotspot or a VPN that changes address will have orders **rejected**.
- Order requests from an unregistered IP are rejected, so test with a small AMO order first.
- One IP may be shared only within immediate family (spouse, dependent children, dependent
  parents). Sharing beyond that can get the API keys suspended.
- Other rules apply at the same time: at most **10 orders per second** per client account (above
  that the strategy must be registered with the exchange), and market / SL-M orders need a
  non-zero **market protection** value.

How to get a static IP: ask your internet provider for one, or run AshwaX on a cloud server
(VPS) that has a fixed public address and register that. Which of these is acceptable to the
exchange for your situation is for you to confirm with Zerodha. Zerodha's pages do not name the
exact SEBI circular, so check the current rules with your broker before trading live.

### 6.4 Connect AshwaX to Kite

1. On Windows, install the credential-store dependency used by the login helper:
   `pip install pywin32` (not needed for paper mode or Docker).
2. Put the API key, secret and user ID in `.env`:
   ```ini
   KITE_API_KEY=...
   KITE_SECRET=...
   KITE_USER_ID=...
   # KITE_ACCESS_TOKEN is written automatically each day; leave it blank
   ```
3. For automated daily login (needs the `[autologin]` extra), store your password and TOTP
   secret once in the OS-protected machine store. They are never written to a file:
   ```bash
   python -m src.brokers.kite_auth --setup
   ```
   After that, `launcher.py` refreshes the session token on every start.

Kite access tokens are valid for one trading day and expire the next morning before market open,
and creating a new session invalidates the older token. This is why the system logs in again at
each start.

## 7. LLM providers

LLMs tag news, generate ideas for the LLM agents and act as the G9 reviewer. Free tiers are
enough to get started. Fill in the keys you have:

```ini
GEMINI_API_KEY=          # https://aistudio.google.com  (free tier)
# GROQ_API_KEY=          # https://console.groq.com     (free tier)
CLOUDFLARE_API_TOKEN=    # Cloudflare Workers AI        (free tier)
CLOUDFLARE_ACCOUNT_ID=
ANTHROPIC_API_KEY=       # optional, paid
# OLLAMA_MODEL=llama3    # optional local fallback
```

The order in which providers are tried for each job is set in `config/global.json` → `llm`
(`trade_gate`, `background`, `discretionary`, `swing_g9`, …). Providers without a key are
skipped. If a strategy needs a G9 verdict and no provider answers, that trade is **not** taken.

**What stops trading without a key.** With no LLM key the engine still runs, but every strategy that
needs a G9 verdict is blocked by design (no verdict, no trade). These are blocked:
`options_seller_desk_v3`, `options_expiry_day`, `nifty_weekly_iron_condor`, `breadth_gated_breakout`,
`flat_resistance_breakout`, `llm_swing_agent`, `llm_intraday_agent`. These still trade, because they do
not use the gate: both index straddles, `options_trend_call_buyer`, `options_intraday_short_premium`,
`options_intraday_short_premium2` and `sma445_band_portfolio`. If you see only a few strategies trading,
check this first. At startup the engine logs `llm_no_provider_blocked_strategies` with the exact list,
and raises it on the Alerts tab and on Telegram. During market hours the Watcher check
`logs.strategy_blocked` repeats the warning while a strategy keeps being refused.

Put the keys in the project `.env`. A variable set only with `setx` for your own user is invisible to a
service running as LocalSystem.

**Restart after adding a key.** `.env` is read once, when AshwaX starts, so a key added while it is running
is not seen until you restart (the service: `nssm restart AshwaX`). The dashboard's **LLM Models** card
re-checks every provider at a start whenever the last check was not fully healthy or you added or removed a
key (and always at 08:10 and 16:30), so after you add a key and restart it should turn from `NO_KEY` to `OK`
within a minute or two. A healthy setup is deliberately not re-probed on every restart: each probe spends
free-tier quota, and Gemini is the first reviewer for swing and intraday trades. The card shows the *last check*, with its time; if that time is
older than your restart, the restart did not happen. A provider line must be a real assignment: a leading `#`
comments it out (for example `# GROQ_API_KEY=` is ignored until you remove the `#`).

**See exactly what AshwaX sees** (it never prints a key, only "set (39 chars)", "empty", "commented out" or
"missing", and warns about a `.env.txt` that Notepad may have created):

```bash
python -m src.llm.key_check
```

**Free-tier limits.** Groq's free tier allows about 10 requests a minute and Gemini's free tier a small
number a day, so a probe can read `QUOTA`: the key works, the provider is throttled right now. That shows
amber (degraded), not red, and clears on its own. News classification runs all day on the *background*
chain, which tries Cloudflare first and then Groq; with no Cloudflare key it uses Groq alone and competes
with the trade gates for the same 10 a minute. Add the free Cloudflare Workers AI keys
(`CLOUDFLARE_API_TOKEN`, `CLOUDFLARE_ACCOUNT_ID`) so news goes there. Anthropic is optional and paid; its
`NO_KEY` rows are expected if you do not use it.

## 8. Telegram alerts (optional)

1. In Telegram, message **@BotFather** → `/newbot` → copy the token.
2. Send your new bot any message, then open
   `https://api.telegram.org/bot<TOKEN>/getUpdates` and copy `result[0].message.chat.id`.
3. Add both to `.env`:
   ```ini
   TELEGRAM_BOT_TOKEN=...
   TELEGRAM_CHAT_ID=...
   ```

Leave both blank to turn notifications off. Which events are sent is set in
`config/notifications.json`.

## 9. Dashboard

```bash
cd dashboard_react
npm install
cd ..
```

`launcher.py` starts the dashboard for you, so you don't need to run `npm run dev` yourself.

## 10. First run

```bash
python launcher.py
```

It starts:

| Component | Address |
|---|---|
| API backend (`src/api/server.py`) | internal, port 3000 — the dashboard talks to it; you never open it |
| **React dashboard — open this** | <http://localhost:5173> |
| Orchestrator (scan / risk / exit loops) | background process |

`launcher.py` is the **only** supported entry point; don't start the API server or the orchestrator
separately. Press `Ctrl+C` to stop everything cleanly.

On the first start, AshwaX applies the migrations and begins backfilling market history. The
backfill respects broker rate limits and can take a while. Strategies that need history stay
idle until it finishes.

### 10.1 Download the price history once (do this on a new install)

The automatic startup backfill is deliberately **skipped on a weekday before 15:30** (it would
compete with live trading for the broker's rate limit). It runs after the close, and the 16:00 end-of-day
loop keeps it current. So if you install in the morning, or want everything ready now, run the
downloader once. It needs the database (section 4) and a working broker login (section 6.4):

```bash
python -m src.market_data.ohlcv_downloader --universe nifty500
```

It is delta-aware, so it is safe to run again and only fetches what is missing. Use `--universe nifty50`
for a quick first pass, or `--symbols INFY,TCS` for specific names. Plan for 15 to 40 minutes or more for
the full Nifty 500 (the broker allows only a few requests a second). Run it while the market is closed.

What you get is limited by the broker, not by AshwaX: daily and weekly candles reach back years
(`ohlcv_history_years` in `config/global.json`, default 5), but intraday history is short, about 200 days of
15-minute and 100 days of 5- and 10-minute candles. Older intraday data does not exist through the API, so
it cannot be downloaded. Strategies need at least about 200 daily candles (200-day average) and 252 (relative
strength), so wait for the daily download to finish before expecting signals. To check what you have:

```sql
SELECT timeframe, count(*) AS candles, min(ts)::date AS first_day, max(ts)::date AS last_day
FROM ohlcv_candles GROUP BY timeframe ORDER BY timeframe;
```

If the `1d` last day is old or its count is small, check `logs/market_data.log` for `fetch failed` lines
(usually an expired broker login) and run the downloader again.

### 10.2 Kite WebSocket price feed

With a Kite login, prices come from Kite's WebSocket feed while the socket is healthy and fall back to the
normal REST call otherwise (`market_data.kite_ws.enabled` in `config/global.json`, shipped **on**; set it to
`false` and restart to go back to REST only). Faster prices also drive the desk exit sweep (every 5 s), the
1 s polling of the intraday short-premium and trend-call-buyer loops, and the dashboard price feed. It opens
one Kite socket for the engine and one for the dashboard API (Kite allows 3 per key). Look for
`kite_ws_stats` in the log (`ws_share`, `lag_p50_s`, `lag_p95_s`). It applies to Kite only.

## 11. Run as a Windows service (optional)

You do not need this to try AshwaX: `python launcher.py` runs everything. Use the service only to
keep AshwaX running across reboots. **First make sure `python launcher.py` works in a normal
terminal**, then set up the service.

### 11.1 Before you run the setup script

Run it from an **Administrator** PowerShell (Start, type `powershell`, right-click, Run as
administrator). Starting, stopping and restarting a service needs this too: without it
`nssm restart` says "Can't open service! OpenService(): Access is denied".

The script `ops/service_setup.ps1` then checks the rest and tells you what is missing:

1. **Python.** It uses the `python` found on PATH (never the Microsoft Store stub). To choose
   another one, pass it: `.\ops\service_setup.ps1 -PythonExe "C:\Program Files\Python313\python.exe"`.
   Find yours with `python -c "import sys; print(sys.executable)"`.
2. **NSSM.** If `nssm` is missing it installs it with Chocolatey. If Chocolatey is missing too, it
   stops with instructions: install Chocolatey from <https://chocolatey.org/install>, or
   download `nssm.exe` from <https://nssm.cc> and copy the 64-bit `nssm.exe` into
   `C:\Windows\System32`, then open a **new** Administrator PowerShell and run it again.
3. **Packages.** It tries to import the main packages the way the service will (ignoring your
   user folder) and prints a warning with the exact fix if that fails; see 11.2.

### 11.2 Install the packages for the service's Python (the usual cause of failures)

The service runs as the built-in **LocalSystem** account, not as you. It sees only packages
installed **machine-wide** (in `C:\Program Files\Python313\Lib\site-packages`), never the ones
`pip` put in your own user folder (`%APPDATA%\Python\...`). If a package is only in your user
folder, `launcher.py` works in your terminal but the service stops with
`ModuleNotFoundError: No module named '...'`.

In the **Administrator** PowerShell, using the same Python the service uses:

```powershell
& "C:\Program Files\Python313\python.exe" -m pip install -r requirements.txt
& "C:\Program Files\Python313\python.exe" -s -c "import httpx, asyncpg, pandas; print('ok')"
```

The `-s` flag makes Python ignore your user folder, which is how the service sees things. It must
print `ok`. If it says `No module named 'x'` even though `pip` says "Requirement already
satisfied", the package is only in your user folder. Force a machine-wide copy:

```powershell
& "C:\Program Files\Python313\python.exe" -m pip install --ignore-installed --no-deps x
```

If you use automatic Kite login (`[autologin]`), its browser must also be where the service can
find it, because Playwright downloads it into your user folder by default:

```powershell
setx PLAYWRIGHT_BROWSERS_PATH "C:\ms-playwright" /M
$env:PLAYWRIGHT_BROWSERS_PATH = "C:\ms-playwright"
& "C:\Program Files\Python313\python.exe" -m playwright install chromium
```

The service also needs the same variable after the service is registered:
`nssm set AshwaX AppEnvironmentExtra PLAYWRIGHT_BROWSERS_PATH=C:\ms-playwright`.

Stored broker credentials (`python -m src.brokers.kite_auth --setup`) are machine-wide, so the
service account can read them without extra steps. The dashboard needs `npm install` done once
(section 9); the service's working folder is the project folder, so it finds `.env` there.

An alternative that avoids all of the above is to run the service as **your own Windows
account**: `services.msc`, open **AshwaX**, **Log On** tab, **This account**. Then it sees the
packages and the browser in your user folder.

### 11.3 Register and manage the service

```powershell
.\ops\service_setup.ps1
```

This registers `launcher.py` as the `AshwaX` service through NSSM. The service starts on boot and
is deliberately **not** auto-restarted after a crash, so a failure waits for a person to look at
it instead of looping unattended.

```powershell
nssm status AshwaX
Restart-Service AshwaX      # or: nssm restart AshwaX   (Administrator shell)
Stop-Service AshwaX
Get-Content logs\service_stderr.log -Tail 40    # the real error is here when it will not start
```

When you check a restart, look at the timestamps in the log: if the last lines are old, the
restart did not happen (usually because the shell is not elevated).

### 11.4 Keep the PC awake (the usual reason a service "stops in the morning")

A service has nobody at the keyboard, so Windows' idle timer puts the PC to sleep. Everything stops at
once: no heartbeat, no entries, and the strategies' entry windows pass while the PC sleeps. A normal
`python launcher.py` works only because you are sitting there. The launcher now asks Windows not to
idle-sleep (`keep_awake_on` appears in `logs/launcher.log`), but lid-close, a manual Sleep and hibernate
are Windows settings that no program can override. In an **Administrator** PowerShell:

```powershell
powercfg /change standby-timeout-ac 0       # never sleep on mains power
powercfg /change hibernate-timeout-ac 0     # never hibernate on mains power
powercfg /setacvalueindex SCHEME_CURRENT SUB_BUTTONS LIDACTION 0   # closing the lid: do nothing (on mains)
powercfg /setactive SCHEME_CURRENT
```

Keep a laptop plugged in. To see what is holding or releasing the PC, and when it last woke:

```powershell
powercfg /requests        # python.exe should be listed under SYSTEM while AshwaX runs
powercfg /lastwake
```

Event Viewer, Windows Logs, System, source `Kernel-Power` (event 42 = went to sleep, 107 = resumed),
shows every sleep. Inside AshwaX, a gap of more than a minute between lines of `logs/supervisor.log`
means the PC was suspended. If it sleeps anyway, the launcher logs `system_resume_detected`, sends a
Telegram message when the network is back (how long it slept, how many market minutes were lost) and
restarts the engine; the same text shows on the Alerts tab.

## 12. Verify the install

```bash
pytest -q                                   # unit tests should pass
python tools/config_audit.py                # checks config/*.json for consistency
```

Then open <http://localhost:5173> and check:

- Every segment and strategy shows as **paper**.
- The system-health view shows the database connected and the loops running.
- During market hours, open positions and orders show real paper fills only; the dashboard
  never shows mock data.

## 13. Troubleshooting

| Symptom | Likely cause / fix |
|---|---|
| `could not connect to server` at startup | PostgreSQL isn't running, or `DB_URL` is wrong. |
| Port 3000 or 5173 already in use | Another copy is running. `launcher.py` sweeps stale processes on start; close any old terminal that still has it open. |
| No signals all day | Expected at first: market history is still backfilling, or regime/breadth gates are correctly blocking entries. Check the scan log lines. |
| Every trade rejected at **G9** | No LLM provider answered. Add at least one key (§7) and check the provider chain in `config/global.json`. |
| `kite_login_failed ... Executable doesn't exist ... chrome-headless-shell` | The Playwright package is installed but its browser was never downloaded. Run `python -m playwright install chromium` (use `python -m`: a plain `playwright` command is often "not recognized" because pip's scripts folder is not on PATH). Then restart `launcher.py`. |
| `launcher.py` works in a terminal, but the **service** stops with `ModuleNotFoundError` | The service runs as LocalSystem and cannot see packages installed in your user folder. Install them machine-wide as Administrator and check with `python -s -c "import x"`; see §11.2. |
| `nssm restart AshwaX`: `Can't open service! OpenService(): Access is denied` | The PowerShell window is not running as Administrator. Open it with Run as administrator (§11.1). |
| `service_setup.ps1`: `NSSM is not installed and Chocolatey is not available` | Install NSSM (or Chocolatey) as described in §11.1, open a new Administrator PowerShell, run the script again. |
| `orchestrator_hung_restarting` with `heartbeat_age_s` of hours, `*_missed_entry` around 09:50, holes of hours in `logs/supervisor.log` | The PC went to sleep. See section 11.4. |
| `ConnectionResetError 10054` or `getaddrinfo failed` right after a gap in the log | Same cause: the network stack resets when Windows wakes. Section 11.4. |
| Seller desk, expiry day, condor, breakout and LLM agents never trade; log says `g9_no_verdict`, `no_llm_provider` or `NO_KEY` | No LLM provider is configured. Add a key to `.env` (section 7) and restart. The strategies that do not need a key keep trading. |
| `git pull`: "Not possible to fast-forward" | Your copy has its own commits. Back them up on a branch and adopt GitHub's version; the steps are in section 15. |
| `git pull`: "Your local changes would be overwritten" | You edited a tracked `config/*.json` file. Stash it, pull, pop it; `.env` is never involved. See section 15. |
| LLM Models card still says `NO_KEY` after you added a key | Run `python -m src.llm.key_check`. Then restart AshwaX (keys are read at start), make sure the line in `.env` has no leading `#` and the file is really named `.env` (not `.env.txt`), and check the card's "Last check" time is after the restart. Section 7. |
| LLM Models card: `QUOTA` (rate limit reached) | Not a broken key: the free tier's per-minute cap is used up. It clears by itself. Add the free Cloudflare keys so news stops sharing Groq's quota (section 7). |
| LLM Models card: gemini `404 NOT_FOUND ... API version v1` | An older version that did not pin Gemini's `v1beta` API. `git pull --ff-only` and restart (section 15). |
| Kite `TokenException` | The daily session expired. Restart the launcher (it refreshes the token) or rerun `python -m src.brokers.kite_auth`. |
| `'vite' is not recognized` in the log, then `core_process_down_stopping` and everything stops | The dashboard's Node packages are not installed, so the dashboard process exits and the launcher stops the whole stack. Run `cd dashboard_react` then `npm install` (Node 20.19+ or 22+, see §1 and §9), then start `launcher.py` again. |
| Dashboard blank | Run `npm install` in `dashboard_react/` and use Node 20.19+ or 22+. |

Logs are written to `logs/` as pipe-delimited lines (`timestamp | level | module | message`).

## 14. Before you ever go live

Going live is three deliberate edits; nothing in the code makes them for you:

1. `config/operator.json` → `account.paper_mode_locked: false`
2. `config/global.json` → `system.segments.<segment>.paper_mode: false` (one segment at a time)
3. `config/strategies_registry.json` → that strategy's `execution_mode: "live"`

Do this only after the strategy has a long, positive **after-cost** paper record (for example
dozens of trades, profit factor ≥ 1.2, positive expectancy), the money limits in
`config/capital.json` fit your account, and broker-side protective stops are confirmed working.
To return to safety at any time, run `cp config/examples/*.json config/` and restart.

## 15. Update to a newer version (keeps your `.env`)

`.env`, `logs/`, the stored broker credentials (`config/.machine_secrets.dat`) and your database are
**not tracked by git**, so `git pull` never reads, changes or deletes them. The files you can collide
with are the tracked `config/*.json` ones (`capital.json`, `operator.json`, `risk.json`,
`strategies_registry.json`, ...) if you edited them. Run these in PowerShell from the project folder.

```powershell
# 1. Stop AshwaX first (Administrator shell for the service)
nssm stop AshwaX                      # or press Ctrl+C in the launcher window

# 2. Back up your settings (copies, nothing is changed)
Copy-Item .env ..\ashwax-env.backup
Copy-Item config ..\ashwax-config.backup -Recurse

# 3. See what you changed locally (empty output = nothing, the pull is trivial)
git status --short

# 4a. Nothing changed locally: this ONE command downloads and applies the new version
git pull --ff-only

# 4b. You edited files in config\: the pull is still the same command (git pull --ff-only).
#     The stash only parks your edits so the pull cannot collide with them, then restores them.
#     ("my settings" is just a label for the stash; it changes nothing.)
git stash push -m "my settings" -- config     # park your config edits
git pull --ff-only                            # <- this is the line that updates your files
git stash pop                                 # restore your edits (conflict? see the note below)

# 5. Install what the new version needs
pip install -r requirements.txt       # as Administrator with the service's Python if you run the service (see 11.2)
cd dashboard_react; npm install; cd ..

# 6. Does the new .env.example have keys your .env lacks? (prints names only, never values)
$have = Get-Content .env | ForEach-Object { ($_ -split '=')[0].Trim() -replace '^#\s*','' }
Get-Content .env.example | Where-Object { $_ -match '^#?\s*[A-Z][A-Z0-9_]*=' } |
  ForEach-Object { ($_ -split '=')[0].Trim() -replace '^#\s*','' } | Where-Object { $_ -notin $have }

# 7. Start again (database migrations are applied automatically at start)
nssm start AshwaX                     # or: python launcher.py
```

Afterwards check `logs\launcher.log` for `ashwax_starting` and no errors, and `logs\supervisor.log` for
fresh heartbeats.

**If `git stash pop` reports a conflict** in a config file, the new version changed the same lines
you did. Open the file, keep the new structure and re-apply only your own values (the markers are
`<<<<<<<`, `=======`, `>>>>>>>`), then save it. Do not run `git checkout -- .` to make the conflict go
away: it throws your edits away. Your backup from step 2 is the reference. After resolving, mark the file resolved with
`git add config\<file>.json` then `git reset -q` (this stages nothing, it only clears the conflict flag), and drop the
stash with `git stash drop`.

**If `git pull` says "Your local changes would be overwritten"**, you skipped step 4b: stash `config`
as shown, pull, and pop.

**If `git pull --ff-only` says "Not possible to fast-forward"** (or `git log` shows commits of your own, such
as "sync1", that are not on GitHub), your copy has local commits, so it has diverged. Keep them on a backup
branch, then adopt GitHub's version, then re-apply only what you still need. `.env` is not tracked, so it is
never touched. In PowerShell, with AshwaX stopped:

```powershell
git fetch origin
git status --short                           # anything listed here is an uncommitted edit: stash it first (next line)
git stash push -m "my edits" -- config       # only if config files were listed
git branch backup-my-commits                 # your own commits are now safe on this branch
git diff --stat origin/main...backup-my-commits   # exactly what YOUR commits changed (read it)
git reset --hard origin/main                 # safe here: nothing is lost, it is all on backup-my-commits
git stash pop                                # only if you stashed
# a file of yours you still want: git checkout backup-my-commits -- path\to\file
```

**Never use** `git reset --hard`, `git checkout .` or `git clean -fdx` to "get a clean update": the
first two erase your config edits and `git clean -x` also deletes `.env`.

Before restarting, confirm the paper locks you rely on are still in place (section 14): every segment
and strategy should still show **paper** on the dashboard.

## Docker

One command starts the whole system — the app (API, orchestrator and dashboard), PostgreSQL and
Redis — as a Compose project named `ashwax`. Everything runs in **paper mode** with the shipped
config.

### What you need

- Docker with Compose v2 (Docker Desktop on Windows / macOS, or Docker Engine on Linux).
- Kite Connect keys and the paid market-data plan: the app cannot start without `KITE_API_KEY`,
  because paper trading takes its market data from Kite (see [section 6](#6-broker-connection-kite-connect-angel-one-flattrade)).

### Start

```bash
cp .env.example .env
# edit .env: KITE_API_KEY, KITE_SECRET, KITE_USER_ID, KITE_ACCESS_TOKEN (today's token),
# and at least one LLM key such as GEMINI_API_KEY
docker compose up -d --build
```

The first build takes several minutes. Then open **<http://localhost:5173>**. The container
reports `healthy` once the API answers; check with `docker compose ps`.

### What gets started

| Service | Image | Purpose |
|---|---|---|
| `app` | built from `Dockerfile` (`ashwax:latest`) | `launcher.py`: API, orchestrator, dashboard |
| `db` | `postgres:16` | all state; the schema is created automatically on first start |
| `redis` | `redis:7-alpine` | news de-duplication and option-chain cache |

Only the dashboard port is published. The API listens inside the container and the dashboard
reaches it through its own `/api` address, so there is nothing else to open or secure.

### Settings (all in `.env`)

| Variable | Default | Meaning |
|---|---|---|
| `DASHBOARD_PORT` | `5173` | Host port for the dashboard (change it if 5173 is taken) |
| `POSTGRES_PASSWORD` | `ashwax` | Database password. Change it if you ever expose the database port |
| `KITE_ACCESS_TOKEN` | — | Kite's daily session token (see below) |

### Where your data lives

| Data | Location |
|---|---|
| Configuration (`config/*.json`) | your project folder, mounted into the container, so edits in the dashboard Configuration tab are saved there |
| Database | Docker volume `ashwax_pgdata` |
| Logs and downloaded market data | Docker volumes `ashwax_ashwax_logs` and `ashwax_ashwax_data` |

### Everyday commands

```bash
docker compose logs -f app        # follow the application log
docker compose restart app        # restart after editing config
docker compose up -d --build      # rebuild after pulling new code
docker compose down               # stop, keep all data
docker compose down -v            # stop and DELETE the database and logs
```

### Daily Kite login

Kite needs a fresh access token every trading day, and the image has no browser for the
automated login. Each morning put the day's token into `KITE_ACCESS_TOKEN` in `.env`, then run
`docker compose up -d` again. Without a valid token the app starts, but live quotes fail.

Instead of `.env`, you can pass the login password and TOTP secret as
`ASHWAX_SECRET_KITE_LOGIN_<USERID>` and `ASHWAX_SECRET_KITE_TOTP_<USERID>`; the Windows
credential store is not available in a container.

### Limits of the Docker setup

- **Paper trading only.** Live trading from a container is untested — don't use it for real money.
- The dashboard runs from the Vite development server inside the image. It is fine for one
  user on a trusted machine, but don't put it on the public internet.
- `restart` is deliberately off: if the app stops it stays stopped until you look at the logs,
  the same as the Windows service.
- The dashboard shows an error panel instead of going blank if one tab fails to render; the
  error text is also in the browser console.

### Troubleshooting

| Symptom | Fix |
|---|---|
| `app` exits straight away with `KeyError: 'KITE_API_KEY'` | Add the Kite keys to `.env` and run `docker compose up -d` |
| Port already allocated | Set `DASHBOARD_PORT` to a free port in `.env` |
| Dashboard loads but shows no live prices | `KITE_ACCESS_TOKEN` is missing or expired — refresh it |
| `docker compose` can't connect to the daemon | Start Docker Desktop first |
| Start over completely | `docker compose down -v`, then `docker compose up -d --build` |
