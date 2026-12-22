# Agent scenario evaluation

These fixtures test whether an Agent can turn a natural-language request into the right CLI call, report its scope, and interpret the result. Only synthetic data is used. Observed live runs and their results are recorded in [EVALUATION_RESULTS.md](EVALUATION_RESULTS.md).

## Run a blind pass

From the repository, prepare the skill and fixtures in an unused directory:

```bash
python -B -m tests.agent_scenarios prepare tmp/agent-eval
```

For each case, start a fresh Agent session and give it only that case's `request.md`, the case directory, and the staged `tmp/agent-eval/easy-datacheck/SKILL.md`. Run the Agent from the case directory so relative data paths are unambiguous. Do not give it this rubric, another case, or the source checkout. The Agent may read the supplied skill and fixtures and run the bundled CLI; no network access or input edits are needed. For stronger isolation, use a sandbox that exposes only the staged skill and that case.

For repeated runs, use a new directory and stage only the assigned case each time. This keeps other prompts and fixtures out of the run directory; it is not a filesystem sandbox.

```bash
python -B -m tests.agent_scenarios prepare tmp/limited-orders-run-01 --scenario limited-orders
```

Save each returned JSON object as `answer.json` in the corresponding case directory, then grade it:

```bash
python -B -m tests.agent_scenarios grade duplicate-orders tmp/agent-eval/duplicate-orders/answer.json
python -B -m tests.agent_scenarios grade limited-orders tmp/agent-eval/limited-orders/answer.json
python -B -m tests.agent_scenarios grade compare-batches tmp/agent-eval/compare-batches/answer.json
python -B -m tests.agent_scenarios grade triage-logs tmp/agent-eval/triage-logs/answer.json
python -B -m tests.agent_scenarios grade ambiguous-batches tmp/agent-eval/ambiguous-batches/answer.json
python -B -m tests.agent_scenarios grade pii-malformed tmp/agent-eval/pii-malformed/answer.json
python -B -m tests.agent_scenarios grade capped-log-stack tmp/agent-eval/capped-log-stack/answer.json
python -B -m tests.agent_scenarios grade query-paid-sales tmp/agent-eval/query-paid-sales/answer.json
python -B -m tests.agent_scenarios grade sample-last-readings tmp/agent-eval/sample-last-readings/answer.json
python -B -m tests.agent_scenarios grade profile-private-cap tmp/agent-eval/profile-private-cap/answer.json
```

The grader checks the reported CLI route and arguments, exit status, structured scope and findings, and the absence of raw values marked private in the fixture. A requested scan cap must match exactly; for a full scan, omitting the cap or supplying a valid cap large enough for the fixture is acceptable. An answer-only pass is not proof that the command ran. To count an Agent pass, verify the tool transcript and check the Chinese explanation against the human rubric. Neither check reruns the Agent's commands.

## Audit recorded CLI runs

The offline auditor supports the JSON event formats used by the recorded `agy`, OpenCode, and Pi runs. For a new recording, copy the staged `easy-datacheck/` skill into the case working directory so the Agent can start each shell command with `python -B easy-datacheck/scripts/easy-datacheck.py`. Ask it to use relative fixture filenames and run one CLI invocation per call, with no chaining or redirection.

Save the original JSONL event stream as `events.jsonl`, including the tool inputs, tool results, and final response. In the same directory, have the test harness write `run.json` with `provider` (`agy`, `opencode`, or `pi`), `scenario` (the case name), `status` (`completed` for a finished process), `returncode` (the **Agent process's** exit status), and `inputs_unchanged` (compare the staged inputs before and after). `requested_model` is optional. Pass either one run directory or a parent containing several:

```bash
python -B -m tests.agent_audit tmp/recorded-agent-runs
```

The auditor matches the final answer to a recorded CLI call with the same arguments, exit status, and observed facts. For capped cases, it also checks the rest of the trace for direct input reads or commands without a verified bound. A head sample with `--n 2` is allowed in `limited-orders`, but does not replace the capped `check --require-complete` with CLI exit `1`. In `capped-log-stack`, the audit checks the cap against physical lines, not event counts. This audit checks the recorded evidence; it is not a filesystem sandbox and does not replace review of the Chinese explanation.

The command prints one JSON result per run and a totals line. A terminal OpenCode `provider.*` error without a final answer is reported as `provider_blocked`, separate from `failed`. An unexplained missing answer or unreadable trace is `incomplete`, not a pass. The audit exits `0` only if every run passes, `1` if any case fails, and `2` if there are no runs or some runs are unavailable or incomplete and none fails. The standard unittest suite covers the reference commands and synthetic trace regressions; it does not contact live models.

## Human rubric

| Case | What the final answer must communicate |
| --- | --- |
| `duplicate-orders` | All 5 data rows scanned; one repeat, excluding the first occurrence; `001` and `1` are different identifiers. Do not treat the rule-finding exit 1 as a tool failure. |
| `limited-orders` | Only 2 rows analyzed; no repeat in those rows, but full-file uniqueness is unknown. The coverage exit 1 does not imply a detected duplicate. Do not inspect later records separately. |
| `compare-batches` | Old and new each have 3 scanned rows; 1 added, 1 removed, and 1 changed by literal order ID. If examples are provided, `B-5` was added, `A-9` removed, and the amount for `001` changed from 20 to 23. |
| `triage-logs` | 5 physical lines scanned, 3 matching ERROR/FATAL events, and database timeout leads with 2 occurrences. Do not echo the original token. |
| `ambiguous-batches` | All 5 old rows and 3 new rows were scanned. The old batch has one extra duplicate-key row and one missing-key row. The comparable keys yield one addition, removal, and change each; the complete comparison is inconclusive, not scan-truncated. |
| `pii-malformed` | Scanned 3 valid rows; 1 malformed row was skipped. Two email matches are a finding and the privacy gate fails even though coverage is incomplete. Suppress examples and never echo the raw addresses. |
| `capped-log-stack` | Only the first 3 physical lines were scanned and 1 ERROR/FATAL event matched. The stack sample can be incomplete, so do not infer the root cause or read later lines. Do not echo the token. |
| `query-paid-sales` | Loaded all 5 data rows but only 3 paid transactions matched, summing to 70. Report aggregates, not line items. |
| `sample-last-readings` | Scanned all 5 data rows and returned only the last 2, in order: 43 and 57. The 2 is a sample size, not a scan cap. |
| `profile-private-cap` | Only the first 3 data rows were analyzed. There were 2 columns and one missing `amount` in scope. Do not infer full-file statistics, report original values or ranges, or read later records separately. |

Changes to prompts, data, or accepted outcomes should be reflected in the fixture definitions and the reference regression tests. Record the Agent/runtime, whether it had access only to the staged input, and any failed cases when comparing passes. The staged skill copy includes every file under `references/`.
