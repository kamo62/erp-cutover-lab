# Cutover evidence report

`cargo run --offline --locked -- cutover` writes `target/cutover-report.json` and the matching text output `target/cutover-report.txt`. The default browser review command is:

```sh
python3 scripts/render_review.py target/cutover-report.json target/cutover-review.html
```

The JSON is UTF-8, uses schema version `1.0`, and stores every monetary value as integer ZAR cents. `cutoff_utc` is the source snapshot cutoff; `generated_at_utc` is the export time.

## Successful workflow fields

- `workflow_status`: `complete`.
- `import`: `status`, source entity counts, `billed_minor`, `applied_minor`, `open_minor`, imported `invoices`, imported `allocations`, and `issues`.
- `crosswalks.customers`: all reviewed pairs as `{source_customer_id, target_customer_id}`.
- `crosswalks.invoices`: all reviewed pairs as `{source_invoice_id, target_invoice_id}`.
- `cases`: one record for each of `target-aligned`, `target-swapped`, and `target-incomplete`. Each includes the target summary, `open_delta_minor`, `mapping_issues`, `invoice_issues`, every `allocation_records` row, the subset `allocation_issues`, and its fail-closed `signoff`.
- `late_payment`: source identity and version, payload hash, source and target links, amount, `applied_count`, replay result, invoice and total open balances, late-event reconciliation and the before/after-commit subprocess recovery results.
- `signoff`: selected target, `decision` (`approved` or `blocked`), `eligible`, and `blockers`.
- `report_path`: the JSON file's absolute path.
- `workflow_issues`: workflow-level failures; it is empty after a successful run.

Each allocation record has `payment_ref`, `status` (`matched`, `changed`, `missing`, or `unexpected`), `expected`, and `actual`. Both allocation sides contain `customer_id`, `invoice_id`, and `amount_minor`; an absent side is JSON `null`. Invoice issues include source and target invoice IDs, a status, and expected/actual invoice amount records. Mapping issues include a kind, source and target IDs where available, and a message.

## Failed workflow fields

The runner first atomically replaces the latest report with blocked, `workflow_status: "running"` evidence. If input validation fails, it replaces that with a blocked report containing the selected target, `cutoff_utc: null`, `import.status: "blocked"`, and a `SOURCE_IMPORT_FAILED` entry in `import.issues`; `signoff.decision` is `blocked`, `eligible` is false, and `signoff.blockers` contains `source_import_failed`. `cases` is `{}` and `late_payment` is `null` until those stages have completed. A later workflow failure uses `workflow_issues` and the same blocked sign-off shape. This prevents a failed rerun from leaving an older approved report at the latest path.

The renderer must tolerate absent case and late-payment evidence in a blocked report. The staging database at `.cutover/state.sqlite3` is durable across workflow process restarts; report, text and HTML outputs under `target/` are generated artifacts.
