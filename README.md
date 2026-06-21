# Mykare Voice AI Front Desk — Backend (Agent)

A real-time **voice AI front-desk agent for a healthcare clinic**, built with
[LiveKit Agents](https://docs.livekit.io/agents/). The agent listens, understands
intent, speaks back with a natural voice and a lip-synced talking avatar, and calls
tools to **book and manage appointments** in a database — then produces a call summary.

This is the **backend**. The web frontend lives in a separate project (see
[Frontend](#frontend)).

---

## What it does

- 🎤 **Listens** to the caller (speech-to-text)
- 🧠 **Understands intent** and keeps conversation context
- 🗣️ **Replies in a natural voice** (text-to-speech)
- 👤 **Shows a talking avatar** synced to the voice (optional, via Tavus)
- 📅 **Books & manages appointments** through tool calls, backed by SQLite
- 📝 **Summarizes the call** at the end (recap, appointments, preferences, timestamp)
- 📊 **Logs latency & token usage** per turn (cost basis)

### Tools the agent can call

| Tool | Purpose |
|------|---------|
| `identify_user` | Identify the caller by phone number (their unique ID) |
| `fetch_slots` | Return available appointment times for a day |
| `book_appointment` | Save a booking (prevents double-booking) |
| `retrieve_appointments` | List the caller's upcoming appointments |
| `cancel_appointment` | Cancel an appointment |
| `modify_appointment` | Move an appointment to a new slot |
| `end_conversation` | End the call and generate the summary |

---

## Architecture

```
Browser (frontend) ──audio/video──► LiveKit Cloud (room) ──audio──► THIS AGENT (Python)
                                                                      │
                                          STT → LLM → TTS  ───────────┤
                                                  │                   │
                                                  ▼ tool calls        ▼ data messages
                                            SQLite (appointments.db)  tool_event / summary → frontend UI
                                                  │
                                          Tavus avatar (optional) ──► lip-synced video
```

The backend and frontend never call each other directly — they communicate through
the LiveKit room (audio/video + data messages).

## Tech stack

| Layer | Choice |
|-------|--------|
| Voice runtime | LiveKit Agents |
| STT | Deepgram `nova-3` (via LiveKit Inference) |
| LLM | OpenAI `gpt-4.1-mini` (via LiveKit Inference) |
| TTS | Cartesia `sonic-3` (via LiveKit Inference) |
| Turn detection | LiveKit turn detector |
| Avatar | Tavus (optional) |
| Database | SQLite |
| Package manager | `uv` |

> **Note:** STT/LLM/TTS all run through **LiveKit Inference**, so you only need a
> LiveKit Cloud account — no separate Deepgram/OpenAI/Cartesia keys.

---

## Prerequisites

- **Python** 3.10–3.14
- **[uv](https://docs.astral.sh/uv/)** — `curl -LsSf https://astral.sh/uv/install.sh | sh`
- A free **[LiveKit Cloud](https://cloud.livekit.io/)** account
- *(Optional)* A free **[Tavus](https://platform.tavus.io)** account for the avatar

## Setup

```bash
# 1. Install dependencies
uv sync

# 2. Configure environment
cp .env.example .env.local
# then fill in the values (see below)

# 3. Download model files (turn detector, etc.)
uv run python -m livekit.agents download-files
```

### Environment variables (`.env.local`)

```ini
# Required — from your LiveKit Cloud project
LIVEKIT_URL=wss://<your-project>.livekit.cloud
LIVEKIT_API_KEY=...
LIVEKIT_API_SECRET=...

# Optional — talking avatar (leave blank to run audio-only)
TAVUS_API_KEY=...
TAVUS_REPLICA_ID=r...
TAVUS_PERSONA_ID=p...
```

Tip: load the LiveKit values automatically with the
[LiveKit CLI](https://docs.livekit.io/intro/basics/cli/):
`lk app env --write --destination .env.local`

#### Setting up the Tavus avatar (optional)

1. Sign up at [platform.tavus.io](https://platform.tavus.io) and copy your API key.
2. Pick a replica (face) from the dashboard and copy its `replica_id`.
3. Create a persona in LiveKit-compatible mode:
   ```bash
   curl --request POST --url https://tavusapi.com/v2/personas \
     -H "Content-Type: application/json" -H "x-api-key: YOUR_KEY" \
     -d '{"layers":{"transport":{"transport_type":"livekit"}},"persona_name":"Front Desk","pipeline_mode":"echo"}'
   ```
4. Put `TAVUS_API_KEY`, `TAVUS_REPLICA_ID`, and the returned `persona_id` in `.env.local`.

## Running

```bash
# Talk to the agent directly in your terminal
uv run python src/agent.py console

# Run for use with the web frontend
uv run python src/agent.py dev

# Production mode
uv run python src/agent.py start
```

## Tests

```bash
uv run pytest
```

Covers the database logic (booking, double-booking prevention, cancel, modify) and
the agent's behavior (greeting, identifying callers, deferring medical advice).

## Inspecting the database

The database is a single SQLite file, `appointments.db`, created automatically on
first run. View it as tables:

```bash
uv run python view_db.py
```

Or open it in a GUI such as
[DB Browser for SQLite](https://sqlitebrowser.org/) (`brew install --cask db-browser-for-sqlite`).

---

## Project structure

```
my-agent/
├── src/
│   ├── agent.py     # The voice agent: prompt, 7 tools, summary, avatar, metrics
│   └── db.py        # SQLite data layer (schema, booking logic)
├── tests/
│   ├── test_agent.py  # Agent behavior evals
│   └── test_db.py     # Database unit tests
├── view_db.py       # Print the database as tables
├── Dockerfile       # Production container (entrypoint: src/agent.py)
├── pyproject.toml
└── .env.local       # Secrets (gitignored)
```

## Deployment

The included `Dockerfile` is ready for
[LiveKit Cloud deployment](https://docs.livekit.io/deploy/agents/). Add
`LIVEKIT_*` and `TAVUS_*` as deployment secrets.

## Frontend

The web UI (call screen, live tool-call indicators, avatar video, call summary)
is a separate Next.js project. See its own README for setup.

## License

MIT
