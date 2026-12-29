# Repository Guidelines

Oh My Pi agent guide for **pg-rag** — the unified repo for the Project
Gorgon knowledge base: corpus build (typed documents into the store's `documents` + `documents_fts`), the
agentic SQLite store, and the single retrieval path — the agentic tool loop —
in one place. The corpus-chat **mirror notebook was deleted** with
the dense-RAG cutover, and the molab-hosted tool-loop notebook
(`notebooks/molab-agentic/`) was retired after it — the product is the local
agentic method.

## Session startup & close

- **Startup.** Fresh session: `git status --porcelain`, `git log --oneline -5`,
  top of `TODO.md`, `data/golden/FLAKY.txt`, `mise status`. State what is
  dirty/pending before asking what is next.
- **Close.** Default close is gates green → commit → push: a bare "commit"
  means no push. Review markers (`review-last`, `review-pass*`) are local
  bookkeeping and are never pushed; only `v*` tags push.
- **Merge.** Merging is a fresh user instruction, never inherited from a handoff or prior session's plan. Sole agent-workflow exception: a non-draft PR targeting `main` (`*.md` files only, head branch in this repo) is squash-merged by `.github/workflows/docs-automerge.yml` once the `CI` workflow succeeds. All other PRs stop for the user.

---

## Project Overview

Two sources feed a searchable, fact-grounded knowledge base:

- **CDN**: structured `data/cdn/*.json` tables (items, recipes, abilities,
  skills, quests, npcs, areas, effects).
- **Wiki**: raw `data/wiki/*.txt` page dumps (hashed filenames, titles via
  `data/wiki/.meta.json`).

Two sources plus live play history feed one SQLite store
(`data/sqlite_gorgon.db`): structured CDN tables, raw wiki dumps, the
generated corpus (`documents` + `documents_fts`, stamped per-row with
`DOCUMENTS_VERSION`), and session/glogger history. **All retrieval is the
agentic tool loop** (`pgrag.agentic.loop.run_loop`,
`src/pgrag/agentic/loop.py`) driving six tools over that store. Ships a CLI
(`pgrag`), the Gradio chat, agentic CLI chat, curation tooling, and the
golden eval.

## Architecture & Data Flow

```text
cdn/*.json ─┐
            ├─ loaders → GameDatabase(tables + wiki) ─┐
wiki/*.txt ─┘                                          ├─ documents/ (builder + wiki_builder + skill_profiles + summaries)
data/wiki/curated/*.txt ──────────────────────────────┘
                        │  store._ingest_documents() → documents + documents_fts
                        │           (per-row DOCUMENTS_VERSION stamp)
                        ▼
      scripts/build_sqlstore.py → data/sqlite_gorgon.db  (CDN + wiki + generated corpus + live session + glogger)

Question → agentic.loop.run_loop (blocking, bounded rounds; temp 0 / seed 0 by default)
            ├─ sql_query      read-only SELECT over the store (LIMIT 200, 2M-op budget)
            ├─ find_entities  FTS5 over entity_names
            ├─ get_page       full wiki page text (exempt from the result cap)
            ├─ corpus_search  FTS5 bm25() over documents (+ exact-name recipe docs; or tbl-filtered --corpus tool)
            ├─ corpus_get_doc reassemble a chunked parent (chunk id → parent + chunks)
            └─ player_state   live-session sections (summary/skills/stall/abilities/…)
                        ▼
              prompt + tool results → LLM :8080 → grounded answer
```

The six tool names are the exact `AVAILABLE_TOOLS` string in
`src/pgrag/agentic/tools.py`: `sql_query, find_entities, get_page,
corpus_search, corpus_get_doc, player_state`.

- **DELETED in the cutover and the corpus→store move** — do not name these as
  live: the whole dense path (`pgrag.rag.{pipeline,retriever,reranker_client,
  entity_retrieval,resolve,synthesis_detector,synthesis_generator,spelling,
  query_classifier,query_plan,retrieval_eval,prompts}`, `pgrag.vectorstore.*`,
  `pgrag.embeddings.*`, `pgrag.validation`, `pgrag.documents.prompts`), the
  scripts `retrieval.py`/`rag.py`/`retrieval_eval.py`/`bakeoff_corpus.py`/
  `embed_eval.py`/`embed_vram_probe.py`/`vram_sweep.py`, the
  `.mise/tasks/{embed,rerank}-{start,stop}.ps1` tasks, `notebooks/molab-mirror/`,
  and their tests — plus the file-corpus machinery (the BM25 pickle module,
  the tool-corpus derive script, the build-lock module, the repo-lock pre-hook
  probe, documents.json, bm25_index.pkl, tool_*), and their
  tests. There is no Chroma collection, no dense retrieval, no reranker, no
  embedding server, no RRF fusion, no entity dossier / `_gap_fill`, no query
  classifier, and no IR-metric harness. Chroma is out of `pyproject.toml`; the
  venv no longer ships `chromadb`/`onnxruntime`. `EMBEDDING_DIM` and
  `CONTEXT_BUDGET` no longer exist.

- **Freshness contract (avoid the stale-document trap)**: the store build runs
  the document builders in-process and stamps every `documents` row with
  `DOCUMENTS_VERSION` (`src/pgrag/config.py`; authority is the constant, not
  this doc) — there is no intermediate artifact and no staleness refusal.
  Bump `DOCUMENTS_VERSION` whenever document shape changes; regenerate with
  `mise sql-store` (or a `mise sync-*` task).

- **Agentic SQLite store + tool loop**: `src/pgrag/agentic/` builds the SQLite
  store (`data/sqlite_gorgon.db`, `mise sql-store`) holding every source —
  hand-mapped CDN tables, raw wiki pages, the generated corpus, chat logs
  (`~/AppData/LocalLow/Elder Game/Project Gorgon/ChatLogs`), and glogger
  play-history (`src/pgrag/agentic/glogger.py`
  reads `%APPDATA%/glogger.Release/glogger.db` (the daily driver;
  legacy `glogger.Personal` is the fallback) via a WAL-safe snapshot copy:
  stall sales + baselines + sheets (CharacterSheet/Storage raw_json mirrored
  to char_reports/player_items — the Reports scan is retired), gifts/favor,
  kills/deaths/resurrections/damage, loot/corpse extracts, Words of Power,
  Combat Wisdom, council/vendor gold, quest accepts, XP awards,
  currencies/recipes/skills/attributes, farming/survey sessions, arena/roulette,
  mail/milking/pooping, almanacs, market values, and other live game-state
  tables — id-watermarked event logs plus unconditional/snapshot-gated state
  mirrors in `data/sqlite_state.json` under `"glogger"`;
  glogger's own CDN mirrors and UI-planning tables are deliberately skipped,
  ours is fresher).
  `src/pgrag/agentic/loop.py` runs the
  LLM in a bounded tool loop (`DEFAULT_MAX_ROUNDS` rounds; every tool result
  budget is exhausted). `run_loop` returns the same 5-key shape as the deleted
  `pipeline.ask` — `{answer, documents, sources, rounds, trace_rounds}` (plus legacy
  `query_type: "agentic"` / `rerank_used: False` in both return arms) — where
  `documents` is exactly what the model was fed and `sources` is one entry per
  tool round.
- **Tuning sweeps** live in `scripts/agentic_tune.py` (`mise agentic-tune`,
  reports in `data/agentic_tune/`): measured outcomes are **temp 0 confirmed**
  (no candidate beat it on any seed; goldens stay temp 0/seed 0), **reasoning
  budget 4096 kept**, **Ornith-1.5-9B kept** (qwen-27b ties 6/6 at ~2.6x
  latency; gemma-26b regressed a case). Qwen MoE templates reject a 2nd system
  message, so the loop sends the forced-final notice as a user-role message.

## Key Directories

- `src/pgrag/` — importable package (`uv` installs editable).
  - `cli.py` — CLI: `download-cdn`, `download-wiki` (exactly those two).
  - `config.py` — paths, `DOCUMENTS_VERSION`.
  - `loaders/` — `download_wiki` (category-driven fetch; owns
    `TARGET_CATEGORIES`/`RECURSIVE_CATEGORIES`/`WIKI_TITLE_EXTRAS`, batching,
    retry, atomic `.meta.json`), `cdn_loader` (tables from CDN json),
    `wiki_loader` (wiki text + `.meta.json` title mapping, orphan cleanup),
    `database.GameDatabase` (in-memory `tables` + `wiki` bag).
  - `documents/` — `builder.py`, `wiki_builder.py` (mwparserfromhell →
    sections/chunks, `parent_id` links), `chunking.py`, `tokenizer.py` (the
    token counter the chunk budgets measure with), `resolver.py` (internal
    code → display name), `skill_profiles.py`, `summaries.py` (gathering skill
    maps), `creature_zones.py`, `combat_xp.py`.
  - `rag/llm.py` — the LLM client (SSE parse, server-error types).
  - `agentic/` — `store.py` + `session.py` + `glogger.py` (SQLite store
    build), `tools.py` (the six tools), `loop.py` (the tool loop),
    `eval.py` (golden fact-presence eval + tier membership).
- `scripts/` — eval + service tooling (see Important Files).
- `tests/` — pytest suite, imports the installed `pgrag` package.
- `data/` (gitignored) — `cdn/`, `wiki/` (+ `curated/`, `.meta.json`),
  `derived/` (`wiki_parsed.json`), `sqlite_gorgon.db` (+ `sqlite_state.json`),
  `golden/`, `agentic_tune/`, `eval/`, and `retrieval_traces/` (loop traces:
  `PGRAG_TRACE=1` on `golden_check.py`, `--trace` on `golden_rerun.py`).
  Service logs live at project-root `logs/` (`llm.log` + `llm-stdio.log` from
  the launcher, `chat.log` + `chat-error.log`). The dense path's
  artifacts (`chroma/`, `bakeoff_*.json`, `embed_vram.json`,
  `rerank_stats.json`, `evaluation/queries.jsonl`) were deleted with the
  cutover, and the file-corpus artifacts (`documents.json`, `bm25_index.pkl`,
  `tool_documents.json`, `tool_bm25.pkl`, `derived/documents_version.json`)
  with the corpus→store move — nothing reads them. `retrieval_traces/` is live (loop traces).
- `.omp/` — oh-my-pi config: `RULES.md`, `config.yml`, `WATCHDOG.md`. The review
  protocol used to live here as a project slash command (`commands/frozen.md`,
  `/frozen <tag|sha> [base tag or -] [focus...]`); it is retired — a pass now
  runs from the shared skill, see **Code review loop**.
- `.agents/skills/` — all agent skills, discoverable by any agent harness:
  `pg-rag`, `pg-data`, `retrieval`, `evaluation`, `testing` (project skills).
  Skills live here only — commit changes here, never re-create `.omp/skills/` copies.
  The one skill this repo does not own but does use is the user-level
  `frozen-review` (`~/.agents/skills/frozen-review/SKILL.md`, the agents-standard
  root, shared with the sibling glogger repo) — this repo's review call. (The
  molab notebook, its ops doc and its pairing skill were retired with the
  notebook — the product is the local agentic method. PEP 758 `except A, B:` is
  legal repo-wide; the parenthesized handlers stay.)
- `docs/` — `TEST_CONTRACTS.md` (the authoritative layer→tests→contract map),
  `LLM_MODEL_WIRING.md` (per-model launch flags + determinism evidence), `research/` (policy docs).

## Development Commands

Python ≥3.15, managed with `uv`. `mise tasks` lists everything. The
`mise.toml` `[tasks]` set is exactly: `test`, `sync-fast`, `sync-full`,
`sync-wiki`, `sql-store`, `sync-glogger`, `pull-glogger`, `pull-session`,
`pull-all`, `stall-price`, `chat`, `agentic-tune`, `golden`,
`golden-short`, `golden-one`, `golden-type`, `golden-flaky`,
`golden-flaky-list`, `debug-llm`, `llm-start`, `llm-stop`,
`chatui`, `chatui-start`, `chatui-stop`, `start`, `stop`, `status`,
`drift`, `compliance`, `logs`, `tail-llm`, `lint:ruff`,
`lint:ruff-format`, `lint:yaml`, `lint:shell`, `lint:markdown`,
`lint:markdown-push`, `lint:drift`, `lint:exec-bit`, `lint:parity`,
`lint:parity-push`, `lint:commit`, `lint:fast`, `lint`, `lint:full`,
`format`, `lint-all`, `todo:fold`, `todo:done`, `hooks:install`, `worktree`. Service
tasks (`llm-start`, `llm-stop`, `chatui-start`, `chatui-stop`) run
`scripts/services.py`; the `.mise/tasks/` directory is gone.

```sh
uv run pgrag download-wiki          # fetch wiki dumps
uv run pgrag download-cdn           # fetch CDN json
mise sync-fast / sync-full          # CDN (+wiki) → rebuild the store incl. generated corpus (aliases sy/syf)
mise sync-wiki                      # converge wiki to current source, then rebuild the store (alias syw)
mise sql-store (alias sq)           # build data/sqlite_gorgon.db: CDN + wiki + generated corpus + session + glogger
mise pull-glogger (alias pgl)       # pull glogger snapshot from Windows (sqlite3 backup over SSH)
mise pull-session (alias pss)       # pull session ChatLogs from Windows (tar-over-ssh)
mise pull-all (alias pa)            # pull glogger + session logs
mise sync-glogger (alias sgl)       # sync only glogger play-history (incl. baselines) into the existing store — no corpus rebuild, seconds
mise stall-price (alias sp)         # deterministic stall pricing report (pull glogger+session, sync, comps; no LLM)
mise chat (alias c)                  # agentic CLI chat over the SQLite store (tool loop; needs only LLM :8080)
mise golden                         # full golden eval through the loop (LLM only; LONG — batch it in the background)
mise golden-short                   # the 8-case fast tier (alias gds)
mise golden-one fireball-ability    # rerun named golden case(s) fast (alias go; comma-separate ids)
mise golden-flaky / golden-flaky-list # focus on historically-troublesome cases / audit stats
mise chatui                         # Gradio chat in foreground (debug; same app as chatui-start, opens a browser tab; refreshes the store first; needs only LLM up)
mise lint:fast                      # commit/seconds gate (parallel slices; `mise lint:ruff` alias `li` for ruff only)
mise lint                           # pre-push gate: lint:fast + changed-markdown --push + parity --push
mise lint:full                      # stage A: lint + test (compliance then pytest)
mise format                         # ruff format + safe autofix (alias fo)
mise lint-all                       # all local linters: ruff, format-check, yaml, shell, markdown (full tree)
uv run pytest                       # offline test suite
mise drift                          # check docs/skills against the repo (alias dc)
mise compliance                     # TOS/CoC hard-line scan (alias comp) — also step 1 of mise test
mise run todo:fold                  # fold .scratch/inbox/*.md bullets into TODO.md (dedupe/prune, idempotent)
mise run todo:done -- "text"        # delete shipped TODO entry by unique title/substring match
mise run hooks:install              # install/verify tracked git hooks (core.hooksPath=.githooks)
mise run worktree <name>            # create worktree (../.herdr/worktrees/pg-rag/<slug>) + uv sync + baseline
```

**Build/refresh needs no servers**; only Q&A/eval (`golden*`, `chatui-start`/`chatui`,
`chat`) need the LLM at :8080.

## Ticket workflow

Terms: `GLOSSARY.md`. Loop rationale: `docs/adr/0001-software-factory-loop.md`.

- **Backlog entry**: one curated open item in `TODO.md` (`- [ ]`, Effort/Impact/Suspects; no `[x]`, no completion narration).
<<<<<<< HEAD
- **Inbox capture**: raw `- [ ]` note in local `.scratch/inbox/*.md` (gitignored). Curate via `mise run todo:fold` (dedupe/prune, dated `### Folded YYYY-MM-DD`, idempotent) or by editing `TODO.md` directly. Close out shipped entries with `mise run todo:done -- "text"` (unique match) or by deleting the line. `.github/workflows/todo-fold.yml` can fold on dispatch/schedule and open a docs-only PR when TODO changes.
- **Ticket**: one independently shippable unit = one worktree + one PR. Cut with `mise run worktree <name>` (`../.herdr/worktrees/pg-rag/<slug>`, glogger layout; `origin/main` base, `uv sync`, prints baseline).
- **Worker orchestration**: one owner per ticket/worktree. Worker reads `AGENTS.md` + ticket/spec, edits only in-scope files, runs gates (`mise run lint:fast` + required tests), commits own hunks, opens PR, reports. Parent reviews/merges.
- **PRs**: non-draft PRs targeting `main` that touch only `*.md` files auto-merge after green `CI` (docs-automerge workflow). All other PRs stop for an explicit merge instruction.

## Code review loop

**`/skill:frozen-review` is this repo's review call** — a user-level skill
(`~/.agents/skills/frozen-review/SKILL.md`, the agents-standard root, shared with
the sibling glogger repo) that owns the loop mechanics: freeze invariant, target
grammar, facts-once, intake categories, report contract, and closing rule. This
section is the repo's review contract (stages, risk classes, gates, checklist);
load it for every review pass. Reviewer judgement rules follow this section.

**Strict loop invariant:** merge-ready means `A → B (full) → Red-team → Closeout`,
or `A → B (one reviewer) → Closeout` for a small-ticket lane PR, all passed on
the same frozen HEAD with no non-doc commits between. Every behavior/non-doc
commit restarts at A. A docs-only commit (`*.md` files only) or a comment-only
commit inside code files (diff only comments/doc comments; no executable tokens,
attributes, or signatures changed) does not restart. `B-delta` is an optional
quick check that a fix landed; it never replaces a full B pass on the complete
frozen range.

- **Freeze the target, and never mix revisions.** The diff handed to a reviewer
  and the files it reads must be the same revision. Stage B freezes the full
  pushed PR range `<merge-base(main, HEAD)>..HEAD` (base `main`, PR-style) —
  never a marker-delta for readiness. For committed-range review, use a worktree
  at the frozen SHA (`git worktree add ../review-<sha> <sha>`) so reviewers and
  every path they execute see that revision; never review `origin/HEAD...main`
  unless it resolves to the same commit.
- **Measure the facts once, in the parent, and paste them into every brief.**
  `uv run python scripts/review_facts.py` (~4 s warm; `--no-gates` ~1.6 s;
  `--json` for machines). Carries suite *counts* (not verdict), `ruff` /
  `mise drift` / `mise compliance` verdicts, task set, freeze state, platform
  liveness, clone-invisible inputs. The suite verdict is the runner's job on the
  frozen SHA (`uv run pytest`); CI never runs on the frozen SHA and never runs
  goldens. A red row is a fact to report once; no slice re-derives a row.
- **Intake is three categories.** (1) behaviour nobody intended, (2) a claim the
  code or its docs make that the code does not honour, (3) a gate whose
  documentation is stronger than its check. Anything else is out of scope: say so
  in the request. `TODO.md` is the accepted backlog (open-only). Never re-raise
  backlog items; do not widen scope to untouched files except where one makes a
  claim about a changed file.
- **Report to the fixed contract.** Severity (critical/high/medium/low/nit) ·
  `file:line` · defect · evidence (exact quote or command output) · fix ·
  `verified` or `[INFERENCE]`; then one verdict — **ship** / **ship-with-fixes**
  / **blocked** — an explicit fix-now vs backlog split (fix-now = a defect in code
  this range changed), and what could not be verified and why.
- **Close-out needs the suite green on the frozen SHA.** A pass closes when it
  returns 0 critical, 0 high, 0 fix-now mediums in changed code **and** the
  runner's suite verdict is green on that revision. Everything else is backlog.
  At most one further verification-only pass.
- **Fan out by risk tier, at most 8 concurrent agents.** Tier by what can go
  wrong, not by directory: changed logic (deep, may run code paths), wiring/config
  (`mise.toml`, hooks, gates, CI), docs/data (one batched agent, or leave to
  `mise drift`). One runner, the parent. A delta touching a parse→store→query
  path gets one reviewer owning the whole chain end to end.
- **Interrupt resume.** On a killed run: check `proc://` plus agent list, resume
  missing slices only, never redo finished work.

### Risk classes (small-ticket lane)

Risk classes (any touched path in class => not small-ticket): store/schema/ingest
(`src/pgrag/agentic/store.py`, `glogger.py`, `session.py`, `build_sqlstore.py`,
`scripts/build_sqlstore.py`, `scripts/sync_glogger.py`), retrieval/agentic loop
(`src/pgrag/agentic/loop.py`, `tools.py`, `eval.py`), document/corpus build
(`src/pgrag/documents/`, `scripts/build_sqlstore.py`), CI/gates/release/workflows
(`.github/workflows/`, `scripts/check_*`, `mise.toml`, `.githooks/`),
compliance/constraint (`scripts/check_constraints.py`, `docs/research/pg-rag-game-interaction-limits.md`).

Small-ticket lane: one ticket PR, frozen diff ≤500 changed lines (added+deleted,
binary excluded), and no risk class touched. Lane = `A + B (one reviewer total) + Closeout`;
Red-team skipped. Everything else keeps the full loop. Record lane choice in the
PR/report from the frozen diff.

### Review stage order (cheapest gate first)

- **A. Local gates (free, on branch).** `mise run lint:fast` for fast iteration;
  `mise run lint:full` (lint + compliance + pytest) before push/PR readiness.
  Exit: gates green, no unreviewed diff.
- **B. Frozen review (free, deep).** Parent freezes full pushed range
  `<merge-base(main, HEAD)>..HEAD` (or working tree if dirty), pastes facts once,
  dispatches read-only reviewers by risk tier. Fix batches are receipt-first:
  state sweep receipt per finding (pattern + hit count), rerun A gates; B-delta
  may confirm the fix but next readiness pass is a full B on the complete frozen
  range. A fix batch with no sweep receipt goes back to the author.
- **Red-team.** Adversarial break-it pass (pre-push of frozen revision, never
  after Closeout starts). Fresh reviewer with break-it brief over frozen range +
  fact rows; demand 0 critical / 0 high / 0 fix-now mediums with file:line
  evidence. Findings above bar => one work/fix batch, then restart at A.
- **Closeout.** Final verification (post-push/PR). Fresh reviewer(s) over final
  range: (a) verify every prior fix holds line by line, (b) fresh chain-owning
  sweep for new/unintended behavior in final range. Behavior fixes require
  executed mutant evidence (pre-fix failure output cited), not read-through
  alone. Entry: A + full B + Red-team clean on same frozen pre-push HEAD
  (small-ticket lane: A + one-reviewer B clean).

Closeout ledger: match every finding against the posted PR ledger before touching
code (`Fixed` / `Backlog+inbox` / `Backlog+TODO` / `Refuted` with evidence).
Accepted non-blocking follow-ups get an Inbox capture or TODO entry, never PR-body
only. Docs-only/comment-only deltas do not restart the loop.

## Pre-commit self-review (move findings left)

Run against your own diff before every commit; a finding caught here never costs
a review round.

- **Swallowed errors.** `grep -n "except" / "pass"` on touched Python files:
  every swallowed exception needs a one-line justification or must propagate/log.
  Tool errors returned to the model as strings are intentional (per convention);
  silent `except: pass` is not.
- **Source vs test.** If a test fails without a contract change, fix source not
  test. If you changed an assertion, state the new contract and run sibling suite.
- **Doc claims.** If diff changes behavior, grep docs/skills/AGENTS for the old
  claim and update in same commit. Renaming/removing a field/function/task/flag
  greps docs for the old name in the same commit.
- **New scripts need exec bit.** `chmod +x` scripts and `.githooks/*`; on Windows
  verify git stage mode is 100755 (`git ls-files --stage -- <file>`).
- **Fix the class, not the instance.** When fixing a defect of class X in
  function F, grep F for every other X before calling done. State sweep receipt
  (pattern + hit count) in commit body.
- **Twin paths / sibling arms.** A bug in one match/dispatch arm or one
  parse→store path gets the sibling arms checked for the same shape.
- **SQL / schema safety.** New SQL stays read-only in agentic tools; new source
  tables are classified in glogger ingest (mirrored or explicitly skipped).
- **No build artifacts / no live data writes.** Never hand-edit store rows,
  `wiki_parsed.json`, or real `data/wiki/.meta.json`; change generator/builder.
- **Subagent green is a claim.** Never relay a subagent's gate/test green without
  rerunning the exact command yourself.
- **Full output on failure.** `tail`/`head` only on exit 0; any nonzero exit gets
  complete output before triage.

## Code Conventions & Common Patterns

- **Python/uv**: py≥3.15, type-annotated, package-relative imports
  (`from pgrag.config import …`). Edit the package in `src/pgrag/`, never
  hand-edit build artifacts (the store's `documents` rows,
  `data/derived/wiki_parsed.json`).
- **Doc identity contract**: every doc carries `id` + `source` + `tbl`.
  Preserve these fields — the store's `documents` table and its FTS index are
  keyed off them.
- **One retrieval path.** The agentic tool loop is the only retrieval
  architecture. There is no dense path, no vector store, no reranker, and no
  query classifier to "restore"; a proposal that reintroduces one is a new
  architecture, not a fix. Inspect `src/pgrag/agentic/tools.py` and `loop.py`
  before proposing retrieval changes — the loop is blocking/bounded, and only
  the model's own tool rounds re-query.
- **Error handling**: tool errors are returned to the model as strings (data to
  self-correct), never raised out of `execute_tool`. The LLM client
  (`rag/llm.py`) raises domain errors with the URL in the message; offline
  tests assert these.
- **Wiki categories**: `TARGET_CATEGORIES` flat + `RECURSIVE_CATEGORIES`
  (Creatures d2, Items d1) — monsters/items only via recursion. Subcats bare
  (no `Category:` prefix). Uncategorized pages (racial-stat pages, badge hub)
  come from `WIKI_TITLE_EXTRAS` — category-driven discovery cannot see them.
  `Dungeons` is flat: all 52 dungeon pages are direct members, so its region
  subcats (`Dungeons by Area` → `Serbule Dungeons`, …) add nothing.
  Wiki filenames `{safe_title}_<sha256-8>.txt`; display names come only from
  `.meta.json` (never filenames). Sync ends with `remove_orphan_files`.
- **Test isolation**: temp dirs for anything touching `data/` (real
  meta/documents are guarded — a past bug silently destroyed
  `data/wiki/.meta.json`). `tests/conftest.py` snapshots `data/cdn`/`data/wiki`
  and asserts immutability. Fixture-based store tests pass
  `session_dir=`/`glogger_db=` pointing at absent tmp paths — the `build_store`
  defaults are LIVE sources (real game dir, real glogger DB), so a fixture that
  omits them ingests live data and races it.
- **Store-only goldens**: golden JSONs with `"store": true` (glogger
  play-history facts) are excluded from the corpus-side goldens and run through
  the tool loop like every other case — the loop reads the store, so there is
  no separate store-only harness anymore.
- **Concurrent edits.** The user editing a file, or word of another agent in
  the tree, makes that file (or tree) read-only until they say otherwise;
  re-read it before touching it.
- **Line endings.** `.gitattributes` owns the policy (LF in the index;
  `.ps1` CRLF). Do not relitigate per-edit.

## Important Files

- `src/pgrag/cli.py` — entry point; `config.py` — constants/paths.
- `src/pgrag/agentic/glogger.py` — glogger play-history ingestion (WAL-safe
  snapshot copy → watermark-incremental event logs plus unconditional/snapshot-
  gated state mirrors into the store; covers stall/ledger/history/live-state
  tables, skips CDN mirrors + UI-planning tables).
  `DEFAULT_GLOGGER_DB` = `%APPDATA%/glogger.Release/glogger.db` (legacy
  `PERSONAL_GLOGGER_DB` is the fallback) is what moves if
  glogger relocates.
- `scripts/rag_chat.py` — Gradio chat over the tool loop (port 7860).
- `scripts/curator.py` + `curator_scheduler.py` — heuristic (non-LLM) curation:
  regex-detect fragmented knowledge (area_levels, skill_trainers,
  crafting_progressions), write template docs to `data/wiki/curated/`,
  scheduler persists state to `data/curator_state.json` and rebuilds docs on
  change. Deterministic by design — no LLM, so curated docs are stable anchors.
- `scripts/golden_check.py` — fact-presence golden eval through the loop →
  `data/agentic_eval_report.json`; `scripts/golden_rerun.py` — quick named-case
  rerun + flaky focus (`mise golden-one`/`golden-flaky`; appends miss history to
  `data/golden/history.jsonl`); `scripts/agentic_tune.py` — tuning sweeps.
- `scripts/build_sqlstore.py` — SQLite store build (CDN + wiki + generated
  corpus + session + glogger); `scripts/agentic_chat.py` — agentic CLI chat (+ pre-chat sync).
- `scripts/review_facts.py` — the read-only facts sheet a review pass pastes into
  every reviewer brief (suite counts, gate verdicts, task set, freeze state,
  platform liveness, clone-invisible inputs); the protocol that consumes it is
  the `frozen-review` skill.
- `docs/TEST_CONTRACTS.md` — layer→tests→contract map + regression-triage
  protocol (read before changing behavior/tests); `TODO.md` — open-only backlog.
- `scripts/services.py` — start/stop/status for the LLM + Gradio chat
  (cross-platform: stdlib only, `os.name`-gated, `ss`/`lsof`/`killpg` on POSIX.
  The `.mise/tasks/*.ps1` service scripts it replaced are gone — but `logs`,
  `tail-llm` and `golden-type` are still PowerShell run blocks and need pwsh).
- `mise.toml` `[env]`: `LOGS_DIR` (read by `scripts/services.py` via
  `os.environ`, falling back to `<root>/logs`), `LLM_MODEL`, `LLM_FLAGS` —
  update if paths move.

## Runtime/Tooling Preferences

- **Runtime**: Python ≥3.15 via `uv`; model binaries fetched with `hf` global
  CLI (cache `F:\AI\models\hub\`; GGUF via `-hf org/repo:quant`). The repo ships
  no JavaScript; Node (mise `[tools]`, with `npm`) backs the `npm:`-shimmed CLI
  (`markdownlint-cli2` in `lint-all`). `[tools]` also pins the
  workflow/shell validators (`arbitre`, `shellcheck`, `zizmor`, `pinact`).
- **Local services** (running on Windows host):

  | svc | port | model / note |
  |-----|------|--------------|
  | LLM | 8080 | `LLM_MODEL` (`[env]`; `LLM_FLAGS` carries launch tuning) — the one hard dependency; the tool loop answers through it. A running instance OOMs before start → `mise stop` first |
  | Chat (Gradio) | 7860 | primary UI — part of `mise start` (`chatui-start` service; `chatui` foreground); loop-driven, refreshes the store at startup, needs LLM :8080 |

  Service control is `scripts/services.py`: `mise llm-start`/`llm-stop`,
  `chatui-start`/`chatui-stop`, `status`, `debug-llm`/`chatui`. The manager itself is
  cross-platform (the deleted `.mise/tasks/*.ps1` launchers were Windows-only)
  and every service task is a plain `uv run python …`, so the task set runs on
  POSIX too; only `logs`/`tail-llm`/`golden-type` pin `pwsh`. No-console
  contract: background services must pop no console — including grandchildren
  (`uv` spawning `python` does not inherit the flags on Windows).

  Embed (:8081) and reranker (:8082) services are **retired** — start tasks
  and env keys were deleted with the dense path.
- **Single-source models**: refs + tuning flags live once in `mise.toml [env]`
  (`LLM_MODEL`/`LLM_FLAGS`); consumed by `scripts/services.py` and
  `scripts/agentic_tune.py` (`os.environ` — the launch path and the `ornith`
  sweep row / `--llm-restart` argv). `scripts/check_docs.py` reads `[env]`
  (tomllib) and fails if any of `scripts/services.py`, `scripts/agentic_tune.py`
  or this file hardcodes a model literal value — that trio is the consumer set
  `mise drift` enforces (the gate itself is not a consumer). Tuning rationale:
  `docs/LLM_MODEL_WIRING.md`.
- Tests import the installed `pgrag` package — after changing `src/pgrag/`, no
  reinstall needed (editable install).

## Testing & QA

- **Framework**: pytest via `uv run pytest`; the counts this doc quotes are
  **701 collected / 86 deselected / 615 default** (asserted by `mise drift`
  against a real collection) — the 85 being 16 data-heavy tests + the 69
  parametrized golden cases, so the default offline run leaves **615** (one POSIX-only port-owner case skips on Windows) — all
  offline (temp-dir integration, mocked servers). The golden gate is the only
  suite that needs any server.
- **Golden eval** (`tests/test_golden_check.py`): parametrized over
  `data/golden/*.json`; the `require_llm` fixture skips unless the LLM
  (:8080) is up — **LLM only**, nothing else. Each case runs through
  `pgrag.agentic.eval.run_case` → `run_loop`; retries once (2 attempts) to damp
  reasoning-ON nondeterminism; both attempts fail = regression.
  `EVAL_GENERATION = {"temperature": 0, "seed": 0}` is wired into every run; reasoning-ON
  decoding is not greedy-pinned even at temp 0 + seed (observed 7/8/10
  single-run variance was **LLM-side**, not a harness miss), so the retry-once
  is the harness's defense. For a byte-reproducible comparison, launch the
  server with `--reasoning off`. See `docs/LLM_MODEL_WIRING.md` → "Card flags &
  determinism".
- **Golden CLI**: `mise golden` (all 69 files through the loop, exit 1 on
  missing facts), `mise golden-short` (`--tier short`, 8 cases),
  `mise golden-one <id>` (named cases), `mise golden-type <type...>`. `--tier`,
  `--ids`, `--type`, `--max-facts`, `--diagnose`, `--export`, `--corpus`,
  `--max-rounds`, `--store`, `--report` are the `golden_check.py` flags.
  Per-case cost is dominated by the reasoning model's rounds — a store-only
  case with 1-2 rounds answers in tens of seconds, but a 5-6 round wiki case
  takes minutes, so a full 69-case run is a long background job, not a
  foreground watch. `--diagnose` labels a miss GEN-side (fact was in the fed
  context, the model dropped it) vs RET-side (never retrieved) from the
  `documents`/`trace_rounds` the loop returns.
- **Store-only cases** still run through the same loop (`--store` points at
  `data/sqlite_gorgon.db`); there is no separate store-only harness.
- **No retrieval-regression set.** The L3/L4 suites of the *pre-cutover* map
  (`test_retrieval_unit.py`, `test_rerank*.py`, `test_retriever_spelling.py`,
  `test_where_filter.py`, entity/query-plan tests) were deleted with the dense
  path — `L3`/`L4` in today's map are the tool loop and the SQLite store, both
  live. What remains for retrieval is the agentic layer: `test_agentic_loop.py`,
  `test_agentic_tools.py` (the BM25 pickle suite went with the corpus→store
  move; `corpus_search` is FTS5 `bm25()` over the store's `documents` plus
  exact-name per-recipe routing).
  `docs/TEST_CONTRACTS.md` is the authoritative map — read the L-agentic layer before touching retrieval.
- **Test edits are contract changes.** Editing what a test *asserts* is not a
  workaround — state the new contract in the test, run the layer's sibling
  suite (`docs/TEST_CONTRACTS.md`), and never hand-edit a build artifact
  (the store's `documents` rows, `wiki_parsed.json`) to satisfy a test. If the behavior
  didn't legitimately change, the failure is a source regression: fix the source, not the test.
- **Lint gate** (`tests/test_lint.py`, layer L8 in `docs/TEST_CONTRACTS.md`):
  `ruff check src scripts tests` must be clean (ruff is a mise tool; CI runs
  `uvx ruff`) — a failing check fails
  `uv run pytest`. CI `checks` also gates `ruff format --check`. The
  lint slices are `mise run lint:fast` (commit/seconds, parallel), `mise lint`
  (pre-push: fast + changed-markdown `--push` + parity `--push`), and
  `mise run lint:full` (stage A: `lint` + `mise test`). Run `mise run lint:fast`
  (or `mise lint:ruff` / alias `li`) after editing code, then `mise format`
  to satisfy format. Rules live solely in `ruff.toml`; the per-file-ignores
  there (scripts: unused unpack/vars; tests: unused unpack) are deliberate.
  New rule ⇒ fix all findings in the same commit.

## Linting

Before committing, lint every file type you changed and fix what the linter
reports — catch it locally before CI does. `mise run lint:fast` is the
commit/seconds gate (parallel: ruff check + format check, yamllint,
shellcheck `.githooks/*`, changed-markdown over staged+unstaged+unpushed,
`mise drift`, exec-bit, parity, commit-msg self-test). `mise lint` is the
pre-push gate (`lint:fast` + changed-markdown `--push` + parity `--push`,
fail-closed on worktree overlap). `mise run lint:full` is stage A (`lint` +
`mise test` = compliance then pytest). `mise lint-all` still runs the
full-tree local lint set.

| File type | Linter | Run |
| --------- | ------ | --- |
| Python (`.py`) | ruff (check + format) | `mise run lint:ruff` (alias `li`) + `mise format` |
| YAML (`.github/*.yml`) | yamllint (config `.yamllint`) | `mise run lint:yaml` — and CI `checks` |
| Shell (`.githooks/*`) | shellcheck | `mise run lint:shell` — and CI `checks` |
| Markdown (`*.md`) | markdownlint-cli2 (config `.markdownlint.jsonc`) | `mise run lint:markdown` (changed) / `mise lint-all` (full tree) — and CI `checks` |
| Workflows | arbitre + zizmor + pinact, poutine | all in CI (`workflow-lint` + `poutine` jobs); run locally before workflow edits too |

Optional extras available but not installed: none — the primaries cover every
file type this repo ships.

- **Compliance gate** (`tests/test_constraints.py`, layer L9 in
  `docs/TEST_CONTRACTS.md`; policy doc `docs/research/pg-rag-game-interaction-limits.md`):
  `scripts/check_constraints.py` must scan
  the working tree clean, cover every documented tree (including its two
  self-exclusions), report a planted violation in each family, and warn loudly
  when skipped. `mise compliance` (alias `comp`) runs it standalone, `mise test`
  runs it before pytest, tracked `.githooks/` run the local gate flow on a
  provisioned checkout (`pre-commit` lint:fast, `commit-msg` prefix warn,
  `pre-push` compliance — fail-open where required). Install/verify with
  `mise run hooks:install` (`core.hooksPath=.githooks` is local config — a
  fresh clone re-sets it),
  and CI `checks` runs it on every push to `main`/PR.
- **Key suites** (from `tests/`): `test_documents.py` (doc shape),
  `test_chunking.py`, `test_llm.py`/`test_connectivity.py` (LLM client SSE +
  server errors), `test_agentic_tools.py`/`test_agentic_loop.py` (the six
  tools + the round protocol), `test_sqlstore_build.py`/
  `test_session_ingest.py`/`test_glogger_ingest.py` (store ingestion),
  `test_golden_check.py` (the golden gate), `test_services.py` (service
  control), `test_download_wiki.py` (batching, redirects, orphan
  cleanup — patches `META_FILE`+`WIKI_DIR` to tmp).
- **Coverage expectation**: one test defends each observable contract;
  integration tests use temp dirs and mocked servers rather than live ones.
