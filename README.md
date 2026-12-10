# Tek Tranzit WhatsApp Cab Booking Bot

Windows-first FastAPI + Gemini (`google-genai`) + Meta WhatsApp Cloud API (`v25.0`) cab booking and FAQ assistant for **Tek Tranzit**.

The bot integrates four layers behind strict offline/live platform boundaries so every booking, FAQ, fare quote, driver availability check, confirmation, cancellation, and duplicate-delivery guardrail can be verified **100% offline** before switching on live WhatsApp and Gemini traffic:

1. **Webhook Receiver (`app/channels/webhook.py`, `app/main.py`)**
   - `GET /webhook`: Validates Meta `hub.mode=subscribe`, `hub.verify_token`, and echoes `hub.challenge`.
   - `POST /webhook`: Validates `X-Hub-Signature-256` (when `WA_APP_SECRET` is configured), ignores status-only delivery receipts without replying, deduplicates retried `message_id` deliveries in SQLite (`processed_messages`), and dispatches unique inbound customer messages.
2. **Conversation Engine (`app/engine/conversation.py`, `app/engine/tools.py`, `app/engine/gemini_client.py`)**
   - **Live / Gemini mode (`GeminiInboundMessageHandler` -> `GeminiBookingFAQEngine`)**: Uses the official `google-genai` SDK (`gemini-2.5-flash` by default) with structured tool calling (`search_faq`, `list_fare_cards`, `quote_fares`, `check_driver_availability`, `update_trip_details`, `confirm_and_create_booking`, `get_booking_status`, `cancel_booking`) and persistent SQLite conversation history + `TripDraft` session memory.
   - **Offline deterministic mode (`DefaultTekTranzitMessageHandler`)**: Runs locally with zero external API keys for interactive testing and offline verification.
3. **Storage & State (`app/data/csv_store.py`, `app/state/sqlite_store.py`, `app/data/sheets_sync.py`)**
   - **CSV data store (`data/`)**: Auto-seeds and manages `fares.csv` (Mini, Sedan, SUV), `drivers.csv`, `faq.csv`, and `bookings.csv` with atomic writes, driver availability assignment/rollback, and idempotent booking persistence.
   - **SQLite state (`data/tek_tranzit_state.db`)**: Stores `processed_messages`, `booking_idempotency`, conversation sessions/turns, `platform_events`, and redacted `telemetry_events`.
   - **Optional Google Sheets sync (`GOOGLE_SHEETS_SYNC_ENABLED=false` by default)**: Best-effort append-only sync (`POST /api/v1/bookings/sync-sheets`) that never blocks primary CSV/SQLite writes.
4. **Outbound Sender (`app/channels/whatsapp.py`, `app/channels/simulated.py`, `app/boundaries/platform.py`)**
   - **Live mode (`WhatsAppCloudAPISender`)**: Dispatches text, interactive quick-reply buttons, interactive lists, and booking confirmation cards to Meta Graph API `v25.0` (`https://graph.facebook.com/v25.0/{WA_PHONE_NUMBER_ID}/messages`) with transient retry handling.
   - **Offline mode (`SimulatedChannel` / `DummyChannelBoundary`)**: Captures all outbound replies locally in memory and SQLite without making any external network requests.

---

## Repository Layout

```text
tek-tranzit-bot/
├── app/
│   ├── boundaries/          # Platform boundaries, DummyRegistry, and static/runtime dummy scanner (§8)
│   ├── channels/            # Meta webhook receiver, Graph API v25.0 sender, SimulatedChannel, fixture demo
│   ├── data/                # CSVDataStore, auto-seeding, optional Google Sheets sync
│   ├── engine/              # GeminiBookingFAQEngine, google-genai client, FakeGeminiModel, tool declarations
│   ├── state/               # SQLiteStateStore (dedup, idempotency, integration_events, chat_logs, telemetry)
│   ├── chat_logger.py       # Separate PII-redacted chat transcript logger isolated from telemetry (§9)
│   ├── config.py            # Typed pydantic-settings configuration & secret redaction
│   ├── container.py         # Dependency container wiring receiver, engine, storage, sender, integration, web chat
│   ├── integration.py       # Authenticated POST /integration/events & idempotent thank-you flow (§7.8)
│   ├── main.py              # FastAPI app factory, admin shielding middleware, public/admin routes, deep health
│   ├── models.py            # Domain Pydantic models
│   ├── preflight.py         # Secret-safe Windows startup preflight checks (incl. dummy scanner & security)
│   ├── security.py          # Admin route shielding, integration auth (API key/HMAC), sliding-window rate limiter
│   ├── telemetry.py         # Runtime-toggleable redacted structured telemetry & phone masking (§9)
│   ├── telemetry_runner.py  # Telemetry summary, privacy audit, JSONL export & toggle self-check runner (§9)
│   ├── tunnel.py            # Secret-safe ngrok tunnel helper & dry-run planner
│   └── web_chat.py          # Public POST /chat handler with strict web identity restrictions (§7.9)
├── data/                    # Seeded CSV files (fares.csv, drivers.csv, faq.csv, bookings.csv)
├── docs/
│   └── ACCEPTANCE_AND_LIVE_CHECKLIST.md
├── scripts/
│   ├── preflight.ps1                # PowerShell wrapper for app.preflight
│   ├── run_offline_tests.ps1        # 7-step offline acceptance & verification runner
│   ├── run_telemetry.py             # CLI wrapper for telemetry summary/export/toggle verification (§9)
│   ├── simulate_local.py            # Scripted E2E offline simulation & interactive CLI chat REPL
│   ├── start_bot.ps1                # Windows-first FastAPI (+ optional ngrok) startup script
│   ├── start_ngrok.py               # Standalone ngrok HTTPS tunnel starter & dry-run verifier
│   └── verify_webhook_offline.py    # Offline Meta webhook fixture & Graph API v25.0 mock check
├── tests/
│   ├── fixtures/whatsapp/           # Captured Meta WhatsApp webhook & Graph API v25.0 JSON fixtures
│   └── test_*.py                    # Unit, integration, preflight/tunnel, and full-stack E2E tests
├── .env.example             # Template environment file (safe to commit)
├── .gitignore               # Ignores .env, *.db, caches, virtualenvs, and service account keys
├── pyproject.toml           # Project metadata, pytest config, ruff config
├── requirements.txt         # Runtime, optional Sheets, and test dependencies
└── README.md                # This file
```

---

## Windows Prerequisites & Installation

### Prerequisites
- **Windows 10 / 11** with **Windows PowerShell 5.1+** (or PowerShell 7+)
- **Python 3.11+** (`python --version`)
- **For live WhatsApp testing only**:
  - Meta Developer App with WhatsApp Cloud API (`v25.0`)
  - Google AI Studio `GEMINI_API_KEY`
  - `ngrok` (bundled via `pyngrok` in `requirements.txt`, or native `ngrok.exe` on `PATH`) and an ngrok authtoken

### Step 1: Create and Activate a Virtual Environment (PowerShell)

```powershell
cd D:\Paperclip-Workspace\projects\tek-tranzit-bot
python -m venv .venv
.\.venv\Scripts\Activate.ps1
```

> **Execution Policy Note**: If PowerShell blocks script activation, run once for the current session:
> ```powershell
> Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass
> ```

### Step 2: Install Dependencies

```powershell
python -m pip install --upgrade pip
pip install -r requirements.txt
```

Optional linter (`ruff`) for development:

```powershell
pip install ruff
```

### Step 3: Verify Seeded Offline CSV Data

The repository already ships seeded `data/fares.csv`, `data/drivers.csv`, `data/faq.csv`, and `data/bookings.csv` files, and `AUTO_SEED_CSV=true` also seeds missing files automatically on startup. To seed or inspect manually:

```powershell
python -m app.data.seed
```

---

## Configuration (`.env`)

Copy `.env.example` to `.env` if you do not already have a local `.env` file:

```powershell
Copy-Item .env.example .env
```

> **Security Rule**: Never commit `.env`, never paste secret values into logs/issues, and never overwrite an existing `.env`. All preflight, telemetry, and `/health` outputs redact secrets and report boolean presence only.

### Key Environment Variables

| Variable | Default (`.env.example`) | Required in Offline Mode | Required in Live Mode | Description |
| --- | --- | --- | --- | --- |
| `APP_ENV` | `development` | No | No | `development`, `test`, or `production` |
| `HOST` | `0.0.0.0` | No | No | FastAPI bind host |
| `PORT` | `8000` | No | No | Local FastAPI port (overridable with `-Port 8000` / `--port 8000`) |
| `LOG_LEVEL` | `INFO` | No | No | `DEBUG`, `INFO`, `WARNING`, `ERROR`, `CRITICAL` |
| `CHANNEL_MODE` | `simulated` | `simulated` | `whatsapp` | `simulated` (offline) or `whatsapp` (Meta Graph API) |
| `PLATFORM_BOUNDARY_MODE` | `dummy` | `dummy` | `live` | `dummy` blocks all live external APIs; `live` enables external calls |
| `WA_TOKEN` | *(placeholder)* | No | **Yes** | Meta WhatsApp Cloud API Bearer access token |
| `WA_PHONE_NUMBER_ID` | *(placeholder)* | No | **Yes** | Meta WhatsApp Phone Number ID |
| `WA_VERIFY_TOKEN` | *(placeholder)* | No | **Yes** | Shared token for `GET /webhook` challenge verification |
| `WA_APP_SECRET` | *(empty)* | No | Recommended | Meta App Secret for `X-Hub-Signature-256` HMAC validation |
| `WA_API_VERSION` | `v25.0` | No | No | Meta Graph API version (`v25.0`) |
| `GEMINI_API_KEY` | *(placeholder)* | No | **Yes** | Google Gemini API key for `google-genai` SDK |
| `GEMINI_MODEL` | `gemini-2.5-flash` | No | No | Gemini model identifier |
| `GEMINI_TEMPERATURE` | `0.2` | No | No | Sampling temperature |
| `GEMINI_MAX_TOOL_ROUNDS` | `6` | No | No | Loop guard for tool-calling rounds per turn |
| `CONVERSATION_HISTORY_LIMIT` | `20` | No | No | Max prior turns loaded from SQLite per session |
| `NGROK_AUTHTOKEN` | *(placeholder)* | No | Recommended | ngrok authtoken used by `scripts/start_ngrok.py` |
| `DATA_DIR` | `data` | No | No | Directory containing CSV files |
| `SQLITE_DB_PATH` | `data/tek_tranzit_state.db` | No | No | SQLite database for dedup, sessions, and telemetry |
| `AUTO_SEED_CSV` | `true` | No | No | Automatically seed missing CSV files on startup |
| `GOOGLE_SHEETS_SYNC_ENABLED` | `false` | No | Optional | Opt-in Google Sheets append sync |
| `GOOGLE_SHEETS_SPREADSHEET_ID` | *(empty)* | No | If sync enabled | Target Google Spreadsheet ID |
| `GOOGLE_SHEETS_CREDENTIALS_FILE` | *(empty)* | No | If sync enabled | Path to Google service account JSON file |
| `GOOGLE_SHEETS_BOOKINGS_RANGE` | `bookings!A1` | No | If sync enabled | Target A1 range for appended booking rows |
| `TELEMETRY_ENABLED` | `true` | No | No | Enable/disable redacted structured telemetry (also toggleable at runtime) |
| `TELEMETRY_STORE_IN_SQLITE` | `true` | No | No | Persist telemetry events to SQLite |
| `TELEMETRY_WRITE_JSONL` | `false` | No | Optional | Also mirror telemetry events to `TELEMETRY_LOG_PATH` (`data/logs/telemetry.jsonl`) |
| `CHAT_LOGGING_ENABLED` | `true` | No | No | Enable separate chat transcript logging isolated from telemetry |
| `CHAT_LOG_STORE_IN_SQLITE` | `true` | No | No | Persist chat transcripts in dedicated `chat_logs` SQLite table |
| `CHAT_LOG_REDACT_PII` | `true` | No | No | Redact inline phone numbers and secrets from logged chat text |
| `INTEGRATION_REQUIRE_AUTH` | `true` | No | Yes | Enforce fail-closed authentication on `POST /integration/events` |
| `INTEGRATION_API_KEY` | *(empty)* | No | Optional | Shared API key (`Authorization: Bearer` or `X-Integration-Key`) for `/integration/events` |
| `INTEGRATION_WEBHOOK_SECRET` | *(empty)* | No | Optional | HMAC-SHA256 secret (`X-Integration-Signature`) for `/integration/events` |
| `CHAT_RATE_LIMIT_ENABLED` | `true` | No | Yes | Enable sliding-window rate limiting on public `POST /chat` |
| `CHAT_RATE_LIMIT_REQUESTS` | `20` | No | No | Max `POST /chat` requests per client IP per window |
| `CHAT_RATE_LIMIT_SESSION_REQUESTS` | `12` | No | No | Max `POST /chat` requests per web `session_id` per window |
| `CHAT_RATE_LIMIT_WINDOW_SECONDS` | `60` | No | No | Sliding window duration in seconds for `POST /chat` |
| `ADMIN_API_KEY` | *(empty)* | No | Recommended | Shared admin key (`X-Admin-Key` or Bearer) to unlock shielded `/api/v1/*` and `/health/deep` |
| `SHIELD_ADMIN_ROUTES` | *(auto)* | No | `true` | Shield private admin/diagnostic routes (auto-enabled outside `APP_ENV=test`) |
| `ALLOW_LOCALHOST_ADMIN` | `false` | Optional | `false` | Dev-only direct loopback bypass (still blocks proxied/ngrok requests) |

---

## Offline Verification & Local Simulation (Windows)

All offline commands use isolated temporary storage and `--no-env-file` / `env_file=None` so they **never read `.env`**, **never modify workspace CSVs**, and **never make live network calls**.

### 1. One-Command Full Offline Acceptance Suite

Runs all 7 offline checks sequentially (preflight, full pytest suite, webhook fixture verifier, full-stack E2E simulation covering FAQ / fare / unavailable drivers / confirmation / duplicate delivery / cancellation, dummy registry/scanner check, telemetry toggle/separate chat logging runner, and ngrok dry-run):

```powershell
powershell -ExecutionPolicy Bypass -File .\scripts\run_offline_tests.ps1
```

### 2. Individual Offline Commands

```powershell
# Secret-safe offline startup preflight (no .env read)
powershell -ExecutionPolicy Bypass -File .\scripts\preflight.ps1 -Mode offline -NoEnvFile -SkipPortCheck -Port 8000

# Full unit + integration + E2E + security regression pytest suite
python -m pytest -v

# Offline Meta webhook fixture & Graph API v25.0 mock transport verification
python scripts\verify_webhook_offline.py

# Offline fixture demo module (JSON summary)
python -m app.channels.demo

# Scripted full-stack offline E2E simulation (FAQ, fare, unavailable drivers, confirmation, duplicate delivery, cancellation)
python scripts\simulate_local.py --scripted

# Interactive local chat simulator (offline SimulatedChannel REPL)
python scripts\simulate_local.py --interactive

# Dummy registry & codebase scanner (§8)
python -m app.boundaries.scanner --mode dummy --json

# Telemetry toggle & separate chat logging runner verification (§9)
python scripts\run_telemetry.py --verify-toggle

# ngrok startup dry-run plan (no .env read, no live tunnel opened)
python scripts\start_ngrok.py --dry-run --no-env-file --port 8000

# Code lint check (optional, if ruff is installed)
ruff check app scripts tests
```

### 3. Start the Local Offline Bot Server

Launch FastAPI locally in offline simulated mode (safe regardless of `.env` contents because process-level `CHANNEL_MODE=simulated` and `PLATFORM_BOUNDARY_MODE=dummy` are set for the run):

```powershell
powershell -ExecutionPolicy Bypass -File .\scripts\start_bot.ps1 -Mode offline -Port 8000
```

Once running, test locally in another PowerShell window:

```powershell
# Health & readiness
Invoke-RestMethod http://127.0.0.1:8000/health | ConvertTo-Json -Depth 5
Invoke-RestMethod http://127.0.0.1:8000/ready | ConvertTo-Json -Depth 5

# Send a simulated inbound WhatsApp message
Invoke-RestMethod -Method Post -Uri http://127.0.0.1:8000/api/v1/channel/simulated/inbound `
  -ContentType "application/json" `
  -Body '{"sender_phone":"+919876543210","sender_name":"Ananya","text":"Book Sedan from Indiranagar to Airport at 10:00 32 km"}' | ConvertTo-Json -Depth 6

# Inspect the simulated outbox
Invoke-RestMethod "http://127.0.0.1:8000/api/v1/channel/simulated/outbox?recipient=%2B919876543210" | ConvertTo-Json -Depth 6
```

Interactive OpenAPI docs are available at `http://127.0.0.1:8000/docs`.

---

## Live Startup on Windows (FastAPI + ngrok + WhatsApp + Gemini)

Before starting live mode, ensure your local `.env` has valid live credentials and:

```dotenv
CHANNEL_MODE=whatsapp
PLATFORM_BOUNDARY_MODE=live
```

### Step 1: Run Live Startup Preflight (Secret-Safe)

Validates Python version, dependencies, CSV files, SQLite write access, live boundary mode, boolean credential presence (never prints values), ngrok runtime availability, and local port availability:

```powershell
powershell -ExecutionPolicy Bypass -File .\scripts\preflight.ps1 -Mode live -Port 8000
```

### Step 2: Start FastAPI + ngrok Tunnel

**Option A — Single-command Windows launcher (recommended):**

```powershell
powershell -ExecutionPolicy Bypass -File .\scripts\start_bot.ps1 -Mode live -Port 8000 -WithNgrok
```

This runs live preflight, opens an HTTPS ngrok tunnel helper window pointing to port `8000`, and starts `uvicorn app.main:app`. When you stop FastAPI (`Ctrl+C`), the script cleans up the spawned ngrok helper process.

**Option B — Two separate PowerShell terminals:**

Terminal 1 (FastAPI server):
```powershell
powershell -ExecutionPolicy Bypass -File .\scripts\start_bot.ps1 -Mode live -Port 8000
```

Terminal 2 (ngrok HTTPS tunnel):
```powershell
python scripts\start_ngrok.py --port 8000
```

`start_ngrok.py` prints the exact **Meta Callback URL** (`https://<your-ngrok-domain>.ngrok-free.app/webhook`) without printing `NGROK_AUTHTOKEN`.

---

## Owner-Only Live Dashboard & External Verification Checklist

The offline suite verifies every local code path using doubles (`FakeGeminiModel`, `httpx.MockTransport`, `SimulatedChannel`, `FakeSheetsClient`). The following live checks **require the project owner** with access to the Meta Developer Dashboard, Google AI Studio, ngrok account, and a WhatsApp handset:

1. **Meta App Dashboard -> WhatsApp -> Configuration (Webhook Setup)**
   - Paste the live ngrok callback URL (`https://<domain>.ngrok-free.app/webhook`).
   - Enter the exact `WA_VERIFY_TOKEN` stored in your local `.env` and click **Verify and Save** (triggers `GET /webhook` and expects HTTP `200` echoing `hub.challenge`).
   - Under **Webhook fields**, verify **`messages`** is subscribed.
2. **Meta App Dashboard -> App Settings -> Basic (Webhook Signature Security)**
   - Confirm `WA_APP_SECRET` in `.env` matches your Meta App Secret so `POST /webhook` enforces `X-Hub-Signature-256` HMAC verification.
3. **Meta App Dashboard -> WhatsApp -> API Setup (Token, Phone ID & Test Recipients)**
   - Confirm `WA_PHONE_NUMBER_ID` matches the WhatsApp Business Phone Number ID.
   - Confirm `WA_TOKEN` is active (note: Meta temporary tokens expire every 24 hours; generate a permanent System User token for persistent operation).
   - If the Meta app is in Development/Sandbox mode, add and OTP-verify the test recipient phone number(s) under **To -> Manage phone number list**.
4. **Live ngrok Tunnel Verification**
   - Confirm `NGROK_AUTHTOKEN` in `.env` (or `ngrok config add-authtoken`) opens an HTTPS tunnel cleanly.
   - Remember: free ephemeral ngrok domains change on every restart and must be re-saved in Meta's Webhook Configuration unless using a reserved ngrok static domain.
5. **Live Gemini API Verification**
   - Confirm `GEMINI_API_KEY` has active quota/billing for `GEMINI_MODEL=gemini-2.5-flash` by observing a live WhatsApp turn in `/api/v1/diagnostics/events` (`engine.model.generate` with `status: "ok"`).
6. **Live WhatsApp Handset End-to-End Smoke Test**
   - Send a real FAQ question (e.g., *"What is your cancellation policy?"*) -> verify grounded answer from `data/faq.csv`.
   - Ask for a fare estimate (e.g., *"Quote fares for 20 km"*) -> verify Mini/Sedan/SUV INR quotes and interactive buttons.
   - Complete a booking flow -> tap **Confirm Booking** -> verify a confirmation card arrives on WhatsApp, one row is appended to `data/bookings.csv`, and the assigned driver changes to `assigned` in `data/drivers.csv`.
   - Confirm delivery receipts (`sent`/`delivered`/`read` webhooks) do not trigger duplicate replies.
7. **Optional Google Sheets Live Sync (only if enabling `GOOGLE_SHEETS_SYNC_ENABLED=true`)**
   - Share the target Google Sheet with the service account email from `GOOGLE_SHEETS_CREDENTIALS_FILE` (Editor access).
   - Set `GOOGLE_SHEETS_SYNC_ENABLED=true`, `GOOGLE_SHEETS_SPREADSHEET_ID`, and `GOOGLE_SHEETS_CREDENTIALS_FILE` in `.env`.
   - Re-run `.\scripts\preflight.ps1 -Mode live` and test `POST http://127.0.0.1:8000/api/v1/bookings/sync-sheets`.

See [docs/ACCEPTANCE_AND_LIVE_CHECKLIST.md](docs/ACCEPTANCE_AND_LIVE_CHECKLIST.md) for the complete acceptance matrix and recorded verification evidence.

---

## API & Diagnostics Endpoints

### Public / Authenticated External Entry Points (Preserved When Admin Routes Are Shielded)

| Method & Path | Auth / Protection | Purpose |
| --- | --- | --- |
| `GET /health` | Public (redacted) | Runtime health, SQLite ping, CSV counts, active boundary & handler mode |
| `GET /ready` | Public (redacted) | Readiness probe (`200` when SQLite + all 4 CSV files are ready, `503` otherwise) |
| `GET /webhook` | Meta `WA_VERIFY_TOKEN` | Meta WhatsApp webhook subscription verification (`hub.mode`, `hub.verify_token`, `hub.challenge`) |
| `POST /webhook` | `X-Hub-Signature-256` | Meta WhatsApp inbound message & delivery status webhook |
| `POST /chat` | Web identity restrictions + sliding-window rate limits (§7.9) | Public website chat endpoint (FAQ, fares, driver availability; blocks spoofed identities & unverified booking mutations/lookups; returns `429` + `Retry-After` on rate-limit excess) |
| `POST /integration/events` | Fail-closed `INTEGRATION_API_KEY` / `X-Integration-Signature` (§7.8) | Authenticated inbound integration event contract with idempotent thank-you delivery and booking completion |

### Private Administrative & Operational Routes (Shielded via `X-Admin-Key` / Bearer `ADMIN_API_KEY`)

| Method & Path | Purpose |
| --- | --- |
| `GET /health/deep` | Deep operational health probe: SQLite WAL + table counts, CSV store + available drivers, dummy registry & scanner summary, telemetry & chat-log status (§8) |
| `GET /api/v1/diagnostics/dummies` (`GET /api/v1/dummies`) | Full runtime dummy registry and static codebase dummy scan report (§8) |
| `GET /api/v1/telemetry/status` | Runtime telemetry status, latency percentiles, and privacy audit summary (§9) |
| `POST /api/v1/telemetry/toggle` | Runtime toggle (`{"enabled": true|false, "reason": "..."}`) for telemetry (§9) |
| `GET /api/v1/diagnostics/chat-logs` | Inspect separate PII-redacted chat transcripts isolated from telemetry (§9) |
| `POST /api/v1/chat-logging/toggle` | Independently toggle separate chat logging on/off (§9) |
| `GET /api/v1/fares` | List all fare cards (`Mini`, `Sedan`, `SUV`) |
| `POST /api/v1/fares/quote` | Calculate fare estimate for a vehicle category, distance, optional duration/night surcharge |
| `GET /api/v1/drivers` | List/filter drivers by `vehicle_type`, `status`, and `zone` |
| `GET /api/v1/faq` | List or search FAQs (`?q=...&category=...&limit=...`) |
| `GET /api/v1/bookings` | List bookings filtered by `customer_phone` or `status` |
| `GET /api/v1/bookings/{booking_id}` | Fetch a single booking record |
| `POST /api/v1/bookings` | Create an idempotent booking with atomic driver assignment |
| `POST /api/v1/bookings/{booking_id}/cancel` | Cancel a booking and release the assigned driver |
| `POST /api/v1/bookings/sync-sheets` | Manually sync unsynced bookings to Google Sheets (when enabled) |
| `POST /api/v1/channel/simulated/inbound` | Inject an offline simulated inbound text/interactive message (dummy/simulated mode only) |
| `GET /api/v1/channel/simulated/outbox` | Inspect locally captured outbound replies |
| `POST /api/v1/conversation/turn` | Direct channel-neutral conversation engine endpoint |
| `GET /api/v1/conversation/sessions/{session_id}` | Inspect persisted SQLite session state and turn history |
| `GET /api/v1/diagnostics/events` | Inspect recent `platform_events` and redacted `telemetry_events` |

---

## Troubleshooting (Windows)

- **PowerShell blocks `.ps1` scripts (`running scripts is disabled on this system`)**:
  Run with `powershell -ExecutionPolicy Bypass -File .\scripts\<script>.ps1` or `Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass`.
- **Unexpected port number (e.g., `PORT` inherited from another tool in the shell)**:
  Pass `-Port 8000` to `start_bot.ps1` / `preflight.ps1` or `--port 8000` to `scripts\start_ngrok.py` / `python -m app.preflight`.
- **`[FAIL] boundary_mode` during `preflight.ps1 -Mode live`**:
  Your `.env` still has `CHANNEL_MODE=simulated` or `PLATFORM_BOUNDARY_MODE=dummy` (the safe defaults from `.env.example`). Update both to `whatsapp` and `live` for live runs.
- **Meta webhook verification fails (`403 Forbidden`)**:
  Confirm `WA_VERIFY_TOKEN` in `.env` matches the token typed in Meta App Dashboard -> WhatsApp -> Configuration and that `GET /webhook` is reachable through the active ngrok URL.
- **Meta `POST /webhook` returns `403 Invalid or missing X-Hub-Signature-256 header`**:
  Verify `WA_APP_SECRET` in `.env` matches **Meta App Settings -> Basic -> App Secret** (or leave `WA_APP_SECRET` empty only during temporary local debugging).
- **Meta Graph API returns `401` / error code `190` on outbound replies**:
  Your temporary 24-hour Meta `WA_TOKEN` expired. Refresh `WA_TOKEN` in `.env` (or switch to a System User token) and restart the server.
- **Resetting local test state**:
  Offline scripts (`run_offline_tests.ps1`, `simulate_local.py`, `verify_webhook_offline.py`, `pytest`) run inside isolated temp directories and never touch `data/`. If you manually tested against the live server and want to reset local runtime state, stop the server, delete `data/tek_tranzit_state.db`, and re-seed with `python -m app.data.seed --force`.
