---
name: stall-pricing
description: Price suggestions for the player's own stall stock. Use when asked to price, reprice, or evaluate current stall listings.
---

# stall-pricing — suggest updated prices for current stall stock

Ground rule: **the store is the oracle, never the live glogger DB.**
`player_state section=stall_inventory` over `data/sqlite_gorgon.db` is the
single definition of CURRENTLY LISTED. Never open the live glogger DB
directly (binary dumps, repeated reads); if the user just played, run
`mise sync-glogger` first (seconds — glogger tables only, no corpus rebuild),
then read the store.

## Procedure

**Shortcut (deterministic, no LLM):** `mise stall-price` (alias `sp`) pulls
glogger + session logs (when configured), syncs the store, then prints
inventory + per-item comps as a Markdown report. Use it when you want the
facts in one command; apply pricing judgment over the report.

Manual/agent path:

1. **Sync when stale.** Just played (or the user says so): `mise
   sync-glogger`. Full rebuilds (`mise sql-store`) are for builder/loop/doc
   changes, never for pricing.
2. **List current stock.** One call, no filters first:
   `player_state section=stall_inventory` (via `execute_tool` or `mise
   chat`). This replays glogger's Inventory-tab semantics from the store:
   `stall_inventory_baseline` rows seed tiers per (owner, item), ledger events
   at-or-before the baseline drop, later events replay in `(event_at ASC, id
   ASC)` order (added / visible|configured / bought / removed / hid_item;
   hid_item evicts, a visible/configured with no tiers seeds stock — priced
   as the ask, unpriced as UNPRICED).
   The 100-day window filters history, never post-baseline events or bought
   rows. Items with remaining qty > 0 list as `qty@price` tiers (priceless
   remainder as UNPRICED); the rest is OUT.
3. **Comps per listed item.** For each in-stock item, one
   `player_state section=stall query=<item>` (or batched `sql_query` over
   `stall_events`) for:
   - own realized sales (`bought`: per-unit price, buyer, date — never average),
   - own asking history (`visible`/`configured`),
   - CDN base value (`items.value` — the vendor floor),
   - `source:` lines (where the item comes from / is spent),
   - work-order turn-in value (payout ÷ required count), when present,
   - chat mentions when present — dated asks from other players, never own sales.
   Manual call shape: `execute_tool("data/sqlite_gorgon.db", "player_state", {"section":"stall","query":"<item>"})`.
4. **Suggest.** Per item: HOLD, RAISE, or CUT with the comp behind it.
   Pricing layers, in order: own realized sale > own ask history > chat/other-player ask > base value.
   Work-order turn-in value is a **seller opportunity cost**, not a buy-side floor:
   buyers won't pay WO-per-unit to fulfill that WO at a loss. Market above WO = fine.
   Market below WO = sell-vs-turn-in tradeoff (state it: list lower for liquidity, or turn in / hold).
   Never raise a proven market price up to WO. Name seasonal/low-confidence calls (remnants, holiday/event) as volatile.

## Traps

- The pg-rag fold and glogger's tab disagree when the store is stale or the
  ingest diverges — sync first, then trust the store.
- `stall_events` holds the player's OWN ledger only; there is no other-stall
  signal in the store (glogger's `stall_price_observations` was dropped with
  its OCR capture surface) — chat mentions are the only other-player prices.
- `stall` query matches loosely; use only result lines whose item name exactly
  matches the target (sold/ask/base-value/chat). Ignore mixed-in items
  (e.g. Corn↔Unicorn Milk/Cheese, Magic Sand↔Antimagic Sand).
- Zero 7-day sales on an item is not a cut signal by itself; most of the
  stall was already repriced on 2026-11-09 — cutting again prices against no signal.
- Restocks (sold-out items with proven prices) are a separate list from reprices.
- Ad-hoc chat price scans: prefer store extractor
  `from pgrag.agentic.tools import _chat_price_lines, _connect` over raw
  `LIKE '%fat%'` SQL (noise: FATALITY/JSON/system rows).
