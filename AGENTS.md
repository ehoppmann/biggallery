# Working on biggallery

## Repo basics
- macOS and Linux (not Windows), Python 3.12 via `./venv/bin/python` (create with `make up`). Backend in `biggallery/`, WebGL2 UI in `static/`, tests in `tests/`, perf/fixtures in `tools/`, perf notes in `docs/spikes.md`.
- Checks: `make lint` (flake8, 120 cols), `make test` (fast suite), `make e2e` (Chromium + Firefox), `make perf` (macOS only; headed against `.fixtures` for real timings).
- Project rules: never write to browsed directories; keep config/cache under `~/Library/{Preferences,Caches}/biggallery` on macOS and the XDG directories on Linux (`utils.user_dirs`); enforce root-path containment; skip hidden files, symlinks, and OS metadata.

## Planning (non-trivial changes)
- Research the codebase first and challenge unclear requirements. Err on the side of asking about ambiguities that materially change behavior or design, batched early.
- Review the plan in parallel with two reviewers (or two separate self-review passes if subagents are unavailable):
  - **Adversarial:** missed edge cases, wrong assumptions, broken verification.
  - **Architecture:** placement, coupling, simplicity, invariant violations.
- Revise until neither reports a High finding (correctness/invariant bug, broken verification, or major design flaw), up to 3 rounds; escalate unresolved conflicts to the user. Wait for user approval before implementing.

## Implementing
- Never commit directly to `main`; create a feature branch if currently on `main`. Commit per logical step.
- Run `make lint` and relevant tests (`make test`, plus `make e2e` for UI/browser changes) before committing.
- After each substantial / non-trivial implementation commit, run a review agent over the diff for correctness, architecture, and simplification. Fix valid Medium+ findings (real bugs, missing edge cases, meaningful complexity) in a follow-up commit—or note briefly why a finding is rejected—without recursing beyond one re-check.
- Work through approved plan steps autonomously; stop only for a blocker or decision that needs the user.
