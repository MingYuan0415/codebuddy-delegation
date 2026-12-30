# Measurement and routing

## Usage reports

```sh
D="$HOME/.agents/skills/codebuddy-delegation/scripts/delegate.py"
python3 "$D" stats --project . --tasks --codex --compact
python3 "$D" stats --project . --days 30 --tasks --codex --group-by model,kind --format markdown
python3 "$D" stats --project . --days 30 --codex --format html > "$HOME/.local/state/codebuddy-delegation/report.html"
```

Run in the target checkout. Use `--readonly` to read the ledger without creating directories or lock files. `--thread current` uses `CODEX_THREAD_ID` and reports an error when the ID is missing. Omit `--project` for all projects, add `--thread ID` to select the dispatching Codex conversation, or use `--kind tool` for one category. `--days` is a rolling window. The default JSON output includes task details with `--tasks`. `--compact` omits individual records. Markdown and self-contained HTML go to stdout and default to grouping by model and kind. Keep reports private. `--group-by` accepts comma-separated `model`, `kind`, `project`, `week`, `strategy`, `prompt`, `check` and `evidence`. Use `--strategy focused` for a single strategy.

The append-only ledger at `~/.local/state/codebuddy-delegation/usage.jsonl` links attempts by parent ID. Reusing a task label starts a new chain. `--model kimi-k3.2-flash` selects requests for that model. Only matching observations contribute to its verified usage. Attempts include mismatches. A filtered fragment cannot establish a final pass. Use the full chain for scheduled retries that change model. Model groups attribute execution usage to the observed provider and count a cross-model chain once under `mixed`.

- `duration_ms` sums execution times. `active_ms` measures their union and `peak_parallel` counts the maximum overlapping executions. Weeks start on Monday in Beijing. Task medians use complete chains grouped by the first dispatch week. Execution totals use each attempt's own week.
- `changed_files` keeps the cumulative convention. `file_changes` counts incremental edits and `unique_files` counts distinct project paths. Missing file lists or request counts give unknown values.
- Uncached input equals input minus cache reads. Reasoning tokens are part of output. `reasoning_share` and `other_output_tokens` cover only runs with valid reasoning details. Some CLI versions omit them. `usage_quality` reports matched, final-only, mismatched or missing counters. Historical logs can enrich old records until the cache expires. `budget_exceeded` counts attempts emitting at least one 100% alert.
- Local Codex usage comes from session metadata. Continuation segments bearing the same thread identifier share the cumulative counter. Duplicate turn keys are excluded. The collector associates each dispatch interval and timestamped apply or review event with its turn. When a worker spans an interruption, only the two observed endpoint turns are linked. Within a closed turn the collector deduplicates `token_usage_record` by response ID and checks the sum against the cumulative delta when available. Conflicting records remain unknown. Matching evidence can recover the complete turn following an interruption with no recorded usage. Older logs use cumulative deltas alone where the baseline is unambiguous. Totals count each thread and turn ID pair once. Shared turns include other work done in that turn. Older runs can lack timestamps for later actions. Work outside linked turns is unmeasured. `--thread` also filters linked Codex activity by its own thread.
- `usage` and `completed_usage` count complete Codex turns. `partial_usage` counts observed deltas up to an explicit abort. `coverage` is the fraction of runs with at least one matched activity. `complete` is false for partial or unmatched events. An active turn, ambiguous boundary, malformed log or counter reset can leave usage unknown. The ledger stores identifiers and counts only for Codex. Keep provider totals separate. Savings require a [matched local baseline](#controlled-evaluation).

## Exploration costs

`exploration.read_errors` includes all observed failed reads. `new_file_probes` counts a first missing-file response for an explicitly named absent destination. These probes are excluded from stall signals and `unprojected_read_errors`. While the local cache exists, reports can recover classifications for older attempts without rewriting the ledger. `unclassified_read_errors` counts older failed reads whose probe status remains unknown.

Use `--group-by prompt,kind,check` to compare similar assignments. `check` identifies the selected recipe, including inferred Ninja targets. The group is `mixed` when a chain changes recipes. For older records the retained recipe can establish the mode if its digest matches. Missing evidence stays `unknown`.

Use `--group-by kind,evidence` to see what actually ran. The `evidence` column uses the last recorded recheck of an attempt, falling back to its original result. A chain uses its last attempt. `tasks.checks.levels` counts complete chains. `tasks.checks.test_tasks` restricts the count, levels and runtime pass rate to test, regression, mock and inferred test assignments. This measures offline checks on proposals. Project verification after integration has its own outcome.

| Level | Interpretation |
| --- | --- |
| `runtime` | A built-in C executable or Python unittest suite passed with no reported skips. Older reports can lack skip counts. |
| `partial` | The suite passed with one or more recorded skips. Inspect the missing prerequisites. |
| `syntax`, `markdown` | A syntax or document check passed. Review behavior and factual claims separately. |
| `command` | A custom argument array exited successfully. Confirm which tests it executed. |
| `unchecked`, `unknown` | No result is available or a pass lacks a recognized action. |
| Other statuses | The latest check failed, timed out, was unavailable, was skipped or remains deferred. |

`tasks.checks.observations` includes every recorded recheck in complete chains, even when later checks replace the result. Inspect `statuses`, `causes` and `duration_ms` for repeated setup failures and timeouts. The detailed chain view lists `recheck_history`. A preview or read-only recheck leaves this history unchanged. When the selection has no complete chains, compact output omits `tasks.checks`.

`tasks.checks.native` counts final evidence levels for [shared-library recipes](isolation.md#python-tests-of-c-code). `tasks.checks.targets` totals `target_passed` and `target_skipped` from final checks with case counts, including failures where all targets were skipped. `samples` counts chains with those measurements. A targeted pass covers just the selected cases or changed test modules. Inspect `latest_test` in the detailed chain view for the suite counts.

`tasks.checks.rate` measures complete chains with an enabled initial or retry recipe. `execution_rate` counts chains with a pass, failure or timeout. `coverage_rate` also considers the latest recorded recheck of each attempt. `modes` counts attempts. `deferred` counts deferred proposals, completed rechecks and passes using the latest recorded status per proposal. `deferred_without_record` separately classifies final deferred attempts lacking a recorded recheck by their eventual outcome (`integrated`, `rejected`, `verification_failed` or `open`). A successful integration can still lack offline evidence. Repeated observations never create additional provider attempts. `tasks.checks.statuses` includes unavailable, deferred and skipped attempts. `causes` summarizes identifiable diagnostics and `automatic_retries` counts attempts triggered by an opt-in check correction. `tasks.cost.retry_credits` counts only the additional attempts in decided chains with known retry prices. Compare `priced_retries` with `retried_chains` for coverage.

With `--codex`, `codex.review_responses` measures the responses issuing apply and review commands. A timestamp must land in a completed tool call with one unambiguous response in a reconciled, completed turn. Counts are deduplicated by thread, turn and response. Compare `matched_events` with `events`. These tokens are already included in whole-turn totals. The detailed task view includes `review_responses` per chain. Its `exclusive_usage` excludes responses shared with other chains in the selection. Shared responses count once in the global totals. A single command can also perform unrelated work, and separate review or repair steps can fall outside the measured responses.

Use `stats --project . --tasks --group-by strategy,prompt` for JSON measurements. Earlier attempts are grouped as standard with a legacy prompt. Cached events can supply partial evidence until they expire. Read the sample counts alongside totals. Each observed tool contributes to `first_edit`, while `first_edit_turn` identifies the model call issuing the first edit. The preceding calls contribute to `pre_edit_usage` and `pre_edit_credits`. A run without edits contributes its known credits once. Partial reads and incomplete streams can understate exploration.

`peak_request_output` is the maximum single request output in the sample. `first_edit_request_output_median` and `first_edit_request_credits` describe requests that first issued Edit or Write, separately from preceding exploration. Inspect their sample counts. `signals` counts affected attempts for [large responses and continued edits](isolation.md#token-budgets). In individual progress records the values are the peak token count and the number of later editing requests, respectively. Older logs with per-message counters can provide peaks and edit boundaries without prices. A cumulative total alone cannot identify a large individual response. Request alerts require a known output limit.

`credits_per_accepted_chain` divides the cost of fully priced decided chains, including failures, by their accepted count. `brief_exceeds_retained` compares all user briefs in each accepted chain against retained added bytes at verification. The comparison includes retry briefs and excludes reference excerpts. Retained bytes follow the existing exact-line comparison, including whitespace and line endings. Use `brief_comparison_samples` to check coverage.

`pre_edit_credits` and `pre_edit_credit_share` in the summary use `paired_credit_samples`, attempts with both total and pre-edit credits. The first-edit credit sum also requires a confirmed attempt total. `unconfirmed_credits` separately sums visible request prices for attempts with complete request prices so far but no confirmed total. An interrupted stream may reveal only part of a charge. These observations are excluded from confirmed credits. `tasks.cost` reports credits and the failure share for fully priced decided chains. The cost per 100 retained added lines includes failed chains. It requires retained-line evidence for every priced successful chain and a positive denominator. `unpriced_chains` counts decided chains missing complete prices. `repair_additions` and `repair_deletions` measure lines changed from the last proposal to successful integration for chains marked `--codex-fix` with both counts present. Check `repair_samples` before comparing similar task types and scopes. Line counts alone cannot establish value or time saved.

`tasks.budget_groups` separates decided chains with a 100% alert on any attempt from those within budget and those with incomplete evidence. Each group reports decisions, passes, price coverage and credits. A stream stopped before final counters may have observed request counts only. `budget_stops`, `stopped_request_usage` and `stopped_request_samples` report these separately from finalized usage. Keep unknown charges separate from verified usage.

## Delivery quality

Use a repeatable `--reason` for each confirmed cause. Supported values are `correctness`, `test`, `performance`, `simplification`, `style`, `integration`, `requirements`, `coverage`, `cleanup`, `turn_limit`, `budget`, `other` and `unknown`. Distinguish extra coverage or fixture cleanup from fixing a failing test.

```sh
python3 "$D" review ID --review rework --verification skipped --reason test
python3 "$D" review ID --review passed --verification passed --codex-fix --reason integration --reason style
python3 "$D" review OLD_ID --reason performance
```

A reason-only annotation supplies missing categories for the specified attempt, including older parents. It preserves review state. The report counts events per reason and distinct affected tasks. Reason coverage is the fraction of categorized correction events. For complete chains with a local repair, `fix_types` separates style-only work, any functional or test defect and other causes.

- `first_pass` requires one verified attempt with no recorded local fix. Strict and final pass rates use `decided` chains with a failed review or a passing or failing verification. `functional_rate` counts verified deliveries without an identified first-attempt functional or test defect. A failed or flagged first execution counts as a miss. Missing reasons leave the result unknown. `functional_samples` gives its denominator. A returned draft and a Codex repair can occur on the same task.
- Optional [proposal checks](isolation.md#proposal-checks) have separate first and final-retry rates. Timeouts count as failed checks. Skipped and unavailable checks are visible in status counts.
- The first successful verification of an applied attempt samples the worktree against both the first and the latest candidate. File retention requires identical bytes, mode and existence. For each path the comparison identifies added and deleted line positions relative to the proposal's base. It counts aligned additions still present and deletions of the same base positions still in effect. Repeated lines match by occurrence. Local line counts compare the proposal with the verified version. Later commits do not change these measurements. Missing snapshots and zero denominators give unknown results. Retention describes textual reuse. Review and tests assess correctness.

### Interpreting delivery grades

Grades summarize decided chains and never authorize application. A and F use review outcomes. The remaining grades estimate the size of repairs from the last proposed change and verification snapshot. The change size counts proposed additions and deletions. Retention combines retained additions and deletions. Local change size is the larger of local additions and deletions.

| Grade | Evidence |
| --- | --- |
| A | Verified first pass with no recorded local fix and no measured file difference. |
| B | One attempt, at least 90% retained and local change size at most 20% of the proposal, with no recorded correctness or unknown reason. |
| C | Other verified repairs, including retries with a retained proposal. |
| D | Less than half retained or local change size at least the size of the proposal. |
| F | Failed review or verification. |

D takes precedence over B and C. Missing evidence for a repair leaves its grade unknown. A recorded first pass can still have measured local edits, so grade counts may differ from the historical `first_pass` field. Open or filtered chains have no grade. The JSON task details include the grade and underlying measurements. Use the [isolated workflow](isolation.md#review-and-recovery) to record outcomes.

## Controlled evaluation

```sh
D="$HOME/.agents/skills/codebuddy-delegation/scripts/delegate.py"
python3 "$D" bench run --dry-run
python3 "$D" bench run
python3 "$D" bench report --recheck
```

A dry run uses only local Python, Git, the C compiler and Bubblewrap. A live run consumes **18 Codex task executions** and **9 CodeBuddy assignments** before corrections, plus an online CodeBuddy preflight. It requires configured CLI access for both products. Use `--codex-model` if no default model can be resolved. Default Codex effort is high and timeout is 900 seconds per trial. A series pins the CodeBuddy model selected at startup, including all corrections and resumed slots. To reproduce an earlier choice, pass `--model kimi-k3.2-flash` or `--model deepseek-v4.1-flash` to `bench run`. The dry run previews the choice. The defaults permit two corrections. Use `bench report --id ID` to inspect one run or `bench run --id ID` to continue its missing slots with the same frozen exercises. An unfinished slot requires inspection first. `bench report --recheck` repeats the local checks on archived deliveries and original CodeBuddy proposals without further model calls. The HTML report beside the JSON file separates changes made after application from a failed initial proposal. A report is local and incurs no model usage.

Each independent synthetic exercise has a public check and private acceptance assertions. Each pair starts from identical bytes with the same Codex settings and the same tools. A implements locally. B passes the same specification to the isolated worker, reviews the compact proposal, explicitly approves application and checks the result. The host controller passes only the selected fixture, fixed scope and bounded notes. The controller marks Codex edits after application. Judges use a fresh, networkless sandbox. The order alternates across pairs.

| Group | Exercises |
|---|---|
| S | UTF-8 log clipping, C countdown formatting, exclusive file creation |
| M | Build diagnostic summary, C weather alert selection, image inventory |
| L | Shared log parsing, shared C duration formatting, shared configuration validation and tests |

Reports live in `~/.local/state/codebuddy-delegation/bench/<id>/report.json`. Per-slot records preserve timing, touched paths, model usage, review statistics and check results. The command count tracks completed Codex CLI command events. Review bytes measure the compact response sent to the reviewer, including revisions. Neither is a token estimate. Bench-only state is separate from ordinary project records. The controller retains no Codex conversation. Local synthetic artifacts and the private benchmark folders remain available for audit.

Evaluate each pair using whole-turn Codex usage from the CLI JSON event stream. Output savings are 100 × (A output − B output) / A output. The change in uncached input is 100 × (B uncached − A uncached) / A uncached. Compare unrounded per-pair percentages. A group is a candidate when all three pairs have comparable evidence, independent passing checks and no out-of-scope changes, and median output savings exceed zero. `input_warning` flags median extra uncached input above 15%. `total_warning` flags a positive median with no reduction in the group total. Consider these tradeoffs before choosing an executor. The strict reference requires at least 20% median output savings and at most 15% median extra uncached input. Historical reports retain the policy of their experiment.

Zero denominators and missing measurements cannot support a win. Include known pre-dispatch interruptions in costs and show completed-turn-only data separately. A failed delivery disqualifies that group. Where a prior matched run exists, the report separately compares completed turns across runs for each arm. It requires matching models, Codex CLI, effort, order and fixtures, checks the experiment fingerprints and uses the most recent earlier complete, valid comparison. Variation in the control arm is relevant when interpreting changes between runs.

Task advice prefers the selected model's latest compatible completed local report, including negative or insufficient group results. Next it tries the same model's bundled summary. DeepSeek may then use Kimi evidence in the same order, marked `provisional`. If all evidence is missing or incompatible, the default keeps S local and permits M and L as candidates. This fallback has no measured model.

`status --compact` identifies `evidence_source` as `local`, `bundled` or `default`. `evidence_model` identifies the measured model. A fresh machine needs no paid trial. The [Kimi baseline](baselines/kimi-k3.2-flash.json) stores the fixture fingerprint, policy, valid pairs, group decisions, median percentages and total output savings only. It contains no individual trials or user state. The bundled reader checks the model, fixture fingerprint, policy and group evidence. Three pairs per group provide limited guidance. Registration, user preference and input sensitivity always apply.
