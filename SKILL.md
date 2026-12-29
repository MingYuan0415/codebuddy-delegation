---
name: codebuddy-delegation
description: Proactively delegate substantial, independent implementation, tests, refactors and paired docs to isolated CodeBuddy Kimi or DeepSeek workers in opted-in Linux/WSL Git projects. Review proposals, recover pending work and measure costs. Keep analysis, sensitive inputs and Codex-only work local.
---

# CodeBuddy delegation

Run from the target checkout. Start with status, then delegate only when `enabled` is true.

```sh
D="$HOME/.agents/skills/codebuddy-delegation/scripts/delegate.py"
python3 "$D" status --compact --readonly
```

## Choose work

- Only the user can opt a worktree and its initialized submodules in or out via `enable` or `disable`. Honor explicit executor choices. Codex owns diagnosis, design, integration, Git and verification.
- Omit `--model` for automatic selection. In Beijing time, Kimi covers Monday–Friday 09:00–12:00 and 14:00–18:00 (end excluded). DeepSeek covers all other times. Respect an explicit model request. See [model selection](references/isolation.md#model-selection).
- For optional work consider `candidate` groups only. S covers small fixes, M standalone modules, L batch refactors with tests. Prefer local work when review cost outweighs the gain. `input_warning` flags high extra input and `total_warning` flags no total output saving. See [evaluation](references/evaluation.md).
- Reassess independent work at phase boundaries, after new defects, during long checks and upon context recovery. Match unfinished IDs to `pending --project . --compact --readonly`. Keep short factual edits local. For paired docs give exact sections and settled facts. Settle ownership, interfaces and a representative UI example before assigning repetitions.
- Delegate independent mocks early. Bundle tests sharing a fixture. For complex cases give the worker the state transitions, exact fault trigger, expected cleanup and adjacent valid and invalid examples. Reuse existing fixtures. Keep the reference calculation independent of production code.
- Use `status --compact --readonly --kind algorithm` for optional model advice. Pass the relevant `--kind` on the initial run. The schedule and explicit choices govern dispatch.
- Select narrow, non-sensitive paths relative to the outer root. Repeat `--scope` for editable paths and `--context` for read-only contracts. Briefly specify acceptance tests, edge cases and resource limits, or refer to a projected specification. Keep private inputs out of both.
- Prefer `--strategy focused` for known locations. Use `--reference PATH:START-END` for examples and interfaces. This includes the whole file in the projection and places just the excerpt in the prompt. Use the default `standard` for targeted search. Preview a large projection with `run --dry-run`. See [dispatch and progress](references/isolation.md#dispatch-and-progress).
- Once interfaces are agreed, launch independent work with `run-batch` or concurrent `run` commands within `available_slots`. Before local edits use `pending --compact --path PATH` to check both writable scopes and read-only dependencies. Sequence dependent work. See [parallelism and token alerts](references/isolation.md#parallel-assignments).
- Use `doctor` to check the configured login source and isolation. A local read-only mount check leaves online login unverified. Isolation failure stops dispatch. Report a blocked explicit assignment. See [isolation](references/isolation.md) for login, limits and recovery.

Use `wait --any --compact` while workers run. On repeated reads, edit failures or high use before the first edit, check the projected contracts and narrow the next brief. The default [budget policy](references/isolation.md#token-budgets) can stop a stalled run.

## Review and verify

```sh
python3 "$D" run --compact --task parser --kind module --strategy focused --scope src/parser.py \
  --reference tests/test_parser.py:1-25 --check python-unittest <<'TASK'
Handle empty input per the tests. Preserve nonempty behavior.
TASK
```

For a multi-file C test prefer [a built host target](references/isolation.md#host-c-targets) with `--check-ninja BUILD_DIR:TARGET`. Preview check-only files with `--dry-run`. For other fixtures use `--check-context PATH` or `--check-package NAME`.

When Codex is editing the implementation concurrently, give the worker a stable contract. Keep evolving files out of the initial scope, context, references and check inputs. Use `--check none` if necessary. Once ready, run `recheck ID --check-ninja BUILD_DIR:TARGET` on the pending proposal. Check for `apply_blocked` even on a pass.

For a batch read `checks_to_review` even if all workers exited successfully. Resolve missing inputs with offline `recheck`. For settled contracts only, [one optional automatic correction](references/isolation.md#check-failures-and-retries) can use an extra paid attempt. Review its full diff. Keep intentionally failing regression tests under manual review.

1. Check the reported model, risks, [automatic offline check](references/isolation.md#proposal-checks), every hunk and relevant interfaces. Review a delta against the reviewed parent. For missing context or clipped output read `diff ID` and the indicated full result. For changed inputs or a recoverable turn-limit draft, see [recovery](references/isolation.md#review-and-recovery).
2. Only after independent approval, run `python3 "$D" apply ID --reviewed`. Combine with the required test command using `&&` when practical. Check the integrated changes and fix defects.
3. Record `review ID --review passed --verification passed` immediately after successful checks to sample retention. Add `--codex-fix` for local repairs. For rework or local fixes, repeat [`--reason`](references/evaluation.md#delivery-quality) for each confirmed cause. Record failures or pending checks accurately.

For independent proposals, `inspect ID... --format diff` shows verified changes. After reviewing every candidate, [batch apply and review](references/isolation.md#batch-review) those with the same outcome. Check `pending` for unfinished work before handoff.

For usage start with `stats --readonly --project . --tasks --codex --compact`. Add `--thread current` or `--thread ID` for one conversation. Compare grades, retained lines and failure costs alongside pass rates. Use [history reports](references/evaluation.md#usage-reports) for trends. Run paid trials only when requested. Use the supplied trial interface during controlled exercises.
