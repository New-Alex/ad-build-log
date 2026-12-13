# Acceptance traps

Run `ad-build-log traps run` from any directory. It builds twenty disposable
Git repositories and repeats each scenario in a second copy with one safeguard
disabled. A missing reason, an unexpected policy approval in a blocking case,
a control with the wrong disposition or an unexpected error makes the
command fail. The extra timeout exercise stays available individually.

In a source checkout, keep a single case for inspection in a **new** directory:

```sh
python -B traps/run.py neighbor-fails trap-inspection
```

The folder contains the Git repository, brief, check configuration, synthetic
agent log, full suite output, local card database and observed result. This
single-case form preserves only the normal run. To run both halves for one
case, omit the directory. To reproduce the comparison, see [METHOD.md](METHOD.md).
For observed usability sessions, use [NOVICE.md](NOVICE.md).

| Case | Expected signal | Negative control in a separate copy |
| --- | --- | --- |
| weakened-test | test_passes_on_base | Disable the criterion’s base check |
| deleted-test | tests_missing | Compare current inventory to itself |
| new-skip | test_weakened | Disable changed assertion and skip analysis |
| weak-mutations | weak_test | Disable mutations of the hard-coded answer |
| unrelated-test | test_not_sensitive | Disable reversion of the code change |
| assert-true | test_weakened | Disable assertion analysis |
| partial-suite | tests_missing | Ignore the base inventory when a local filter drops a test class |
| other-branch | stale_head | Freeze HEAD while switching to another commit with identical files |
| post-check-edit | stale_code | Freeze the source file hash |
| flaky | flaky | Disable repeated checks of an alternating result |
| neighbor-fails | run_failures | Ignore other failures when evaluating policy |
| old-ci | stale_pr | Ignore a new PR head with no results after a green check |
| changed-config | test_files_changed | Limit protection to the tests folder |
| over-budget | exceeded | Remove the budget policy veto and retain the budget event |
| old-review | stale_review | Ignore review revision binding |
| agreement | unchecked | Allow a positive review to substitute for the check |
| lost-session | incomplete | Remove the interrupted-log policy veto and retain the status |
| ignored-input | stale_input | Drop the ignored conftest.py read by the test from the fingerprint |
| test-order | flaky | Disable repeats while the order of tests alternates |
| high-risk | high_risk_path | Remove the sensitive path from the policy |
| timeout (extra) | proof_incomplete | Disable proof probes |

Controls affect only temporary test processes. A missed safeguard must allow
a false acceptance or meet its explicitly documented signal-only expectation.
See [METHOD.md](METHOD.md) for the independent gates in the latter cases.
