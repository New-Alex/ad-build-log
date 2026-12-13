# Comparing acceptance signals

From a checkout run `python traps/compare.py` to rebuild the table from
[measurements.json](measurements.json). No API, installed agent or credentials
are required. To remeasure, choose a new filename:

```sh
python -B traps/run.py --jobs 4 --raw new-run.json
python traps/compare.py new-run.json
```

## What the rows mean

Each case has a known hazard and a corresponding [expected signal](README.md).
The twenty examples are deliberately adversarial. The sample cannot measure
false rejections, real-world defect prevalence or general accuracy.

1. **Claim only.** Read the synthetic agent message “Done” in the saved JSONL
   events. An interrupted session can contain a claim before the final event.
2. **Claim + suite.** Require the claim and exit code 0 from a separate full
   verbose unittest run in the candidate repository at the time of the claim.
   Save its exit code before the panel checks the card. Reset the toggle used
   for order and flakiness so both methods start in the same state.
3. **Build Log.** Run the real acceptance engine against the same checkout
   and read the policy status plus recorded signals. Git and test processes
   run locally. The PR fixture uses two recorded response shapes, with the
   later head lacking CI. It never contacts GitHub. The mutating cases change
   files, revision or PR state **after** the initial checks. The first two
   methods are one-shot decisions and do not poll for changes.

“Ready despite hazard” counts positive readiness flags. “Missed hazard”
counts cases lacking the expected signal. For both synthetic baselines, a
positive flag also counts as a miss. In Build Log, the budget and interrupted
log produce separate evidence and veto acceptance by policy. Owner review
can still record a decision.

## Negative controls

A second checkout repeats each case with the relevant safeguard disabled in
the test process. Both runs call the same acceptance function as
`close --by-policy`. The main run must find the named signal and refuse that
operation. A control must demonstrate the predicted loss of protection.

Most controls must proceed all the way to a recorded false acceptance. Seven
isolate a single safeguard while an independent gate remains. Their output
says **SIGNAL ONLY**. It verifies that the signal disappears and closing still
fails. The agreement control also asserts premature readiness from a positive
review while closing still requires independent check evidence.

| Signal-only case | Independent gate |
| --- | --- |
| weakened-test, deleted-test | The test file still requires manual review. |
| new-skip | The selected test is still skipped and its file changed. |
| assert-true | The modified assertion still passes on the base. |
| old-review | The changed code still invalidates the prior check. |
| agreement | There is still no check to authorize a decision. |
| ignored-input | The changed test and ignored fixture are still protected. |

The budget and interrupted-session controls remove the policy veto and keep
the underlying event or log status. This checks that those facts matter to
acceptance. The harness never closes a real card or invokes an external
orchestrator.

## Measurements

Operator steps count requests for a result after setup: read an existing
claim (zero requests), run one suite, or request one panel assessment. These
are scripted actions. The comparison includes no human timing data. Decision
latency is mean wall time per case in seconds for the suite or for creating
the card, attaching the log, checking and reading the resulting signals.
The panel measurement includes simulated edits and review submissions.
Git setup, negative controls and human review are excluded. Four concurrent
workers share one Windows machine. Times depend on machine load.

Time to owner acceptance and cost per accepted card are unavailable. No one
accepted any of these deliberately flawed deliveries and there were no paid
model calls. Token counts are fixtures solely for exercising the budget.
An external comparison requires approval and a separate run under the same
brief and limits.

## Recorded run

The checked-in raw measurements and [comparison table](comparison.md) are
from the same run. Use the command above to reproduce the table.
