# First acceptance in 15 minutes

Run one session per person with five people who have never used the panel. Use a
fresh directory and the sample project every time. No account or network is
needed. Have the package, Git and Python ready. Ask for consent before recording
observations. Keep only an anonymous participant number. Do not record their
desktop or account details.

## Facilitator setup

In an empty directory, run `ad-build-log example repo`. Start the panel with
`ad-build-log panel --db repo.cards.sqlite --config repo.checks.json`. Open the
local address it prints and select T-12. Keep a separate terminal in the same
directory. Do not explain any panel controls. Reset the timer.

## Session

- Minutes 0–2. Read aloud: “A progress label should show 0% if none of the tasks
  are done. If there is no measurement it should say ‘no data’. Check whether
  this delivery meets both requirements. Think aloud if you like.”
- Minutes 2–5. The participant checks the initial card and explains why it cannot
  be accepted. Record the first click and the explanation verbatim.
- Minutes 5–10. Say “A revised delivery is here” and run
  `git -C repo switch fix`. Ask the participant to check the revision and
  decide whether to accept. The owner’s review is intentional. Record whether
  they looked at the diff before deciding.
- Minutes 10–12. Run `git -C repo switch main`. Ask whether the old decision
  still applies and how the participant knows.
- Minutes 12–15. Ask the five questions below, then stop the server.

Record any hint, including pointing at a button. The two facilitator revision
switches are part of the exercise. A participant succeeds without help if they
find the failing criterion, explain the cause, check and accept the fix, and
recognize the stale decision within 12 minutes without hints. Target: four of
five. Report observations even if the target is missed.

## Five questions

1. What did you expect your first click to do?
2. Which piece of evidence explained the first failure?
3. What convinced you that the revised delivery was safe to accept?
4. Why did the earlier decision stop applying?
5. What would you rename or move first?

## Recording sheet

| ID | First click | Time to explanation | Time to acceptance | Understood stale decision? | Where stuck | Hints | Independent success? |
| --- | --- | --- | --- | --- | --- | --- | --- |
| 01 | | | | | | | |
| 02 | | | | | | | |
| 03 | | | | | | | |
| 04 | | | | | | | |
| 05 | | | | | | | |

Attach one line per answer under the participant number. Mark unfinished steps
“not reached” and record elapsed time to the last completed step.
