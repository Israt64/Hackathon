# Night Watch - real-time rule engine (Byte City AI Hackathon, Mission 01)

* `app.py` - FastAPI service: `GET /health`, `POST /decide`; per-night sequencer (reorders, waits for gaps up to
  `gap_timeout_ms`, gives up missing seqs, answers duplicates with the stored response, 409 STALE_SEQ / PAYLOAD_MISMATCH).
* `engine.py` - validation, bank pipeline (credit, freeze, funds, rules, hold capacity, freeze action), holds and analyst
  verdicts, built-in facts and all `f.*` features.
* `compiler.py` - spoken rule text -> exact rule (conditions, outcome, stop). Unknown subjects become a missing fact.
* `llm_fallback.py` - optional: set `ANTHROPIC_API_KEY` and unparsed texts are compiled by Claude (validated, cached).

Run locally: `pip install -r requirements.txt && uvicorn app:app --port 8000`
Test: `python test_night0.py` (replays Night 0 incl. the out-of-order wave), `python test_extra.py`.
IMPORTANT: run with ONE worker (state is in memory).
