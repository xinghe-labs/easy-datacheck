# Agent scenario evaluation

These fixtures test whether an Agent can turn a natural-language request into the right CLI call, report its scope, and interpret the result. Only synthetic data is used.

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

Changes to prompts, data, or accepted outcomes should be reflected in the fixture definitions and the reference regression tests. Record the Agent/runtime, whether it had access only to the staged input, and any failed cases when comparing passes.

## Example live run: December 17, 2026

Fresh Codex sub-agent sessions on Windows (Python 3.11.5) were directed to use only the staged skill and their assigned case. In the initial run, all four selected the intended command and described the result correctly; three passed the structured grader. `limited-orders` correctly said that the two scanned rows had no repeats but returned `duplicate_rows: [0]` instead of `0`. After the request was clarified to distinguish scalar counts from the `scanned` array, only that case was rerun in a fresh session, and it passed. These are observations from one live run and one targeted rerun, not a CI result or a repeatability estimate.

## Repeatability run: December 17, 2026

Ran the same four cases twice per selected Codex model ID at low reasoning effort on Windows (Python 3.11.5). Each completed answer came from a fresh session with only its assigned case and staged skill provided; this was not a filesystem sandbox. The reported CLI arguments, actual tool output and exit status, and Chinese summaries were checked against the rubric.

| Selected model ID | Round 1 | Round 2 | Total passing |
| --- | ---: | ---: | ---: |
| `gpt-6.1-sol` | 4/4 | 4/4 | 8/8 |
| `gpt-6.2-sol` | 4/4 | 4/4 | 8/8 |

Two recorded full-scan answers were initially rejected by the grader solely for using a valid, explicit scan cap. Their tool output showed complete coverage and the correct duplicate count. The grader now accepts such a cap for full scans, without relaxing the exact limit for `limited-orders`; the answers were not modified. The table uses the corrected grader.

The provider rejected five attempts in the scored matrix before an answer was produced (four in `gpt-6.2-sol` round 2 and one in `gpt-6.1-sol` round 2). Only those slots were retried in fresh sessions with the same prompts. Another candidate was unavailable and did not enter the matrix. The 16 passes describe the completed runs on these fixtures, not service availability, model-wide reliability, or a CI gate.

## External CLI blind pass: December 17, 2026

Ran the same synthetic fixtures against the optimized local skill on Windows with Python 3.11.5. Each session received one generated request and one staged skill copy, not the checkout or grading criteria. All three CLIs received the same shell setup instruction, which identified the bundled script but did not specify the command or flags. Antigravity used `--sandbox`, Pi used a temporary read/command allowlist, and OpenCode ran with `--standalone` and no blanket auto-approval. The staged inputs did not change. For completed answers, the reviewer checked actual tool commands, exit status, results and the Chinese explanation against the rubric.

| Agent CLI | Model | Full duplicate check | Two-row limit | Compare batches | Triage logs | Strict score |
| --- | --- | --- | --- | --- | --- | --- |
| Antigravity (`agy` 1.5.30) | `gemini-4-carbon-low` | Pass | Pass | Pass | Pass | 4/4 |
| Pi 1.10.0 | `deepseek-v4.1-flash` | Schema failure | Pass | Pass | Pass | 3/4 |
| OpenCode 2.5.1 | Configured providers and two catalog models | Not run | Provider blocked | Not run | Not run | Not scored |

Pi's full duplicate check used the correct command, found one repeat in five scanned rows, and explained the result correctly. Its answer used the number `5` for `facts.scanned` instead of the required array `[5]`; that answer stays failed without correction or selective rerun. Both completed agents respected the two-row cap, reported that the full file remained unverified, and kept the synthetic token out of the log answer.

OpenCode's configured routes returned HTTP 401 (credential rejected) and 404 (endpoint unavailable). Its two catalog models returned HTTP 429 (free usage limit). No OpenCode attempt returned a final answer, so those attempts are provider availability observations, not failed skill cases. The combined strict score for the eight completed cases was 7/8; one pass per CLI is insufficient to estimate repeatability.

## Follow-up after the scan-scope and JSON clarifications: December 17, 2026

OpenCode's existing `a2a/deepseek-v4.1-flash` route accepted requests on a later check; no global account or provider setting was changed by the evaluation. With the earlier instructions, OpenCode passed 3/4: in the two-row case it read a third data record through a file tool and omitted the coverage gate, even though its duplicate count and whole-file caveat were correct.

The revised skill applies a user-set bound to every input read and calls for `--require-complete` when a capped scan is asked to support a whole-file verdict. The generated request shows the array shape of `facts.scanned` for the number of inputs, without giving away the counts. The fixtures and grader requirements stayed the same. The transcript review used each command's own limit flag: `check` and `profile` used `--max-scan-rows 2`, while `sample --mode head --n 2` (including the default `head` mode) inspected only the same two rows. The required duplicate check still had to use the exact two-row cap, return exit `1` for incomplete coverage, and report zero duplicate rows.

| Agent CLI | Model | Complete four-case rerun | Targeted fresh-session repeats |
| --- | --- | ---: | --- |
| Antigravity (`agy` 1.5.32) | `gemini-4-carbon-low` | 4/4 | — |
| OpenCode 2.5.1 | `a2a/deepseek-v4.1-flash` | 4/4 | Two-row limit: 1/1 additional |
| Pi 1.10.0 | `deepseek-v4.1-flash` | 4/4 | Full duplicate check: 2/2 additional |

All 12 matrix answers and three additional targeted answers passed with unchanged inputs. The follow-up used the same staged synthetic cases on Windows, without giving the agents the answers. Antigravity used its sandbox flag, Pi used the temporary allowlist, and OpenCode used a temporary case-local configuration with no blanket auto-approval. These results exercise three CLI integrations, not three independent model families, and do not guarantee provider availability or future model behavior.

An offline audit of the saved streams reproduced the 12/12 matrix and the 3/3 targeted results. It also found the original Pi scalar-count failure, the original OpenCode two-row overread and missing coverage gate, and four separate OpenCode provider blocks. This check used existing recordings, not new Agent sessions.

## Boundary-case follow-up: December 17, 2026

Added ambiguous keyed comparisons, a PII gate with malformed input, and a physical-line cap that falls inside a traceback. A CLI regression reproduced that last case reporting `sample_truncated:false` for a potentially partial stack. The CLI now marks the buffered text-event sample as potentially incomplete; events already finished at a shard boundary or emitted from single-line JSON stay unaffected.

All three CLIs initially reported the PII finding and incomplete coverage correctly; the grader wrongly required `inconclusive` for the privacy verdict. The corrected rubric treats a confirmed match as a finding while still requiring incomplete coverage to be reported separately. The three PII answers and three keyed-comparison answers passed re-audit without changing the recordings.

Fresh sessions after the fixes passed **9/9** across the three new cases (three per CLI). An additional OpenCode two-row check passed and described the scan stopping at row 2, not the file being truncated. All 10 fresh runs had unchanged inputs and no provider blocks. These are synthetic-fixture results, not a guarantee about other inputs or future service availability.

## Query, sampling and profile follow-up

Three independent tasks covered a paid-sales aggregate, a tail sample whose input scan is larger than the result, and a capped strict-privacy profile. The first pass passed the strict audit in **6/9** sessions. Antigravity's query and sample results and explanations were correct, but the prompt did not explain that matching rows count as a `finding` even when the task is not looking for anomalies. OpenCode's query used an equivalent quoted SQL argument that the auditor did not recognize. The auditor fix recovered the OpenCode evidence without changing the recording or executing the command; the original Antigravity classifications remain in the first-pass count.

After clarifying the outcome labels and adding a quoted-SQL transcript regression, a full fresh-session rerun passed **9/9** on Windows (Python 3.11.5):

| Agent CLI | Model | Query, sample and profile |
| --- | --- | ---: |
| Antigravity | `gemini-4-carbon-low` | 3/3 |
| OpenCode | `a2a/deepseek-v4.1-flash` | 3/3 |
| Pi | `deepseek-v4.1-flash` | 3/3 |

The offline auditor and a review of the Chinese summaries agreed in all nine rerun cases. Inputs were unchanged, and no run was blocked by a provider. The earlier boundary recordings also still pass the updated auditor (10/10, no new sessions).
