# Night Watch — Real-Time Fraud Rule Engine (RUET CSE Fest 2K27 AI Hackathon)

A real-time, deterministic banking fraud rule engine and event-stream processor built for **Mission 01: Night Watch** (Byte City Bank).

## Architecture Overview

- **Framework:** Python 3.11+ with **FastAPI** and **Uvicorn** (`async`/`await` concurrency).
- **In-Memory Session Ledger:** Per-session `SessionState` isolated in memory, tracking account balances, freeze flags, active compiled rulesets, Dhaka-hour analyst hold quotas, and event histories.
- **Natural-English Rule Compiler:** Compiles spoken English rules following *Rule Language §1.7* conventions into exact condition ASTs (`all`, `any`, `not`, leaf predicates) mapped strictly to the *Keyword Table (§2)*.
- **7-Step Bank Decision Pipeline:** Executes incoming events strictly in order (`Money In` -> `Frozen Check` -> `Balance Check` -> `Feature & Rule Engine` -> `Hold Quota Check` -> `Account Freeze` -> `Ledger Update`).

![System Architecture & Request Workflow](./docs/architecture.png)

## Out-of-Order & Concurrency Handling

- **Per-Session Locking:** Uses `asyncio.Lock` per `session_id` to prevent race conditions during rush-hour concurrent bursts while maintaining complete isolation across simulated nights.
- **Sequence Buffering & Gap Timeout:** Holds early out-of-order events in `OOOBuffer` with a non-blocking `1500ms` (`config.gap_timeout_ms`) timer. Missing events arriving within the window trigger ordered draining; dropped events are skipped after timeout, rejecting late arrivals with `409 STALE_SEQ`.
- **Idempotency:** Tracks canonical JSON payloads per `(session_id, seq)` to replay exact prior responses on duplicate deliveries and return `409 PAYLOAD_MISMATCH` on conflicting retries.

![Out-of-Order & Gap Timeout Sequence](./docs/ooo_sequence.png)

## Project Structure

```text
├── app/
│   ├── __init__.py
│   ├── constants.py     # Event types, enums, built-in facts & 47 keyword features
│   ├── validation.py    # Strict JSON type & schema validation (400 errors)
│   ├── features.py      # Time-window feature computation & AST condition evaluator
│   ├── compiler.py      # Natural-English (§1.7) to AST rule compiler
│   ├── engine.py        # Per-session state, OOO buffer, gap timer & 7-step pipeline
│   └── main.py          # FastAPI routes (GET /health, POST /decide)
├── docs/
│   ├── architecture.png # End-to-end request workflow diagram
│   └── ooo_sequence.png # Out-of-order & gap timeout sequence diagram
├── test_night0.py       # Official Night 0 practice verification suite
├── requirements.txt
└── README.md
```

## API Endpoints

- `GET /health` — Returns `200 OK` with `{"status": "ok"}`.
- `POST /decide` — Validates, orders, compiles/evaluates rules, updates session ledger state, and returns the synchronous JSON decision.

## How to Run

### 1. Clone the Repository
```bash
git clone https://github.com/TSISabit/RUET-CSE-Fest-2k27-Night-Watch.git
cd RUET-CSE-Fest-2k27-Night-Watch
```

### 2. Create & Activate a Virtual Environment
- **Windows (CMD / PowerShell):**
  ```cmd
  python -m venv .venv
  .venv\Scripts\activate
  ```
- **Linux / macOS:**
  ```bash
  python3 -m venv .venv
  source .venv/bin/activate
  ```

### 3. Install Dependencies
```bash
pip install -r requirements.txt
```

### 4. Configure Environment Variables (Optional)
The engine runs fully offline using its built-in deterministic rule compiler. Optionally, create a `.env` file to enable structured LLM fallback:
```env
GEMINI_API_KEY=your_api_key_here
PORT=8000
```

### 5. Start the API Server
```bash
python -m uvicorn app.main:app --host 0.0.0.0 --port 8000
```
The service will be available at `[http://127.0.0.1:8000](http://127.0.0.1:8000)`. Verify health status via:
```bash
curl http://127.0.0.1:8000/health
```

### 6. Run Verification Tests
With the server running in one terminal, open a second terminal (with `.venv` activated) and run the Night 0 test suite:
```bash
python test_night0.py
```

## AI Assistants & Tools Used

Per the competition rules, the following AI coding assistants were used during the design, implementation, and documentation of this project:

- **Gemini:** Hydrogen
- **Claude:** Sonnet 5.5
