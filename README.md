# Night Watch — Real-Time Fraud Rule Engine (RUET CSE Fest 2K27 AI Hackathon)

A real-time, deterministic banking fraud rule engine and event-stream processor built for **Mission 01: Night Watch** (Byte City Bank).

## Architecture Overview

- **Framework:** Python 3.11+ with **FastAPI** and **Uvicorn** (`async`/`await` concurrency).
- **In-Memory Session Ledger:** Per-session `SessionState` isolated in memory, tracking account balances, freeze flags, active compiled rulesets, Dhaka-hour analyst hold quotas, and event histories.
- **Natural-English Rule Compiler:** Compiles spoken English rules following *Rule Language §1.7* conventions into exact condition ASTs (`all`, `any`, `not`, leaf predicates) mapped strictly to the *Keyword Table (§2)*.
- **7-Step Bank Decision Pipeline:** Executes incoming events strictly in order (`Money In` $\rightarrow$ `Frozen Check` $\rightarrow$ `Balance Check` $\rightarrow$ `Feature & Rule Engine` $\rightarrow$ `Hold Quota Check` $\rightarrow$ `Account Freeze` $\rightarrow$ `Ledger Update`).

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