# Local Benchmark candidate export (POLA-195)

```sh
umask 077
evolis trajectory export-benchmark --profile-root /path/to/profile \
  --run-id <run-id> > candidate.json
```

Use an existing Profile and a 32-character lowercase hexadecimal Evolis Run ID with v1 SQLite trajectory events. `--profile` also accepts a Hermes Profile name. The command reads one Run and writes one `evolis.benchmark_candidate/v1` JSON document to stdout. It does not open requirement snapshots, event blobs, or legacy JSONL; does not initialize or migrate the trajectory database; and does not perform any Git or GitHub operation. Check the exit status before using the file: shell redirection itself may truncate or create it even when export fails.

The candidate includes only asset fingerprints and chronological observations (event type, relative milliseconds, optional duration, error class and friction code). It omits repository and Run identifiers, absolute timestamps, asset references, free-text payloads, decisions, account/model labels and credential metadata. This is a draft, not the hosted R2 Benchmark format or a replay input. The legacy `export-case`/`export` comparison artifact and the POLA-219 `export-friction` Dataset are separate and unchanged.

**Operator boundary.** Run this locally as an operator already authorized to read the Profile vault and selected Run. The CLI uses the existing vault's exact-scope list/read APIs for Profile and Run values, including shadowed values. If the Run has project-scoped credentials, pass `--project <project-key>` after verifying the Run belongs to that project. The CLI does not infer or verify project ownership. Do not run concurrently with vault maintenance. Credential values are not accepted as arguments or included in output. Failure to open an existing vault, resolve an enumerated entry, read the Run, or complete redaction yields no document and a generic error. An absent vault contributes no literals; regex redaction still runs.

The exact pass erases current, nonempty vault values from strings and keys. The regex pass masks strings and keys that match common token forms, credential labels, private keys and sensitive local paths. Key collisions abort the export instead of silently overwriting fields. This does not find historical/rotated secrets, credentials outside the selected vault scopes, encodings of known values, or every private string. Timing, event sequences and fingerprints may identify a Run even after redaction. Review the staged file before any use outside the Profile; this command never publishes it.
