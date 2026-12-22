# PhysAI — Physician Assistant Bot

A local, private AI scribe for physicians. Records patient consultations, transcribes speech with Whisper, and generates structured SOAP notes using a locally-running LLM (Ollama). **No data ever leaves your machine.**

---

## Features

- 🎙️ **Live transcription** via faster-whisper (runs on CPU, no GPU needed)
- 🧠 **SOAP note generation** via Ollama (llama3.2:3b — 2 GB model, fully offline)
- 🔒 **Anti-hallucination rules** — virtual/phone visits explicitly flagged, no invented physical exam findings
- 📋 **Note templates** — Standard, Mental Health, Neurology, Pediatric, Urgent Care
- 📱 **Mobile-friendly** — accessible from your phone on the same WiFi network
- 🏥 **OSCAR Pro integration** — review and edit the encounter note plus supported Social History, Medical History, Ongoing Concerns, and Reminders drafts before explicitly saving selected entries (optional)
- 💰 **Billing assist** — age-banded BC telehealth items; visits default to five minutes, with prolonged counselling billed for 20 minutes after 20 minutes elapsed or clinician confirmation; XLSX export moves overlapping rows to the next open slot
- 🧪 **Results inbox** — reads every new lab and document under your name in OSCAR (scanned documents via on-device OCR), proposes which need follow-up with a one-line plan and the patient's phone numbers, and acknowledges only the results you tick. Critical/STAT, unreadable, unlinked and name-mismatched results always stay in follow-up. "Start call note" loads the patient and result into the scribe for a speakerphone call
- 📠 **Prescription fax** — after the Rx is drafted and signed in OSCAR's review window, "Fax now" presses OSCAR's own Fax button
- 📊 **Billing export** — append each encounter to the workbook for its service date, creating a dated workbook when needed
- ✏️ **Workbook editor** — review and edit the current billing export and archived `.xlsx` workbooks in-app

---

## Quick Start

### macOS / Linux

```bash
git clone https://github.com/YOUR_USERNAME/physai.git
cd physai
bash setup.sh       # one-time setup (installs Ollama, pulls model, creates venv)
bash start.sh       # start the server
# Open http://localhost:5001
```

### macOS / Tailscale HTTPS

If you want browser mic access from another computer, run this one time on the Mac:

```bash
bash setup-remote.sh
```

After that, start the app normally with:

```bash
bash start.sh
```

Open the HTTPS URL printed by the app, which will look like:

```text
https://festivalls-mac-studio.tail7ccaf7.ts.net:5001
```

### Windows

```bat
git clone https://github.com/YOUR_USERNAME/physai.git
cd physai
setup.bat           :: one-time setup
start.bat           :: start the server
:: Open http://localhost:5001
```

---

## Requirements

| Dependency | Notes |
|---|---|
| Python 3.10+ | 3.14 supported |
| [Ollama](https://ollama.com/download) | Local LLM engine |
| ffmpeg | Audio processing (`brew install ffmpeg` / `winget install ffmpeg`) |
| ~3 GB disk | For model weights (auto-downloaded on first run) |
| ~1 GB RAM | llama3.2:3b minimum; 5 GB for llama3.1:8b |

> **Apple Silicon (M1/M2/M3/M4):** Ollama uses Metal GPU automatically → much faster generation than CPU-only Windows.

---

## Configuration

```bash
cp .env.example .env
# Edit .env with your OSCAR URL, credentials, and doctor billing number
```

All settings have working defaults — the app runs without a `.env` file.

Key options in `.env`:

```env
OLLAMA_MODEL=llama3.2:3b      # or llama3.1:8b if you have ≥5 GB RAM
WHISPER_MODEL=medium.en        # tiny.en → large-v3 (tradeoff: speed vs accuracy)
PORT=5001
```

### OSCAR note workflow

The OSCAR button opens a review dialog before any chart changes. The encounter
note is taken from the clinician-edited SOAP text. Longitudinal drafts are
populated only from explicit corresponding note content (for example, `PMHx:`
and `SHx:`); current concerns and follow-up reminders are included only when
explicitly identified. Unsupported sections stay blank. Review/edit the text
and select only the entries to save. The app matches the selected OSCAR patient
by name and date of birth, and also by health number when one is supplied,
before opening the chart. Each longitudinal entry is a separate OSCAR save
action. If OSCAR stops partway through, the result reports completed entries
and warns when the in-progress save may need manual verification before retrying.
The status bar reports each automation stage. If the app-owned browser is still
running but has no tabs, the next attempt recovers that idle browser before
connecting Selenium.

On macOS, the browser setup checks both system-wide and user-level Brave
installations, matches ChromeDriver to Brave's installed major version, and
sets the driver executable permission when needed. If driver matching still
fails, set `BRAVE_VERSION` to the version shown in **Brave > About Brave** and
restart the app. If OSCAR's debug port is already open, the app reuses it only
when it verifies the listener has this app's dedicated browser profile; it
won't terminate a browser owned by another automation.

---

## Speed Guide

| Hardware | Tokens/sec | Note generation time |
|---|---|---|
| CPU only (Windows/Mac Intel) | 5–15 t/s | ~60–90 seconds |
| Apple M1/M2/M3 (Metal) | 30–60 t/s | ~15–25 seconds |
| NVIDIA RTX 3060+ (CUDA) | 60–120 t/s | ~8–15 seconds |

---

## Do I need to copy the model when switching machines?

**No.** Ollama models are not tied to any machine. On each new machine:

1. Install Ollama from https://ollama.com/download
2. Run `ollama pull llama3.2:3b` — it downloads fresh (~2 GB)

Alternatively, if you want to avoid re-downloading, the model weights are stored at:
- **macOS/Linux:** `~/.ollama/models/`
- **Windows:** `%USERPROFILE%\.ollama\models\`

You can copy that folder between machines and Ollama will use the cached weights.

---

## Privacy

- All audio and transcriptions are processed **100% locally**
- `sessions/audio/` is in `.gitignore` — patient recordings are never committed
- OSCAR credentials are in `.env` — never committed
- No telemetry, no cloud API calls

---

## Project Structure

```
physai/
├── main.py               Flask server + all routes
├── config.py             Config loaded from .env
├── note_templates.json   Built-in + custom SOAP templates
├── llm/
│   ├── soap_generator.py Ollama API client + streaming + parser
│   └── prompts.py        System prompt + anti-hallucination rules
├── transcription/
│   └── stt.py            faster-whisper transcriber
├── emr/
│   └── oscar.py          OSCAR Pro browser automation
├── billing/
│   └── __init__.py       Billing code logic
├── static/
│   ├── css/style.css
│   └── js/app.js
├── templates/
│   └── index.html
├── setup.bat / setup.sh  First-time setup
└── start.bat / start.sh  Start the server
```
