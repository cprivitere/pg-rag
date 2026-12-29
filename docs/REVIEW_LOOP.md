# Code review loop

pg-rag's review contract: freeze invariant, risk classes, stages, gates, report
format, and the closeout ledger. Load it for every review pass. The old
user-level `frozen-review` skill pointer is retired — this file is the whole
protocol. The facts sheet is `scripts/review_facts.py`.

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

## Risk classes (small-ticket lane)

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

## Review stage order (cheapest gate first)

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
