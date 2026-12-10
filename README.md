# Night Watch — Real-Time Fraud Rule Engine (RUET CSE Fest 2K27 AI Hackathon)

A real-time, deterministic banking fraud rule engine and event-stream processor built for **Mission 01: Night Watch** (Byte City Bank).

## Architecture Overview

- **Framework:** Python 3.11+ with **FastAPI** and **Uvicorn** (`async`/`await` concurrency).
- **Out-of-Order & Gap Handling:** Per-session `asyncio.Lock` with sequence buffering (`next_expected_seq`) and a non-blocking `1500ms` (`config.gap_timeout_ms`) timer to handle delayed, out-of-order, or dropped events without stalling concurrent sessions.
- **Idempotency & Concurrency:** Canonical JSON payload tracking per `(session_id, seq)` ensures exact replay responses for duplicate deliveries, `409 PAYLOAD_MISMATCH` on conflicting retries, and `409 STALE_SEQ` for late arrivals after gap expiration.
- **Hybrid Natural-English Rule Compiler:**
  - **Deterministic Grammar Parser:** Compiles spoken English rules following *Rule Language §1.7* conventions into exact condition ASTs (`all`, `any`, `not`, leaf predicates) mapped strictly to the *Keyword Table (§2)*.
  - **Structured LLM Fallback:** Optionally uses `gemini-2.5-flash` (with `thinkingBudget=0` and strict AST schema validation) when `GEMINI_API_KEY` is configured.
- **Bank Mechanics & Ledger Pipeline:** Implements the 7-step decision pipeline (`MONEY_IN` -> `ACCOUNT_FROZEN` -> `INSUFFICIENT_FUNDS` -> `RULE_ENGINE` -> `HOLD_CAPACITY` -> `FREEZE` -> `LEDGER_APPLY`), Dhaka-hour hold quotas, analyst verdicts (`FRAUD`/`LEGIT`), and internal transfer settlements.

## API Endpoints

- `GET /health` — Returns `200 OK` with `{"status": "ok"}`.
- `POST /decide` — Validates, orders, compiles/evaluates rules, updates session ledger state, and returns the synchronous JSON decision.

## Local Setup & Testing

```bash
python -m venv .venv
source .venv/bin/activate  # On Windows: .venv\Scripts\activate
pip install -r requirements.txt
uvicorn app.main:app --host 0.0.0.0 --port 8000