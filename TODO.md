# Backlog

Open-only backlog. Each entry is `- [ ]` with **Effort / Impact / Suspects**. Delete the line when done (git history is the record); never mark `[x]` or add completed-entry narration.

## Open

- [ ] **Stall/work-order pricing surface** — Add a read path for player signboard work-order pricing (no store surface exists: no `work_order` table/ingest/parser; the only work-order data is the CDN NPC turn-in payout read path in `_work_order_lines` over `WorkOrderCurrency` rewards). Stall pricing covers only the player's own stall ledger (`stall_events`); extend pricing to cover player work orders once a real source exists. **Effort:** L **Impact:** medium (answers "what should I price/post this for?" end to end) — Suspects: `src/pgrag/agentic/glogger.py`, `src/pgrag/agentic/store.py`, `src/pgrag/agentic/tools.py`, `src/pgrag/agentic/loop.py`, `scripts/`, `tests/test_glogger_ingest.py`, `tests/test_agentic_tools.py`

- [ ] **Ingredient-name routing for multi-item recipe pricing questions** — Fix multi-item pricing questions that resolve item codes but never open per-recipe docs, so answers quote ingredient names instead of raw codes. v26 recipe docs carry `Item codes (ingredients: …; results: …)` but family-level corpus hits win over per-recipe docs; prompt guidance was tried and reverted. **Effort:** M **Impact:** medium (better pricing answers without manual code lookups) — Suspects: `src/pgrag/agentic/tools.py`, `src/pgrag/agentic/loop.py`, `src/pgrag/documents/builder.py`, `tests/test_agentic_tools.py`, `tests/test_agentic_loop.py`, `docs/TEST_CONTRACTS.md`

- [ ] **Package agentic chat as a glogger tab** — Package the agentic chat so it can ship as a custom glogger tab with first-class access to glogger's data instead of a separate chat window. **Effort:** L **Impact:** medium (lower-friction in-game use) — Suspects: `scripts/rag_chat.py`, `src/pgrag/agentic/`, glogger UI/build integration (external)
