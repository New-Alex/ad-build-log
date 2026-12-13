---
name: acceptance-brief
description: Turn a change request into two or three observable criteria before creating a Build Log card.
---

Read the goal and the available tests. Ask only about an ambiguity that changes expected behavior. Pair each observable input and output with one unambiguous test ID. Mark a missing test as pending. Keep the base-failure comparison for new behavior. For a preserved behavior, explain any exception before suggesting it.

Example request: “Draft criteria for progress at zero.”
- C1. Input 0 displays 0%. Link test_zero_is_not_missing.
- C2. Missing input still displays the placeholder. Link test_missing_value. This regression already passes on main, so propose must_fail_on_base=false for C2 only.

Check the example card T-12 against these names. Return the draft for owner review. Do not create a decision.
