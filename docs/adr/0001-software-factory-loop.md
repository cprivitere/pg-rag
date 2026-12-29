# Software factory loop: local inbox, tickets, small-ticket lane, docs auto-merge

pg-rag's backlog and review process lagged glogger's latest workflow: captures lived only in prose `TODO.md`, tickets were undeclared, and the review contract relied on marker-derived diff deltas. We adopt the same loop, adapted to Python/uv: capture is local and separate from curation (`.scratch/inbox/` folded into an open-only `TODO.md` by closeout commits or `mise run todo:fold`), a **Ticket** (one worktree, one PR) is the unit of work with local specs and blocking edges, review scales down for small tickets (≤500 changed lines and no risk class: A + one-reviewer B + Closeout, no Red-team), docs-only PRs auto-merge once the `CI` workflow succeeds, and gates run as `lint:fast` / `lint` / `lint:full` slices backed by tracked `.githooks/`.

## Considered Options

- **GitHub issues as the inbox** — rejected: the repo keeps issues for user and non-contributor reports, and local capture needs no network.
- **Keep the strict four-stage loop for every PR** — rejected: fixed per-PR review cost pushes work into batching; the small-ticket lane keeps the four stages only where size or a risk class requires.
- **Require the lint checks in the ruleset so `--auto` waits for CI** — rejected: a `workflow_run` merge workflow leaves the ruleset untouched.
- **Port glogger's untracked `.git/hooks` installer** — rejected: pg-rag already tracks `.githooks/` with `core.hooksPath`; an installer/verifier over that layout keeps hooks reviewable.

## Consequences

- Review depth depends on the frozen diff's size and risk classes (`AGENTS.md`).
- Any same-repo, non-draft, base-`main` PR touching only `*.md` files merges without human review once `CI` is green (including `AGENTS.md`, `TODO.md`, and `.agents/skills/**/SKILL.md`).
- The inbox is machine-local and not shared across worktrees; worker briefs carry its absolute path.
- pg-rag scripts stay snake_case (`scripts/todo_fold.py`, etc.) and tests live in pytest + `docs/TEST_CONTRACTS.md`, not glogger's in-script `--self-test` flags.
