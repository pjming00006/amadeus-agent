# ra-app test manifests

Made-up app manifests for `tests/test_ra_app.py`. They use every manifest feature a real app uses (read and
approve verbs, option patterns, secrets, secret files, writeback files, data dirs, inputs, egress, watch,
dry-run summaries) without naming a real app, repo, service or account.

- `exampleLedger.json`: a made-up monthly ledger app (bank API sync, statement import, spreadsheet review).

`test_shipped_manifests_validate` validates these and any real manifests in `host/apps/` (there may be none).
Real manifests stay out of the tests: the public export drops them.
