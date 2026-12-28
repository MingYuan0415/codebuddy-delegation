---
name: codebuddy-delegation
description: Use CodeBuddy CLI for parallel, isolated Kimi or DeepSeek patches in opted-in Linux/WSL projects, focused edits, pending work, batch review, proposal checks, cost reports and paired evaluation. Keep analysis and Codex-only requests local.
---

# CodeBuddy delegation

Run from the target checkout. Use the installed script for each command.

```sh
D="$HOME/.agents/skills/codebuddy-delegation/scripts/delegate.py"
python3 "$D" status --compact
```

## Choose work

- Only the user can opt a worktree and its initialized submodules in or out via `enable` or `disable`. Honor explicit executor choices. Codex owns diagnosis, design, integration, Git and verification.
- Omit `--model` for automatic selection. In Beijing time, Kimi covers Monday–Friday 09:00–12:00 and 14:00–18:00 (end excluded). DeepSeek covers all other times. Respect an explicit model request. See [model selection](references/isolation.md#model-selection).
- For optional work consider `candidate` groups only. S covers small fixes, M standalone modules, L batch refactors with tests. Prefer local work when review cost outweighs the gain. `input_warning` flags high extra input and `total_warning` flags no total output saving. See [evaluation](references/evaluation.md).
- Reassess independent work at phase boundaries, after new defects, during long checks and upon context recovery. Match unfinished IDs to `pending --project .`. Bundle related tests by contract and fixture. Keep small familiar edits local when briefing and review cost more. Settle ownership, interfaces and a representative UI example before assigning repetitions.
- Use `status --compact --kind algorithm` for optional model advice. Pass the relevant `--kind` on the initial run. The schedule and explicit choices govern dispatch.
- Select narrow, non-sensitive paths relative to the outer root. Repeat `--scope` for editable paths and `--context` for read-only contracts. Briefly specify acceptance tests, edge cases and resource limits, or refer to a projected specification. Keep private inputs out of both.
- Prefer `--strategy focused` for known locations. Use `--reference PATH:START-END` for examples and interfaces. This includes the whole file in the projection and places just the excerpt in the prompt. Use the default `standard` for targeted search. See [dispatch and progress](references/isolation.md#dispatch-and-progress).
- Once interfaces are agreed, launch independent `run` commands concurrently up to `available_slots` (default capacity four). Share read-only inputs. Sequence tasks when one writes an input of another. See [parallelism and token alerts](references/isolation.md#parallel-assignments).
- Use `doctor` to check the configured login source and isolation. A local read-only mount check leaves online login unverified. Isolation failure stops dispatch. Report a blocked explicit assignment. See [isolation](references/isolation.md) for login, limits and recovery.

## Review and verify

```sh
python3 "$D" run --compact --task parser --kind module --strategy focused --scope src/parser.py \
  --reference tests/test_parser.py:1-25 --check python-unittest <<'TASK'
Handle empty input per the tests. Preserve nonempty behavior.
TASK
```

1. Check the reported model, risks, [optional proposal check](references/isolation.md#proposal-checks), every hunk and relevant interfaces. Review a delta against the reviewed parent. For missing context or clipped output read `diff ID` and the indicated full result. To revise, see [recovery](references/isolation.md#review-and-recovery).
2. Only after independent approval, run `python3 "$D" apply ID --reviewed`. Combine with the required test command using `&&` when practical. Check the integrated changes and fix defects.
3. Record `review ID --review passed --verification passed` immediately after successful checks to sample retention. Add `--codex-fix` for local repairs. For rework or local fixes, repeat [`--reason`](references/evaluation.md#delivery-quality) for each confirmed cause. Record failures or pending checks accurately.

For independent proposals, `inspect ID... --format diff` shows verified changes. After reviewing every candidate, [batch apply and review](references/isolation.md#batch-review) those with the same outcome. Check `pending` for unfinished work before handoff.

For usage start with `stats --project . --tasks --codex --compact`. Add `--thread ID` for one conversation. Use [history reports](references/evaluation.md#usage-reports) for trends. Run paid trials only when requested. Use the supplied trial interface during controlled exercises.
