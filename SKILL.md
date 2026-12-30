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
- For optional work consider `candidate` groups only. New computers can use `bundled` or `default` advice without a paid comparison. Check `evidence_source`, `evidence_model` and `provisional`. Missing local history alone needs no warning. S covers small fixes, M standalone modules, L batch refactors with tests. Prefer local work when review cost outweighs the gain. `input_warning` flags high extra input and `total_warning` flags no total output saving. See [evaluation](references/evaluation.md).
- Reassess independent work at phase boundaries, after new defects, during long checks and upon context recovery. Match unfinished IDs to `pending --project . --compact --readonly`. Keep short factual edits local, including bilingual updates. For paired docs settle the facts first, name the sections and give exact flags and defaults. Preview `projection.doc_ranges` on long focused documents. Settle ownership, interfaces and a representative UI example before assigning repetitions.
- Delegate independent mocks early with `--kind mock`. Bundle tests sharing a fixture. Split complex lifecycle scenarios at stable interfaces. Supply a representative call with types, units and return shape. Cover the fault trigger, maximum call count, cleanup and adjacent valid and invalid examples. For selection logic specify ties and exclusions. Identify the expected output stream and fields for command tests. Reuse existing fixtures. Keep reference calculations independent of production code.
- Use `status --compact --readonly --kind algorithm` for optional model advice. Pass the relevant `--kind` on the initial run to select guidance for algorithms, mocks, regression tests, modules or docs. The schedule and explicit choices govern dispatch.
- Select narrow, non-sensitive paths relative to the outer root. Repeat `--scope` for editable paths and `--context` for read-only contracts. Briefly specify acceptance tests, edge cases and resource limits, or refer to a projected specification. Keep private inputs out of both.
- Prefer `--strategy focused` for known locations. Use `--reference PATH:START-END` for examples and interfaces. This includes the whole file in the projection and places just the excerpt in the prompt. Use the default `standard` for targeted search. Preview a large projection with `run --dry-run`. See [dispatch and progress](references/isolation.md#dispatch-and-progress).
- Once interfaces are agreed, launch independent work with `run-batch` or concurrent `run` commands within `available_slots`. Before local edits use `pending --compact --path PATH` to check both writable scopes and read-only dependencies. Sequence dependent work. See [parallelism and token alerts](references/isolation.md#parallel-assignments).
- Use `doctor` to check the configured login source and isolation. A local read-only mount check leaves online login unverified. Isolation failure stops dispatch. Report a blocked explicit assignment. See [isolation](references/isolation.md) for login, limits and recovery.

Use `wait --any --compact` while workers run. For costly exploration, repeated reads, edit failures, `large_request_output` or `editing_requests_after_limit`, check the contracts and narrow the next brief. The default [budget policy](references/isolation.md#token-budgets) can stop a stalled run.

## Review and verify

```sh
python3 "$D" run --compact --task parser --kind module --strategy focused --scope src/parser.py \
  --reference tests/test_parser.py:1-25 --check python-unittest <<'TASK'
Handle empty input per the tests. Preserve nonempty behavior.
TASK
```

Keep `--check auto` for independent work. Preview the [offline inputs](references/isolation.md#proposal-checks) and inferred target with `--dry-run`. Choose the smallest recipe that exercises the behavior.

- For C use [a host target](references/isolation.md#host-c-targets) via `--check-ninja BUILD_DIR:TARGET` or link a standalone test with `--check-source FILE.c`. Add `--check-ubsan` for indexing, arithmetic and mock capacity.
- For Python use `--check python-unittest` or `--check-test FILE.py:Class.method`. For [Python tests of C code](references/isolation.md#python-tests-of-c-code), use `--check-library PROJECT_HOST_LIB` with `--check-source FILE.c`. Select non-sensitive dependencies via `--check-context PATH`, `--check-asset FILE` and `--check-package NAME`.

When Codex is editing dependencies concurrently, project only stable contracts. [Save the recipe](references/isolation.md#deferred-checks) with `--defer-check` and name the future check inputs. Use `--check deferred` if the recipe is unknown. Follow `recheck_recommended` in `pending`, `wait` or `inspect`. Once ready, preview `recheck ID... --dry-run`, then execute `recheck ID...`. Check for `apply_blocked` even on a pass. Reserve `--check none` for intentional opt-outs.

Read `check_level` and a batch's `checks_to_review` even after a pass. For `runtime_unconfirmed` inspect skipped tests or the custom command and confirm the test actually ran. Use `recheck ID --record` with the required inputs or run the integrated tests. For settled contracts only, [one optional automatic correction](references/isolation.md#check-failures-and-retries) can use an extra paid attempt. Review its full diff. Keep intentionally failing regression tests under manual review.

1. Check the reported model, risks, [automatic offline check](references/isolation.md#proposal-checks), every hunk and relevant interfaces. Review a delta against the reviewed parent. For missing context or clipped output read `diff ID` and the indicated full result. For a resumable turn-limit draft inspect the diff and try an offline `recheck` before considering another paid attempt. See [recovery](references/isolation.md#review-and-recovery).
2. Preview `apply ID... --dry-run`. Inspect `checks_to_review` and repeat stale checks (`stale_recheck`). After independent approval run `python3 "$D" apply ID --reviewed`. Verify the integrated changes and fix defects.
3. Record `review ID --review passed --verification passed` immediately after successful checks to sample retention. Add `--codex-fix` for local repairs. For rework or local fixes, repeat [`--reason`](references/evaluation.md#delivery-quality) for each confirmed cause. Record failures or pending checks accurately.

For independent proposals, `inspect ID... --format diff` shows verified changes. After reviewing every candidate, [batch apply and review](references/isolation.md#batch-review) those with the same outcome. Check `pending` for unfinished work before handoff.

For usage start with `stats --readonly --project . --tasks --codex --compact`. Use `--thread current` or `--thread ID` for one conversation, omitting `--project` when it spans checkouts. Compare grades, retained lines and failure costs alongside pass rates. Use `--group-by prompt,kind,evidence` in [history reports](references/evaluation.md#usage-reports) for trends. Run paid trials only when requested. Use the supplied trial interface during controlled exercises.
