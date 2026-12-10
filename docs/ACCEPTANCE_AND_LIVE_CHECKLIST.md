# Tek Tranzit Bot — Acceptance Checks & Owner Live Dashboard Checklist

This document summarizes the integrated offline verification matrix for **VIB-7** and identifies all live external dashboard checks that still require the project owner.

---

## 1. Integrated Architecture Verification Matrix (Offline)

All components are wired in `app/container.py` and `app/main.py` and verified offline with zero external network calls and without inspecting, logging, or modifying `.env`.

| Acceptance Area | Integrated Components | Automated Offline Verification | Status |
| --- | --- | --- | --- |
| **Webhook Verification (`GET /webhook`)** | `app/main.py` -> `WebhookProcessor.verify_subscription` | Valid token returns `200` + challenge; bad/missing token returns `403`; missing challenge returns `400` (`test_whatsapp_webhook.py`, `test_integrated_e2e.py`, `verify_webhook_offline.py`, `simulate_local.py`) | Verified Offline |
| **Webhook Signature Security (`POST /webhook`)** | `WebhookProcessor.validate_signature` -> `verify_meta_signature` | Valid `X-Hub-Signature-256` accepted; tampered/missing header rejected with `403` when `WA_APP_SECRET` is configured | Verified Offline |
| **Status-Only Receipts** | `parse_meta_webhook_payload` -> `WebhookProcessor.process_payload` | `sent`/`delivered`/`failed` status webhooks emit telemetry only and produce `0` outbound replies (`reason="status_only"`) | Verified Offline |
| **FAQ Grounding (`data/faq.csv`)** | Receiver -> `GeminiBookingFAQEngine` (`FakeGeminiModel`) -> `search_faq` -> `CSVDataStore` -> Graph API v25.0 sender mock | Cancellation policy & airport waiting period answered strictly from `data/faq.csv` | Verified Offline |
| **Fare Quotes (`data/fares.csv`)** | Receiver -> `quote_fares` -> `CSVDataStore` -> interactive quick-reply buttons | Mini, Sedan, and SUV INR estimates computed accurately (including minimum fare & night surcharge) and sent with interactive vehicle buttons | Verified Offline |
| **Unavailable Drivers Handling** | `check_driver_availability` / `create_booking` -> `NoAvailableDriverError` | Exhausting SUV or Sedan drivers blocks booking creation, returns zero bookings, and offers available alternative vehicle categories | Verified Offline |
| **Explicit Confirmation & Single Persistence** | `update_trip_details` -> `confirm_and_create_booking` -> `CSVDataStore.create_booking` + `SQLiteStateStore` + `SheetsSyncService` + `WhatsAppCloudAPISender` | Refuses premature booking before explicit confirmation; on `confirm_booking`, persists 1 row to `bookings.csv`, assigns driver in `drivers.csv`, syncs optional Sheets double, and dispatches Graph API `v25.0` confirmation card | Verified Offline |
| **Duplicate Delivery & Retry Idempotency** | `SQLiteStateStore.mark_message_processed` + `booking_idempotency` | (1) Replaying exact `message_id` returns `reason="duplicate_only"`, `replies_sent=0`, `0` extra Graph calls; (2) Repeat confirmation intent on a new `message_id` deduplicates via `booking_idempotency`; (3) Dedup + bookings + conversation memory persist across full app restart | Verified Offline |
| **Cancellation & Driver Release** | `cancel_booking` -> `CSVDataStore.cancel_booking` | Marks booking `cancelled` and releases assigned driver back to `available` | Verified Offline |
| **Secret Safety & Phone Masking** | `Settings.redacted_summary`, `TelemetryRecorder`, `app/preflight.py`, `app/tunnel.py` | Verified zero secret leakage in `/health`, `/ready`, `/health/deep`, preflight output, ngrok dry-run/active plans, and SQLite telemetry; phone numbers masked to last 4 digits | Verified Offline |
| **Authenticated Integration Events & Idempotent Thank-You (§7.8)** | `POST /integration/events` -> `verify_integration_request` -> `IntegrationEventService` -> `SQLiteStateStore` (`integration_events`, `thank_you_deliveries`) | Fail-closed auth (`INTEGRATION_API_KEY` + `X-Integration-Signature` HMAC-SHA256); `booking.completed` completes ride, releases driver, sends 1 thank-you message (SimulatedChannel & mock Graph API v25.0); replay of `event_id` or repeat `booking_id` deduplicates across restarts (`test_integration_events.py`) | Verified Offline |
| **Public Web Chat Identity Restrictions & Rate Limits (§7.9)** | `POST /chat` -> `WebChatRequest` -> `SlidingWindowRateLimiter` -> `WebChatService` -> `TekTranzitToolbox` | Allows FAQ, fares, availability; rejects spoofed `channel`/`customer_id`/`customer_phone`/`identity_verified`/non-web `session_id` with `403`; blocks unverified booking confirm/status/cancel even against prompt injection; enforces per-session and per-IP `429` + `Retry-After` (`test_web_chat_and_shielding.py`) | Verified Offline |
| **Private Admin Route Shielding** | `telemetry_and_security_middleware` -> `verify_admin_request` | Preserves `/health`, `/ready`, `/webhook`, `/chat`, and `/integration/events`; shields `/api/v1/*`, `/health/deep`, `/docs`, `/openapi.json` via `X-Admin-Key` / Bearer `ADMIN_API_KEY` and blocks proxied/ngrok admin access (`test_web_chat_and_shielding.py`) | Verified Offline |
| **Dummy Registry, Codebase Scanner & Deep Health (§8)** | `DummyRegistry`, `scan_dummy_components`, `GET /health/deep`, `GET /api/v1/diagnostics/dummies` | Tracks all 5 external boundaries, verifies `0` unregistered dummies and `0` live violations in clean repo, detects synthetic unregistered stubs/markers/violations, reports full SQLite WAL + CSV + subsystem deep health (`test_dummy_registry_scanner_health_telemetry.py`) | Verified Offline |
| **Telemetry Toggle/Runner & Separate Chat Logging (§9)** | `TelemetryRecorder.set_enabled`, `app/telemetry_runner.py`, `scripts/run_telemetry.py`, `ChatLogger` (`chat_logs` + JSONL) | Runtime telemetry toggle drops events while disabled without stopping separate PII-redacted chat logging (and vice versa); runner summarizes latencies, audits privacy, exports JSONL, and passes `--verify-toggle` (`test_dummy_registry_scanner_health_telemetry.py`) | Verified Offline |
| **Windows Preflight & ngrok Helper** | `app/preflight.py`, `app/tunnel.py`, `scripts/preflight.ps1`, `scripts/start_ngrok.py`, `scripts/start_bot.ps1` | Offline preflight passes (including dummy scanner), live preflight validates missing vs present creds and security warnings without leaking secrets, ngrok dry-run & fake-provider lifecycle verified | Verified Offline |

---

## 2. Exact Run Instructions for Review (Windows PowerShell)

Run from `D:\Paperclip-Workspace\projects\tek-tranzit-bot`:

### Full One-Command Offline Acceptance Suite

```powershell
powershell -ExecutionPolicy Bypass -File .\scripts\run_offline_tests.ps1
```

### Individual Verification Commands

```powershell
# 1. Offline startup preflight (never reads .env)
powershell -ExecutionPolicy Bypass -File .\scripts\preflight.ps1 -Mode offline -NoEnvFile -SkipPortCheck -Port 8000

# 2. Full pytest test suite
python -m pytest -v

# 3. Webhook & Graph API v25.0 fixture verifier
python scripts\verify_webhook_offline.py

# 4. Full-stack scripted E2E offline simulation
python scripts\simulate_local.py --scripted

# 5. Dummy registry & codebase scanner check (§8)
python -m app.boundaries.scanner --mode dummy --json

# 6. Telemetry toggle & separate chat logging runner verification (§9)
python scripts\run_telemetry.py --verify-toggle

# 7. ngrok startup dry-run plan (never reads .env, opens no tunnel)
python scripts\start_ngrok.py --dry-run --no-env-file --port 8000

# 8. Static lint check
ruff check app scripts tests
```

### Local Interactive & Server Smoke Runs

```powershell
# Interactive offline CLI chat REPL
python scripts\simulate_local.py --interactive

# Local FastAPI server in offline simulated mode
powershell -ExecutionPolicy Bypass -File .\scripts\start_bot.ps1 -Mode offline -Port 8000
```

### Live Mode Startup (Owner Environment with Populated `.env`)

```powershell
# 1. Secret-safe live preflight
powershell -ExecutionPolicy Bypass -File .\scripts\preflight.ps1 -Mode live -Port 8000

# 2. Start FastAPI + ngrok tunnel
powershell -ExecutionPolicy Bypass -File .\scripts\start_bot.ps1 -Mode live -Port 8000 -WithNgrok
```

---

## 3. Live Dashboard & External Checks Still Requiring the Owner

The following checks cannot be executed offline and require the project owner's live credentials, dashboards, and WhatsApp handset:

1. **Meta App Dashboard — Webhook Callback & Subscription**
   - Open **Meta App Dashboard -> WhatsApp -> Configuration**.
   - Enter the live ngrok HTTPS Callback URL (`https://<domain>.ngrok-free.app/webhook`) and your `WA_VERIFY_TOKEN`, then click **Verify and Save**.
   - Subscribe to the **`messages`** webhook field.
2. **Meta App Dashboard — App Secret Alignment**
   - Verify `WA_APP_SECRET` in local `.env` matches **App Settings -> Basic -> App Secret** so `X-Hub-Signature-256` validation succeeds on live Meta webhook deliveries.
3. **Meta App Dashboard — API Token, Phone Number ID & Test Recipient Allow-List**
   - Verify `WA_PHONE_NUMBER_ID` and a non-expired `WA_TOKEN` (permanent System User token recommended over 24-hour temporary token).
   - In Meta Development mode, verify test customer phone numbers are added to the allowed recipient list under **WhatsApp -> API Setup**.
4. **Live ngrok Account & Tunnel Stability**
   - Verify `NGROK_AUTHTOKEN` opens an HTTPS tunnel cleanly on Windows.
   - Re-update the Meta Callback URL after restarts if using a free ephemeral ngrok domain (or configure a reserved ngrok domain).
5. **Live Gemini API Access & Quota**
   - Confirm `GEMINI_API_KEY` has active quota for `GEMINI_MODEL=gemini-2.5-flash` via a real inbound message and inspect `GET /api/v1/diagnostics/events`.
6. **Live WhatsApp Handset End-to-End Smoke Test**
   - Send real WhatsApp messages covering FAQ, fare quote, unavailable category (optional), booking confirmation, and cancellation; confirm interactive buttons render properly, `data/bookings.csv` & `data/drivers.csv` update once, and delivery status webhooks do not cause duplicate replies.
7. **Optional Google Sheets Live Sync (if enabled)**
   - Only if switching `GOOGLE_SHEETS_SYNC_ENABLED=true`: share the spreadsheet with the service account email, verify `GOOGLE_SHEETS_CREDENTIALS_FILE` and `GOOGLE_SHEETS_SPREADSHEET_ID`, re-run `.\scripts\preflight.ps1 -Mode live`, and verify rows append via `POST /api/v1/bookings/sync-sheets`.
