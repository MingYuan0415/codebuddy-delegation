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

CodeBuddy may report `deepseek-v4.1-flash-free` for a `deepseek-v4.1-flash` request. Verification and model statistics treat these two names as the same model. The ledger preserves the original observations and usage.

An explicit `--model kimi-k3.2-flash` or `--model deepseek-v4.1-flash` overrides the clock. That choice follows the task through retries until explicitly changed. Retries of older tasks without selection metadata retain their model. The optional user setting `model_policy` defaults to `schedule` even when the legacy `model` field exists. Set `model_policy` to `fixed` to use that field as a fixed default. A failed call is reported without silently sending a second request.

Use `status` to see the selected model and next switch. On a new machine install the entire skill including `references/baselines/`. Local comparison history is optional. Check the [source of the advice](evaluation.md#controlled-evaluation) separately from registration and login. `status --at` previews a timestamp without changing the clock, registration or future dispatches. It accepts Beijing local time or an explicit offset. `doctor` follows the same selection and accepts `--model`.

```sh
python3 "$D" status --at 2026-12-25T11:59:59
python3 "$D" status --compact --at 2026-12-25T04:00:00Z
```

The optional `status --kind KIND` suggestion is a workload heuristic. It reports the count of verified single-model tasks of that kind in the current project. `algorithm`, `tool`, `mock`, `regression` and `test` suggest Kimi. `module`, `implementation`, `refactor` and `data` suggest DeepSeek. `docs` and `other` follow the selected model. Record the category with `run --kind KIND`. Retries inherit the original category. Use [paired evidence](evaluation.md#controlled-evaluation) to decide whether optional delegation is worthwhile.

## Parallel assignments

Run independent commands in separate processes. `status --compact` gives `max_parallel`, `active_runs` and `available_slots`. Plain `status` also lists the active IDs, scopes, contexts and retry parents. All initialized submodules share their outer checkout's capacity. Set the positive integer `max_parallel` in the existing user configuration to change the default of four. A value of one serializes assignments.

Each process registers its normalized paths and takes a private snapshot under a short project lock. During inference it holds a reservation and a private payload lock. Each CLI session has its own ID. Shared read-only paths are fine. Equal or nested paths conflict when either side can write, including paths for new files. The runner reports `scope_conflict` with the two paths and run ID, `capacity` with active IDs, or `chain_busy` for overlapping updates to one retry chain. Resume dependent work when its input is ready. Process exit releases locks and the next operation clears stale entries.

Diff inspection and unrelated reviews can proceed during other runs. Applications are serialized per checkout. The runner checks for conflicts with active reservations and validates the affected inputs again. A completed proposal reserves no paths. Integrate required dependencies before taking a dependent snapshot.

Use `run-batch` for independent new assignments. Pass a JSON array on stdin. Each object needs a unique `task`, an editable `scope` array and a `brief`. A batch-wide `--model` must agree with individual choices. Omit it for scheduled dispatch.

| Optional row fields | Type |
| --- | --- |
| `context`, `reference`, `check_argv`, `check_context`, `check_package`, `check_asset`, `check_source`, `check_test`, `check_include`, `check_link` | Arrays of strings |
| `model`, `kind`, `strategy`, `check`, `check_ninja`, `check_library`, `budget_policy`, `login_source` | Strings |
| `retry_on_check_failure`, `check_ubsan`, `defer_check` | Booleans, default to false |
| `check_timeout`, `max_turns`, `budget_input`, `budget_uncached`, `budget_output` | Positive integers |

```sh
python3 "$D" run-batch --dry-run <<'JOBS'
[
  {"task":"parser-cases","kind":"test","scope":["tests/test_parser.py"],
   "context":["src/parser.py"],"strategy":"focused","brief":"Cover empty and nonempty input."},
  {"task":"parser-docs","kind":"docs","scope":["docs/parser.md"],
   "context":["src/parser.py"],"brief":"Document the accepted types and return values."}
]
JOBS
```

Replace the example paths with the selected project files. Omit `--dry-run` to dispatch. The batch validates every projection and checks for overlaps within the list before starting any worker. Each worker rechecks the checkout, registration and active conflicts at dispatch. `--wait SECONDS` allows a bounded wait per worker for outside conflicts. Successful rows include the ID and review header. Read their full patches with `inspect ID... --format diff`. A failed row leaves siblings available for review. A zero exit code and empty `issues` list report successful generation. Review `checks_to_review` and every row's `proposal_check` for deferred, failed, timed out, skipped or unavailable checks before deciding whether to integrate.

The batch also includes assignments marked `runtime_unconfirmed` in `checks_to_review`. This covers test tasks with limited evidence, including successful syntax checks, partial suites and custom commands. Explicit `--check none` opts out of reminders.

## Dispatch and progress

Use `run --wait SECONDS` to wait for free capacity or non-overlapping paths. The default is immediate conflict reporting. The runner releases its locks while waiting and checks project registration again before starting. Queue time is separate from execution time. Dependent tasks still require integration of their prerequisites.

`--strategy focused` limits tools to Read, Edit and Write. The default `standard` adds Grep and Glob. Give DeepSeek precise edit locations and examples for new files. Give Kimi acceptance cases and boundary conditions. Reuse existing fixtures and verify observable results. For paired documentation provide settled facts and both editable paths.

Use `run --dry-run` with a normal brief to check the scope and preview up to 24 file names with line counts, projected bytes, selected model, check mode, turn limit and splitting hints. This uses a temporary snapshot and makes no model request. Include the exact example and interface files named in the brief. A directory may project many more inputs than needed.

Repeat `--reference PATH[:START-END]` for numbered UTF-8 excerpts. Lines are one-based and inclusive. The full file is projected read-only unless already in scope. Apply the same privacy review to the whole file as for `--context`. Excerpts come from the prepared candidate, including inherited edits. Retries retain the strategy and file set. Supply fresh excerpts within that set for each correction. Without an explicit reference, Kimi can receive one sibling example of the same file type from the read-only projection. It uses up to 12 lines and 768 source bytes. The preview shows `projection.auto_reference`. This never selects additional files from the checkout.

For `--kind docs --strategy focused` without excerpts, the runner looks for distinctive names from the brief in explicitly scoped Markdown files of at least 16 KiB. Use identifiers such as `MAX_SIZE`, `ReadBuffer` or `parser.py`. The preview and prompt suggest one-based inclusive ranges in `projection.doc_ranges`, up to four windows of 32 lines per file for up to four files. The hints add no files or document text. Check that they cover the intended sections or provide specific references. They guide reads and leave the full file editable.

`pending --project .` shows active work, outstanding reviews, corrections, unapplied approvals and pending verification. Live counters reflect events flushed so far. Advisory signals flag eight pre-edit model calls, four consecutive pre-edit calls without tools, three unexpected failed reads, or 64 KiB of pre-edit Read output. A first missing-file probe at an explicitly named new path counts separately. Repeated identical reads between edits, failed reads outside the projection, repeated identical edits and edit failures also have counters. Three occurrences raise an advisory signal. Check the actual tool results before diagnosing a missing input.

`pending --compact --path PATH` finds active and unfinished proposals whose scopes or contexts overlap a planned local write, including parent directories. Repeat the path option to check several writes. These results are advisory. Completed proposals hold no reservation. Snapshot verification still runs at application. Use `--readonly` with `status --compact` or `pending` when the state directory is read-only.

`wait [ID ...] --timeout 60 --compact` waits for named workers or the active set observed on entry. Add `--any` for the first completion. Check `timed_out`, `ready` and the pending actions. A completed execution can still require review or report an error.

## Token budgets

| Config key | Per-task option | Default tokens |
|---|---|---:|
| `budget_input` | `--budget-input` | 500000 |
| `budget_uncached` | `--budget-uncached` | 64000 |
| `budget_output` | `--budget-output` | 32000 |

The runner accumulates observed usage across the task's retries. Explicit positive limits override inherited values. It emits one JSON alert on stderr at 80% and 100% of each limit as request counters arrive. A single update may cross both. The `budget_policy` configuration or `--budget-policy` flag controls the response. Retries inherit the policy unless overridden.

| Policy | Streaming behavior |
| --- | --- |
| `stalled` (default) | At 100% of any budget, wait for a later request to confirm a persistent stall before stopping. |
| `warn` | Emit advice and allow execution to continue. |
| `stop` | Stop on the first observed 100% limit. Reassess an exhausted chain before retrying with an explicit new budget. |

DeepSeek receives an early advisory after four observed requests without an edit or two repeated reads before an edit. Near the turn cap the runner estimates remaining calls and suggests finishing existing edits or splitting unstarted work. These signals appear in live progress and leave the budget and stop rules unchanged.

A `request_output` alert distinguishes one large response from many smaller requests. `large_request_output` reports a peak of at least 80% of the larger of 32,000 tokens and the configured output limit. `editing_requests_after_limit` counts later requests issuing Edit or Write after the cumulative output limit was already reached. The request that first reaches the limit is excluded. Repeated edits in one request count once. These signals advise splitting future work and leave the selected stop policy unchanged.

A suspected stall means eight observed requests without an edit, at least four requests with three repeated reads or read errors before editing, or three consecutive failed edits with no tool result pending. A request can report usage before its edits arrive. Stopping terminates only the current isolated execution and leaves its output ineligible for approval. Streamed counts may arrive late or in a single large increment. Final-only counters support reporting only. None of these policies guarantees an exact provider charge.

Focused single-scope test, regression and documentation tasks with at most five projected files and 32 KiB use up to 12 turns. Other tasks use the configured `max_turns` (default 18). A smaller configured cap is honored. An explicit positive `--max-turns` overrides either limit. Split large fixture and lifecycle work around stable interfaces before increasing the limit. `tests`, `regressions` and `documentation` normalize to `test`, `regression` and `docs`.

The CLI uses `stream-json`. When only the final result contains counters, `final_only` identifies end-of-call reporting. The runner reconciles per-request counters with the final totals and flags a `mismatch`. `missing_attempts` identifies incomplete task usage. Standard output carries the original review or result protocol. See [measurement](evaluation.md#usage-reports) for historical logs and reasoning coverage.

## Projection

The host copies only explicitly selected, existing UTF-8 text files, including local edits and untracked non-ignored files. A new file may be named in scope. Select disjoint scope and context paths. Context is bind-mounted read-only. Directories include descendants. Prefer narrow paths over a large source tree. Parent and initialized submodule paths are relative to the same outer root. Independent nested repositories, links, special files and binary changes are unsupported.

The projection filters common private paths including local sdkconfig files, weather deployment headers, dotenv files, keys, build output, dependency staging and Git internals. The filter is defense in depth. An ordinary source file or the brief itself may still contain private data. Review inputs first. The authorized brief and selected contents can reach the model provider.

Bubblewrap gives the native CLI the selected login environment, runtime libraries, system identity and network configuration, temporary storage, and the projection at `/work`. It does not mount the host checkout, ordinary user home, Git database or Windows drive. The CLI shares network access for inference. This is filesystem isolation, with no network destination filter. The CLI and selected login remain trusted. Offline proposal checks receive neither login. The runner clears inherited environment variables, limits model tools, uses an empty MCP configuration and excludes project settings. Tools may edit disposable files inside the projection. The verifier rejects changes outside scope and reported out-of-scope edit targets.

## Proposal checks

`--check auto` is the default. Checks operate on changed files in the verified copy. Use [`--defer-check`](#deferred-checks) to save a check for later when dependencies are in progress. Use `--check none` to opt out without a reminder. The `performed` field lists completed built-in checks. A successful syntax check only establishes syntax.

| Files | Automatic action |
| --- | --- |
| Python | Compile source and run changed unittest modules for test assignments. |
| C tests | Check C11 syntax. Compile and run tests with a no-argument main. Resolve unambiguous quoted header suffixes from the isolated tree. |
| Markdown | Check simple local heading links and reciprocal README language links when both files and the language switcher are present. |
| Other inputs | Leave verification to the host. |

Test detection uses the `test`, `mock` or `regression` kind, or paths all following test directory or filename conventions. Explicit `docs` takes precedence over a test directory name. Use `--check python-syntax`, `--check c-syntax`, `--check c-test` or `--check markdown` for a specific check. The C test recipe expects each test source to build independently with any selected helpers.

Use `--check python-unittest` to run `test*.py` suites and changed `*_test.py` files in the isolated copy. Include the necessary tests and imports. To restrict execution, repeat `--check-test FILE.py[:Class[.method]]` for existing or proposed modules, classes or methods. This selects `python-unittest` and adds missing project test files as check-only inputs. Use either a whole file or named cases within it. A missing case reports `missing_test`. Include related tests explicitly when selecting cases. The runner stops at the first failure. Empty and fully skipped suites fail the check. Review `target_passed` and `target_skipped` for selected cases or changed test modules. Passing unrelated tests cannot compensate for all target cases being skipped. A successful suite with skips reports `skipped_tests` and `check_level: partial`. For a timeout, `location` can identify the last started test in a changed file. Check the input representation, termination condition and fixture setup before increasing `--check-timeout SECONDS` from the 60 second default. Retries inherit the check and its timeout unless explicitly replaced.

For another test runner supply a JSON argument array chosen by the host, for example `--check-argv '["python3","tests/run_host.py"]'`. The command runs directly from `/work`. A host test script can build a native dependency, set its path for the child process and run the tests. Check that the command executes the result and propagates failures. The runner reports a successful custom command as `check_level: command`.

Use `--check-context PATH` for text fixtures, headers or imports that only the offline check needs. Use `--check-asset FILE` for an individual binary fixture tracked by Git, including inside an initialized submodule. The check uses the working copy. Only regular files qualify. Directories, links and untracked assets are rejected. Repeat either option for additional inputs. Keep check-only inputs separate from editable scope and binary assets separate from all model inputs. A broader check directory can contain a read-only file already selected by `--context` or `--reference`. For example, `--reference pkg/api.py:1-20 --check-context pkg` exposes just `pkg/api.py` from that directory to the model. `reused_contexts` lists those files. Equal paths, nested model directories and reverse overlaps are rejected. The usual exclusions and conflict checks apply.

The runner snapshots these inputs in a temporary directory, mounts them read-only for verification and retains paths and fingerprints for stale-input checks at apply. Checks with assets omit raw failure output to avoid retaining fixture contents. Generated test code can read these inputs, so keep sensitive material out. The model projection remains text-only.

For a Python dependency in a virtual environment, run the skill with that environment's Python and select each trusted package directory with `--check-package NAME`. The check mounts that directory and its adjacent `NAME.libs` directory, when present, read-only. Select other dependencies and differently named libraries explicitly. Absolute paths, links to package directories and missing modules are rejected. Use an interpreter compatible with the system Python in the sandbox. These inputs are absent during model execution. Selecting `--check`, `--check-ninja` or `--check-argv` replaces the inherited recipe for that invocation, so repeat any required inputs. Without a new selection, supplied input lists replace their respective lists.

```sh
python3 "$D" run --compact --task image-size --kind test --strategy focused \
  --scope tests/test_image.py --context src/image.py --check-context tests/fixtures/shapes.svg \
  --check-package PIL --check-package pillow.libs <<'TASK'
Test the image dimensions with a small synthetic input. Preserve the existing fixture cases.
TASK

.venv/bin/python3 "$D" recheck "$ID" --record --check python-unittest \
  --check-package numpy --check-package scipy --check-asset tests/fixtures/samples.bin
```

Automatic checks require clean, verified candidates. Explicit offline rechecks can also assess verified turn-limit drafts. Each check uses a disposable copy with read-only contracts, a temporary home, system tools and an isolated network namespace. The model's tool list stays restricted to file operations. The check cannot modify the retained candidate. `proposal_check` reports `passed`, `failed`, `timeout`, `unavailable`, `deferred` or `skipped`, with duration and a bounded failure tail where available. Review the failure even when proposal generation succeeded. Codex decides whether to revise and runs the project checks after integration.

### Python tests of C code

When a Python test loads a native library from an environment variable, supply the variable name and the project sources. For example, prepare a regression test against a stable API while the C implementation is still in progress.

```sh
python3 "$D" run --task adapter-value --kind regression --strategy focused \
  --scope tests/test_adapter.py --context docs/adapter.md --defer-check \
  --check-test tests/test_adapter.py:Adapter.test_value \
  --check-library ADAPTER_HOST_LIB --check-source src/value.c \
  --check-include include --check-link m --check-ubsan <<'TASK'
Add Adapter.test_value using unittest. Load ADAPTER_HOST_LIB with ctypes.
Check the documented int value(void) result and preserve the existing tests.
TASK
```

The offline check builds a temporary C11 shared library with `cc` and sets the variable to its path before importing the tests. Use an uppercase project variable ending in `_LIB`, `_LIBRARY` or `_SO`, optionally followed by `_PATH`. Loader and Python configuration variables are excluded. `native` identifies a shared-library recipe. Confirm the selected test actually loads and exercises it. A passing unrelated test cannot establish this.

Use at least one `--check-source FILE.c`. Repeat `--check-include DIR` for project header directories and `--check-link NAME` for system libraries, such as `m` or `:libexample.so.1`. These options also work with standalone C tests. The runner reuses projected files and selects other inputs for offline checks only. No compiled output is installed. Use the project's own runner for custom build requirements.

### Deferred checks

With `--defer-check`, the worker sees the ordinary scope and read-only contracts. The runner saves the recipe, including any test selectors, custom argument array, Ninja target, packages or fixtures. The runner resolves future check-only inputs and checks for conflicts at recheck time. Preview the plan in `run --dry-run` under `projection.recheck_plan`. A retry inherits the saved plan unless a new recipe is selected. Automatic paid correction is unavailable for deferred checks. Use the older `--check deferred` without inputs when the recipe is unknown. It defaults to automatic selection at recheck.

Use the returned IDs after dependencies settle. Each proposal is checked separately against the checkout. For dependent proposals integrate the prerequisite first.

```sh
python3 "$D" recheck "$ID" "$OTHER_ID" --dry-run
python3 "$D" recheck "$ID" "$OTHER_ID"
python3 "$D" inspect "$ID" "$OTHER_ID" --format diff
python3 "$D" apply "$ID" "$OTHER_ID" --dry-run
```

A preview runs no tests. Omit `--dry-run` on `recheck` to execute each stored recipe in order. Explicit overrides apply to every supplied ID. A multi-ID recheck continues after individual errors. Review `runs`, `issues` and `checks_to_review`. Setup errors, unsuccessful checks and blocked applications appear in `issues` and give exit 1 for the batch. Review incomplete runtime evidence even when the batch exits successfully. Use [batch review](#batch-review) for approval and integration.

### Host C targets

For a standalone test, repeat `--check-source FILE.c` for each translation unit to compile and link with the test. The option selects `c-test` under `auto`. It reuses a projected source or adds it as a read-only offline input. A file supplied only via `--check-context` is available on disk without being linked. Use `--check-ubsan` to add the compiler's undefined behavior sanitizer at compile and link time for a standalone test, shared library or Ninja target. A diagnostic stops the executable. Check for compiler and runtime support on the host.

```sh
python3 "$D" recheck "$ID" --record --check c-test --check-ubsan \
  --check-source src/range.c --check-context include/range.h
```

For one existing C test file in scope, `auto` looks for a unique direct executable in `build`, `build/host`, `build-host`, `tests/build` and up to 32 `build/agent/host/*/none` directories. The lookup uses Ninja graph queries on the original source. It runs before dispatch. Ambiguous, missing or unsupported targets fall back to ordinary isolated C checks. Explicit check contexts and recipes bypass discovery.

Preview `projection.offline_target.selector` and `check_contexts` before using generated tests with additional files. Select `--check c-test` or `--check c-syntax` to stay within the model projection. If an inferred input conflicts with parallel edits, use `--defer-check` and resolve the target after the edits settle.

For a test with shared sources or ordered fake headers, select an existing trusted Ninja build directory relative to the outer checkout and the name of one previously built host C executable. Use the ordinary unsanitized target with assertions enabled. For example, for a test built in `build/host` run

```sh
python3 "$D" run --dry-run --task bounds --kind regression --strategy focused \
  --scope tests/test_ranges.c --check-ninja build/host:range_test <<'TASK'
Extend the range test. With a 16-byte buffer and an 8-byte request, accept
offset 8 and reject offset 9. Reuse the existing fixture.
TASK
```

Review `check_contexts` and `projection.offline_target` before dispatch. The runner queries `ninja -t commands` and `ninja -t deps` for that target. It resolves literal headers in the original sources before dispatch, including forwarding headers absent from dependency logs. Files outside the model projection become separate check-only inputs. The model receives neither those files nor the build tree. Generated includes cannot request new host files. As with explicit check contexts, only select non-sensitive inputs suitable for the generated test to read.

The sandbox recompiles the selected translation units with its own `cc`, links a new executable and runs it with no arguments. The recipe supports direct GCC-style C compilations, ordered project include directories, simple defines, forced headers, common warnings and selected link flags. It never runs Ninja build steps, shell commands or existing binaries. The build metadata must describe the intended configuration. Regenerate it after build-rule changes. For custom steps, libraries, generated files, cross builds or unsupported flags, use `--check-argv` with explicit inputs or the project's integration tests. The result covers just the selected target.

### Check failures and retries

If `proposal_check` reports `unavailable`, use its `cause` and `hint` to correct the environment. With a clean unapplied proposal, `recheck ID` repeats the check offline. Pass new check options to replace the recipe. For example, when shared sources become ready, use

```sh
python3 "$D" recheck "$ID" --dry-run --check-ninja build/host:range_test
python3 "$D" recheck "$ID" --check-ninja build/host:range_test
```

The preview verifies the candidate and current inputs and shows `check_contexts`, packages, assets, linked sources, sanitizer selection and any `projection.offline_target`. It runs no test and records no observation. Repeat the intended options without `--dry-run` to run the check in a temporary copy. Exit 0 reports success, exit 1 an unsuccessful check and exit 2 a setup error. Neither command makes a model call.

For deferred proposals, `recheck ID` uses the saved plan when available and records a separate observation. For other proposals it reuses the retained recipe and only records with `--record`. Use `--readonly` to skip recording. The observation records the recipe type, timing, status and diagnostic categories without command output. Only the latest attempt can receive a recorded result.

`pending` and `wait` show the last recorded status and the initial check. Look for `planned_check` on a deferred task. `inspect` preserves `proposal_check` alongside `recheck_result`. A recorded pass clears `recheck_recommended`. Check `runtime_unconfirmed` separately and review the [evidence levels](evaluation.md#exploration-costs).

A passing recheck leaves the approval and application snapshot intact. If an original check-only input changed, `recheck` returns the reason in `apply_blocked`. After recording, `pending`, `wait` and `inspect` show the flag at `recheck_result.apply_blocked`. Reassess against the current tree. Verify any additional inputs again at integration.

For a new assignment with a settled contract, `--retry-on-check-failure` allows **one extra paid attempt**. It defaults off. Use it only when the expected behavior is already available to the worker and the test should pass. A failing regression for a pending implementation belongs in manual review.

An eligible built-in check must identify a syntax, compile or assertion failure with a line in a changed file. The retry gets the original brief, failure category and location. Diagnostic text stays local. The original scope, budget and rework limit apply. A missing dependency, timeout, flagged result, exhausted budget or custom check cannot trigger another call. The parent is marked for rework. The child requires full cumulative review and manual application even when its check passes. If interrupted, inspect `pending` and the parent before retrying.

## Review and recovery

A successful `run --compact` prints one JSON header and a review diff ending in `-- end review`. The header identifies the run, observed model and view (`full` or `delta`). It includes reported risks, blockers and a local result path for shortened previews. Read that file for omitted details. The view removes redundant Git headers and object IDs while preserving hunk lines, file names and modes. Read `diff RUN_ID` when output is cut off or an earlier draft has not been reviewed. Failures return a nonzero status with a JSON diagnostic. Plain `run` retains the original JSON interface with usage details.

`apply RUN_ID --reviewed` explicitly approves a pending proposal after independent Codex review. It applies the verified cumulative patch and leaves verification pending. The ledger records approval and application together on success. A failed application requires checking the worktree and resolving the cause. Separate review and apply commands remain available.

The private `~/.cache/codebuddy-delegation/runs/<id>/` folder contains the base and proposed trees, patch, CLI output, and hashes. `diff` shows only changes. A preview marked `summary_truncated` links to the full local result. Retain logs locally. Later runs prune ordinary run folders older than seven days. The state ledger keeps numeric evidence. Repeat an expired task from a new snapshot.

`review --review passed --verification pending` binds approval to a specific patch. `apply` rechecks the approved digest, project identity and selected files. It replays the patch on a private copy first and preserves reviewed bytes even with Git line ending conversion. Concurrent edits, new destination files or changed read-only inputs require review of a fresh proposal. Never overwrite another editor's changes to make a patch apply. Record the applicable independent verification after integration.

Record `review RUN_ID --review rework --verification skipped --reason correctness` for a rejected functional defect, or use `--verification failed` after a failed check. Collect related defects into one concise correction on stdin to `run --compact --retry RUN_ID`. For a small local adjustment after approval, record `--codex-fix` and its [reason](evaluation.md#delivery-quality). Reassess after two corrections. Record an abandoned draft as `--review failed`.

Each correction keeps the original paths and follows [model selection](#model-selection). A clean, unapplied proposal is the starting tree for a correction. When `has_delta` is true, inspect `diff RUN_ID --delta` and refer to the cumulative patch if needed. By default a flagged, patchless or already applied attempt starts from a fresh worktree snapshot. For changed inputs, use `run --retry ID --fresh` after marking rework to start from current files without carrying parent edits. Restate essential acceptance conditions in the retry brief, especially for fresh starts. A failed or unverified model response cannot be approved. A CLI process can exit zero on a turn limit, so check `issues` and actual model metadata. Use `--max-turns` only when the assignment warrants a larger budget.

For an incomplete draft, inspect `diff ID` and the reported issues. Only an isolated result with `resumable: true` can supply draft edits. Use `recheck ID` to assess it offline. A passing result still leaves the draft ineligible for approval. Inspecting a flagged draft returns its diff with exit status 1. This requires a verified model, a final turn-limit error, reported edit targets and a valid in-scope patch with no other issues. A stopped stream, permission denial, changed inputs or altered payload cannot be resumed. If the draft is useful, mark `review ID --review rework --verification skipped --reason turn_limit` and supply the remaining work on stdin to `run --retry ID --resume-draft --compact`. This initiates a new model request under the same retry limit. The retry must make a correction. Inspect the full cumulative patch and verify the integrated result independently. The failed parent remains unapprovable.

If isolation, CLI setup or login fails, fix that prerequisite or keep the task local as allowed by the user's executor choice. The runtime has no direct-worktree fallback.

## Batch review

`inspect ID... --stat` reports per-file additions and deletions. Use `--format diff` for plain text, `--path PATH` to select a changed file and `--context N` to set hunk context. Use `--since-parent` only for corrections based on an already reviewed parent. The original `diff ID [--delta]` remains available.

Preview `apply ID... --dry-run` for pending or approved proposals. It checks the combined patch and original inputs without approving, applying or recording anything. `applicable` means the patch can be applied. Review `checks_to_review` before approval. A `stale_recheck` warning means the project inputs of a successful recorded recheck changed, another patch in the batch would change them, or their fingerprints could no longer be verified. Integrate prerequisites separately and repeat the check with the intended inputs. This warning is advisory. The original snapshot checks still block application on changes. Installed packages and external system libraries are outside these project fingerprints.

Review every patch and check its inputs independently. For unrelated proposals sharing an outcome, `review ID1 ID2 --review passed --verification pending` records approvals together. `apply ID1 ID2` checks each approval, snapshot, selected input and reservation, then replays the combined diff on a private copy before a single Git application. `apply ID1 ID2 --reviewed` combines approval and application for independently reviewed pending proposals. Resolve overlaps or stale inputs before retrying. Run integrated checks and use `review ID1 ID2 --review passed --verification passed` only for identical results. Record separate outcomes for different repairs.

## Local rollback

For a Git-managed installation, reinstall the desired revision of the entire skill from the repository. Keep the existing Codex symlink and leave user configuration, login and usage history in place. Check `status --compact --readonly` after installation. Versions predating isolated proposals edit enabled worktrees directly.
