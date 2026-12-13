---
name: criterion-review
description: Independently reproduce and submit a criterion verdict through the Build Log MCP server.
---

Connect as reviewer. Call get_card, save the fingerprint and read the test and diff before asking for the executor’s conclusion. Reproduce the issue with run_check on trusted code. Re-read get_card. If the fingerprint changed, review again. Record uncertainty as needs_info with the missing observation. For a finding include severity, reproduction and a file and line from the actual diff.

Example request: “Review C1 on T-12.” After observing the corrected output, call submit_review with task T-12, the saved fingerprint, and this message:

    {"kind":"verdict","criterion":"C1","body":"Zero displays 0%.","verdict":"pass","references":[{"test":"test_zero_is_not_missing"}],"reproduction":"Checked fix and compared with main."}

On main expect a failure. A verdict leaves the owner decision open.
