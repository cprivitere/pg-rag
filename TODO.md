# Backlog

Open-only backlog. Each entry is `- [ ]` with **Effort / Impact / Suspects**. Delete the line when done (git history is the record); never mark `[x]` or add completed-entry narration.

## Open

- [ ] **Stall/work-order pricing surface** — Add a read path for player signboard work-order pricing (no store surface exists: no `work_order` table/ingest/parser; the only work-order data is the CDN NPC turn-in payout read path in `_work_order_lines` over `WorkOrderCurrency` rewards). Stall pricing covers only the player's own stall ledger (`stall_events`); extend pricing to cover player work orders once a real source exists. **Effort:** L **Impact:** medium (answers "what should I price/post this for?" end to end) — Suspects: `src/pgrag/agentic/glogger.py`, `src/pgrag/agentic/store.py`, `src/pgrag/agentic/tools.py`, `src/pgrag/agentic/loop.py`, `scripts/`, `tests/test_glogger_ingest.py`, `tests/test_agentic_tools.py`

- [ ] **Package agentic chat as a glogger tab** — Package the agentic chat so it can ship as a custom glogger tab with first-class access to glogger's data instead of a separate chat window. **Effort:** L **Impact:** medium (lower-friction in-game use) — Suspects: `scripts/rag_chat.py`, `src/pgrag/agentic/`, glogger UI/build integration (external)

- [ ] **Coerce non-string agentic tool args to error strings** — every tool parses fields with `(args.get("field") or "").strip()`, so a non-string model-supplied value (e.g. `{"query": 123}`) raises `AttributeError` out of `execute_tool`, breaking the "tool errors are strings" contract. Coerce or reject non-string args before `.strip()`. **Effort:** S **Impact:** low (defensive; model JSON types) — Suspects: `src/pgrag/agentic/tools.py`, `tests/test_agentic_tools.py`
