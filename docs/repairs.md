# Project repair history

In Investigate open Project repairs and cost. A project groups cards registered at the same checkout path in one database. Record one return for a requested revision, one rejected entry per discarded hypothesis, or a repair with an optional finished run number from this card. Choose a short, consistent reason across cards. Reuse the reference on the same card to correct a record, or choose void to exclude it. Older observations remain available in history. Display totals, inspect the reasons for private data, then copy locally for handoff.

```text
ad-build-log investigate --db demo.cards.sqlite BOOK record --event return --ref R1 --reason rebooking
ad-build-log investigate --db demo.cards.sqlite BOOK record --event rejected --ref H1 --reason timezone
ad-build-log investigate --db demo.cards.sqlite BOOK record --event repair --ref F1 --reason rebooking
ad-build-log investigate --db demo.cards.sqlite BOOK project
```

Add `--run 3` to a repair only if run 3 belongs to this task. Explicit links keep unrelated work out of repair costs. Each run is counted once even if it fixed several issues. Recorded charges remain separate by currency. USD estimates use current card prices for uncharged usage. Included usage, missing prices and repairs without a linked run are separate. This is a cost attribution, not an invoice. Counts by reason reflect the latest entries. Check categories count distinct attempts per reason independently. An absence of records says nothing about work outside the panel.

No new MCP rights. Recording a repair does not accept the task.
