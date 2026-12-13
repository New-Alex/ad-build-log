# Acceptance history

Back up the database with the panel closed before upgrading. Opening an older database records a baseline for existing rows. The migration notice means earlier history cannot be authenticated. The application hashes each event together with the previous digest on that card. A check compares the latest recorded value to the underlying row. The chain covers card records, decisions, checks, review messages, spending records and delivery history. Files on disk, caches, session routing and transient UI events are outside this chain. Keep a signed or separately stored export if you need an independent anchor. Do not use an older application to write to an upgraded database.

Run verify-history without an ID to check all cards. Certificate verification compares the entire JSON with a fresh export. A changed checkout, new review or updated price can make an old export differ. A difference alone does not show malicious editing.

## Optional delivery to GitHub

By default no write is attempted. In your trusted external check configuration add this top-level key only for a PR you control:

```json
{"github":{"pr":"owner/project#42","comment":true,"check_run":true}}
```

If omitted, the target can come from a single PR criterion. The panel checks for a clean checkout and matches the local commit to the PR head. A new decision is committed locally first. The short Markdown receipt contains criterion IDs, statuses and version hashes. Local transcripts and credentials are excluded. Review the target before enabling this on a shared configuration. GitHub permissions for check runs may require an authorized GitHub App. An error appears under History. Retry with the publish-certificate command and the card ID after checking the remote state. Delivery reuses saved remote IDs in this database. If a remote write succeeds but the reply is lost, inspect the PR before retrying.
