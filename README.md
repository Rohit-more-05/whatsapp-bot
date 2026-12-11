# Tek Tranzit WhatsApp Cab Booking Bot

A standalone, Windows-ready **FastAPI + Google Gemini (`google-genai`) + Meta WhatsApp Cloud API (`v25.0`)** cab booking and FAQ assistant for **Tek Tranzit**.

You can run and test every booking, fare quote, FAQ lookup, driver assignment, and cancellation **100% offline** with zero API keys first, then switch to **live WhatsApp + Gemini + ngrok** with a single command.

---

## 1. Prerequisites

- **Windows 10 / 11** with PowerShell
- **Python 3.11+** — check with `python --version` (download from [python.org](https://www.python.org/downloads/) and check **"Add python.exe to PATH"** during install)
- **Git** — check with `git --version`
- **For live WhatsApp mode only**:
  - A free [ngrok](https://ngrok.com/) account & authtoken (`pyngrok` is installed automatically from `requirements.txt`)
  - A [Google AI Studio](https://aistudio.google.com/) `GEMINI_API_KEY`
  - A [Meta for Developers](https://developers.facebook.com/) App with **WhatsApp Cloud API (`v25.0`)** enabled

---

## 2. Clone the Repository

Open PowerShell in the folder where you want to keep the project and run:

```powershell
git clone https://github.com/Rohit-more-05/whatsapp-bot.git
cd whatsapp-bot
```

---

## 3. Create a Virtual Environment & Install Dependencies

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
pip install -r requirements.txt
```

> **PowerShell Execution Policy Note**: If Windows blocks activating `.venv` or running `.ps1` scripts, allow them for the current terminal session:
> ```powershell
> Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass
> ```

---

## 4. Configure `.env`

Copy the blank environment template to `.env`:

```powershell
Copy-Item .env.example .env
```

*(If you skip this step, running `.\scripts\start_bot.ps1` for the first time will automatically create `.env` from `.env.example` and ask you to fill in your keys.)*

Open `.env` in Notepad or VS Code and fill in your credentials when you are ready for live mode:

| Variable | Required for Live | Notes |
| --- | --- | --- |
| `WA_TOKEN` | **Yes** | Meta WhatsApp Cloud API access token (Graph API `v25.0`) |
| `WA_PHONE_NUMBER_ID` | **Yes** | Meta WhatsApp Business Phone Number ID |
| `WA_VERIFY_TOKEN` | **Yes** | Any secret string you choose (must match Meta Webhook setup) |
| `WA_APP_SECRET` | Recommended | Meta App Secret for `X-Hub-Signature-256` webhook signature checks |
| `GEMINI_API_KEY` | **Yes** | Google Gemini API key |
| `GEMINI_MODEL` | No | Defaults to `gemini-2.5-flash` |
| `NGROK_AUTHTOKEN` | **Yes** (with ngrok) | Your ngrok authtoken from the ngrok dashboard |
| `NGROK_DOMAIN` | Optional | Your reserved static ngrok domain (leave blank for a random free URL) |
| `CHANNEL_MODE` | **Yes** | `whatsapp` for live mode (`start_bot.ps1 -Mode offline` overrides this automatically) |
| `PLATFORM_BOUNDARY_MODE` | **Yes** | `live` for live mode (`start_bot.ps1 -Mode offline` overrides this automatically) |
| `ADMIN_API_KEY` | Recommended | Protects `/api/v1/*`, `/health/deep`, and `/docs` via `X-Admin-Key` header |
| `PORT` | No | Defaults to `8000` |
| `GOOGLE_SHEETS_*` | Optional | Disabled by default (`GOOGLE_SHEETS_SYNC_ENABLED=false`) |

> **Security**: Never commit `.env` to Git. `.env` is already listed in `.gitignore`.

---

## 5. Test Locally Offline (No API Keys Needed)

Before connecting WhatsApp or Gemini, you can test the entire bot locally on your PC:

### Option A — Interactive Terminal Chat Simulator

Chat with the bot right in your PowerShell terminal:

```powershell
python scripts/simulate_local.py --interactive
```

### Option B — Start the Local Offline FastAPI Server

```powershell
.\scripts\start_bot.ps1 -Mode offline
```

Once running, open:
- Health check: `http://127.0.0.1:8000/health`
- Interactive API docs: `http://127.0.0.1:8000/docs`

### Option C — Run the Full Automated Offline Verification Suite

Runs preflight checks, the full `pytest` suite, webhook fixture verification, scripted E2E booking simulation, and ngrok dry-run checks:

```powershell
.\scripts\run_offline_tests.ps1
```

---

## 6. Run Live with FastAPI + ngrok + Meta WhatsApp

### Step 1: Run Live Preflight Check (Optional, Secret-Safe)

Verifies your `.env` keys are present (without printing any secret values), checks Python dependencies, CSV data files, SQLite write access, and ngrok availability:

```powershell
.\scripts\preflight.ps1 -Mode live -Port 8000
```

### Step 2: Start FastAPI + ngrok Together

```powershell
.\scripts\start_bot.ps1 -Mode live -Port 8000 -WithNgrok
```

If you have a reserved static ngrok domain (and haven't already set `NGROK_DOMAIN` in `.env`), pass it directly:

```powershell
.\scripts\start_bot.ps1 -Mode live -Port 8000 -WithNgrok -NgrokDomain your-subdomain.ngrok-free.app
```

This opens the ngrok HTTPS tunnel in a second window (via `scripts/start_ngrok.py`) and starts FastAPI (`uvicorn`) on port `8000`. Copy the printed **Meta Callback URL**:

```text
https://<your-ngrok-domain>.ngrok-free.app/webhook
```

*(Prefer two separate terminals? Run `.\scripts\start_bot.ps1 -Mode live -Port 8000` in Terminal 1 and `python scripts/start_ngrok.py --port 8000` in Terminal 2.)*

### Step 3: Connect the Webhook in Meta App Dashboard

1. Open **Meta App Dashboard** -> **WhatsApp** -> **Configuration**.
2. Under **Webhook**, click **Edit**:
   - **Callback URL**: paste `https://<your-ngrok-domain>.ngrok-free.app/webhook`
   - **Verify token**: paste the exact `WA_VERIFY_TOKEN` from your `.env`
3. Click **Verify and Save** (Meta sends `GET /webhook` and expects HTTP `200`).
4. Under **Webhook fields**, click **Manage** and subscribe to **`messages`**.
5. Under **WhatsApp** -> **API Setup**, if your Meta app is in Development mode, add and OTP-verify your test phone number under **To -> Manage phone number list**.

Now send a WhatsApp message to your test business number (for example, *"Quote fares for 20 km"* or *"What is your cancellation policy?"*)!

---

## Project Structure

```text
├── app/                     # FastAPI server, Gemini engine, WhatsApp webhook & sender, CSV/SQLite storage
├── data/                    # Seeded CSV files (fares.csv, drivers.csv, faq.csv, bookings.csv)
├── docs/                    # Acceptance matrix & live checklist
├── scripts/
│   ├── start_bot.ps1        # Main Windows launcher (offline & live + optional ngrok)
│   ├── start_ngrok.py       # Standalone ngrok HTTPS tunnel helper
│   ├── preflight.ps1        # Secret-safe startup preflight checker
│   ├── simulate_local.py    # Offline interactive CLI chat & scripted E2E simulator
│   ├── run_offline_tests.ps1# Full offline test & verification runner
│   └── verify_webhook_offline.py
├── tests/                   # Automated pytest test suite
├── .env.example             # Blank environment template
└── requirements.txt         # Python dependencies
```

---

## Troubleshooting

- **PowerShell blocks `.ps1` scripts**: Run `Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass` or invoke via `powershell -ExecutionPolicy Bypass -File .\scripts\start_bot.ps1 -Mode offline`.
- **Meta webhook verification returns `403`**: Make sure `WA_VERIFY_TOKEN` in `.env` matches what you typed in **Meta App Dashboard**, and that the ngrok tunnel is running.
- **Meta `POST /webhook` returns `403` (signature mismatch)**: Verify `WA_APP_SECRET` in `.env` matches **Meta App Dashboard -> App Settings -> Basic -> App Secret**.
- **Meta Graph API returns `401` (code `190`)**: Meta's temporary test token expires every 24 hours. Generate a fresh token (or a permanent System User token), update `WA_TOKEN` in `.env`, and restart the bot.
- **Free ngrok URL changed after restart**: Update the Callback URL in **Meta App Dashboard -> WhatsApp -> Configuration**, or configure a free static domain in `NGROK_DOMAIN`.
- **Reset local data**: Stop the server, delete `data/tek_tranzit_state.db`, and run `python -m app.data.seed --force`.
