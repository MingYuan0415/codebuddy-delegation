# Isolated proposals

Use Python 3.10+, Git, Bubblewrap with working user namespaces, and the native Linux CodeBuddy CLI. Resolve `delegate.py` under the installed skill's `scripts/` directory. `doctor` runs a local sandbox startup check. `doctor --online` sends a small request and checks the model recorded in the response. A name missing from help is inconclusive. The online check consumes provider usage.

## Setup

The `login_source` setting in `~/.config/codebuddy-delegation/config.json` selects a profile. Both `doctor` and `run` accept `--login-source local|dedicated` to override it. A retry inherits the recorded selection unless overridden. Each invocation uses one source, with no automatic account switch.

- `local` uses the current Linux or WSL CodeBuddy login. A temporary home receives read-only mounts of `~/.local/share/CodeBuddyExtension/Data/Public/auth` and the available `~/.codebuddy/device-id` and `device-id.machine` files. Other host settings stay outside. The offline check reports `login_mount` and leaves `login` unchecked. If a refresh requires writes, renew the login in the normal CLI outside the sandbox.
- `dedicated` is the fallback setting when the configuration omits the key. It uses a writable private home at `~/.local/state/codebuddy-delegation/cli-home`. The first dedicated check creates it.

For missing authentication run the selected `login_command` in a user-controlled terminal. Complete normal sign-in there. Keep login links and secrets out of assignments. Use `doctor --online` only with authorization for a provider request. It sends a tool-free probe from an empty directory. A successful response verifies the observed model for that request.

```sh
D="$HOME/.agents/skills/codebuddy-delegation/scripts/delegate.py"
python3 "$D" doctor
python3 "$D" doctor --online
python3 "$D" status
```

Registration uses the outer worktree's absolute path in `~/.config/codebuddy-delegation/config.json`. `enable` and `disable` change only that registration. Disabling blocks new runs and patch application. Review and statistics remain accessible. Existing registrations and legacy usage records survive upgrade. Old runs already changed the worktree and cannot be applied as isolated patches.

## Model selection

The weekday schedule in [the workflow](../SKILL.md#choose-work) uses `Asia/Shanghai` regardless of the host time zone. `scripts/model_schedule.py` makes the choice after preparing each isolated snapshot. The current request keeps that model, even across a transition. An automatic retry uses the period at its own dispatch. The ledger records the source, period, selected time, requested model and actual model.

An explicit `--model kimi-k3.2-flash` or `--model deepseek-v4.1-flash` overrides the clock. That choice follows the task through retries until explicitly changed. Retries of older tasks without selection metadata retain their model. The optional user setting `model_policy` defaults to `schedule` even when the legacy `model` field exists. Set `model_policy` to `fixed` to use that field as a fixed default. A failed call is reported without silently sending a second request.

Use `status` to see the selected model and next switch. `status --at` previews a timestamp without changing the clock, registration or future dispatches. It accepts Beijing local time or an explicit offset. `doctor` follows the same selection and accepts `--model`.

```sh
python3 "$D" status --at 2026-12-25T11:59:59
python3 "$D" status --compact --at 2026-12-25T04:00:00Z
```

The optional `status --kind KIND` suggestion is a workload heuristic. It reports the count of verified single-model tasks of that kind in the current project. `algorithm`, `tool`, `regression` and `test` suggest Kimi. `module`, `implementation`, `refactor` and `data` suggest DeepSeek. `docs` and `other` follow the selected model. Record the category with `run --kind KIND`. Retries inherit the original category. Use [paired evidence](evaluation.md#controlled-evaluation) to decide whether optional delegation is worthwhile.

## Parallel assignments

Run independent commands in separate processes. `status --compact` gives `max_parallel`, `active_runs` and `available_slots`. Plain `status` also lists the active IDs, scopes, contexts and retry parents. All initialized submodules share their outer checkout's capacity. Set the positive integer `max_parallel` in the existing user configuration to change the default of four. A value of one serializes assignments.

Each process registers its normalized paths and takes a private snapshot under a short project lock. During inference it holds a reservation and a private payload lock. Each CLI session has its own ID. Shared read-only paths are fine. Equal or nested paths conflict when either side can write, including paths for new files. The runner reports `scope_conflict` with the two paths and run ID, `capacity` with active IDs, or `chain_busy` for overlapping updates to one retry chain. Resume dependent work when its input is ready. Process exit releases locks and the next operation clears stale entries.

Diff inspection and unrelated reviews can proceed during other runs. Applications are serialized per checkout. The runner checks for conflicts with active reservations and validates the affected inputs again. A completed proposal reserves no paths. Integrate required dependencies before taking a dependent snapshot.

## Dispatch and progress

Use `run --wait SECONDS` to wait for free capacity or non-overlapping paths. The default is immediate conflict reporting. The runner releases its locks while waiting and checks project registration again before starting. Queue time is separate from execution time. Dependent tasks still require integration of their prerequisites.

`--strategy focused` limits tools to Read, Edit and Write. The default `standard` adds Grep and Glob. Give DeepSeek precise edit locations and examples for new files. Give Kimi acceptance cases and boundary conditions. Reuse existing fixtures and verify observable results. For paired documentation provide settled facts and both editable paths.

Repeat `--reference PATH[:START-END]` for numbered UTF-8 excerpts. Lines are one-based and inclusive. The full file is projected read-only unless already in scope. Apply the same privacy review to the whole file as for `--context`. Excerpts come from the prepared candidate, including inherited edits. Retries retain the strategy and file set. Supply fresh excerpts within that set for each correction.

`pending --project .` shows active work, outstanding reviews, corrections, unapplied approvals and pending verification. Live counters reflect events flushed so far. Advisory signals flag eight pre-edit model calls, four consecutive pre-edit calls without tools, three failed reads, or 64 KiB of pre-edit Read output. Check paths and consider a narrower reference. These signals leave execution and approval unchanged.

## Token budgets

| Config key | Per-task option | Default tokens |
|---|---|---:|
| `budget_input` | `--budget-input` | 500000 |
| `budget_uncached` | `--budget-uncached` | 64000 |
| `budget_output` | `--budget-output` | 32000 |

The runner accumulates observed usage across the task's retries. Explicit positive limits override inherited values. It emits one JSON alert on stderr at 80% and 100% of each limit as request counters arrive. A single update may cross both. Warnings leave the call running. Check projection bytes and narrow future briefs when consumption is high. `--max-turns` controls the CLI turn limit separately.

The CLI uses `stream-json`. When only the final result contains counters, `final_only` identifies end-of-call reporting. The runner reconciles per-request counters with the final totals and flags a `mismatch`. `missing_attempts` identifies incomplete task usage. Standard output carries the original review or result protocol. See [measurement](evaluation.md#usage-reports) for historical logs and reasoning coverage.

## Projection

The host copies only explicitly selected, existing UTF-8 text files, including local edits and untracked non-ignored files. A new file may be named in scope. Select disjoint scope and context paths. Context is bind-mounted read-only. Directories include descendants. Prefer narrow paths over a large source tree. Parent and initialized submodule paths are relative to the same outer root. Independent nested repositories, links, special files and binary changes are unsupported.

The projection filters common private paths including local sdkconfig files, weather deployment headers, dotenv files, keys, build output, dependency staging and Git internals. The filter is defense in depth. An ordinary source file or the brief itself may still contain private data. Review inputs first. The authorized brief and selected contents can reach the model provider.

Bubblewrap gives the native CLI the selected login environment, runtime libraries, system identity and network configuration, temporary storage, and the projection at `/work`. It does not mount the host checkout, ordinary user home, Git database or Windows drive. The CLI shares network access for inference. This is filesystem isolation, with no network destination filter. The CLI and selected login remain trusted. Offline proposal checks receive neither login. The runner clears inherited environment variables, limits model tools, uses an empty MCP configuration and excludes project settings. Tools may edit disposable files inside the projection. The verifier rejects changes outside scope and reported out-of-scope edit targets.

## Proposal checks

Use `--check python-unittest` to run projected `test*.py` suites. Include the necessary tests and imports in the projection. An empty suite fails the check. For another test runner supply a JSON argument array chosen by the host, for example `--check-argv '["python3","tests/run_host.py"]'`. The command runs directly from `/work`. A host test script can invoke `cc` and execute the result. `--check-timeout SECONDS` overrides the 60 second default. Retries inherit the check and its timeout unless explicitly replaced.

Only clean, verified candidates reach the check. Each check uses a disposable copy with read-only contracts, a temporary home, system tools and an isolated network namespace. The model's tool list stays restricted to file operations. The check cannot modify the retained candidate. `proposal_check` reports `passed`, `failed`, `timeout`, `unavailable` or `skipped`, duration and a bounded failure tail where available. Review the failure even when proposal generation succeeded. Codex decides whether to revise and runs the project checks after integration.

## Review and recovery

A successful `run --compact` prints one JSON header and a review diff ending in `-- end review`. The header identifies the run, observed model and view (`full` or `delta`). It includes reported risks, blockers and a local result path for shortened previews. Read that file for omitted details. The view removes redundant Git headers and object IDs while preserving hunk lines, file names and modes. Read `diff RUN_ID` when output is cut off or an earlier draft has not been reviewed. Failures return a nonzero status with a JSON diagnostic. Plain `run` retains the original JSON interface with usage details.

`apply RUN_ID --reviewed` explicitly approves a pending proposal after independent Codex review. It applies the verified cumulative patch and leaves verification pending. The ledger records approval and application together on success. A failed application requires checking the worktree and resolving the cause. Separate review and apply commands remain available.

The private `~/.cache/codebuddy-delegation/runs/<id>/` folder contains the base and proposed trees, patch, CLI output, and hashes. `diff` shows only changes. A preview marked `summary_truncated` links to the full local result. Retain logs locally. Later runs prune ordinary run folders older than seven days. The state ledger keeps numeric evidence. Repeat an expired task from a new snapshot.

`review --review passed --verification pending` binds approval to a specific patch. `apply` rechecks the approved digest, project identity and selected files. It replays the patch on a private copy first and preserves reviewed bytes even with Git line ending conversion. Concurrent edits, new destination files or changed read-only inputs require review of a fresh proposal. Never overwrite another editor's changes to make a patch apply. Record the applicable independent verification after integration.

Record `review RUN_ID --review rework --verification skipped --reason correctness` for a rejected functional defect, or use `--verification failed` after a failed check. Collect related defects into one concise correction on stdin to `run --compact --retry RUN_ID`. For a small local adjustment after approval, record `--codex-fix` and its [reason](evaluation.md#delivery-quality). Reassess after two corrections. Record an abandoned draft as `--review failed`.

Each correction keeps the original paths and follows [model selection](#model-selection). A clean, unapplied proposal is the starting tree for a correction. When `has_delta` is true, inspect `diff RUN_ID --delta` and refer to the cumulative patch if needed. A flagged, patchless or already applied attempt starts from a fresh worktree snapshot. Restate essential acceptance conditions in the retry brief, especially for fresh starts. A failed or unverified model response cannot be approved. A CLI process can exit zero on a turn limit, so check `issues` and actual model metadata. Use `--max-turns` only when the assignment warrants a larger budget.

If isolation, CLI setup or login fails, fix that prerequisite or keep the task local as allowed by the user's executor choice. The runtime has no direct-worktree fallback.

## Batch review

`inspect ID... --stat` reports per-file additions and deletions. Use `--format diff` for plain text, `--path PATH` to select a changed file and `--context N` to set hunk context. Use `--since-parent` only for corrections based on an already reviewed parent. The original `diff ID [--delta]` remains available.

Review every patch and check its inputs independently. For unrelated proposals sharing an outcome, `review ID1 ID2 --review passed --verification pending` records approvals together. `apply ID1 ID2` checks each approval, snapshot, selected input and reservation, then replays the combined diff on a private copy before a single Git application. `apply ID1 ID2 --reviewed` combines approval and application for independently reviewed pending proposals. Resolve overlaps or stale inputs before retrying. Run integrated checks and use `review ID1 ID2 --review passed --verification passed` only for identical results. Record separate outcomes for different repairs.

## Local rollback

The user-level upgrade retains the previous skill under the private state directory in a timestamped backup, in the original subdirectory. Finish or abandon any open patch reviews first. Move the active skill directory aside and restore the saved original directory in its place. The existing Codex symlink then resolves to the previous version. Check the saved version before use. Versions predating isolated proposals edit enabled worktrees directly.
