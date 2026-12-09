# ERP Cutover Lab

An offline receivables cutover workflow for the supplied QuickBooks Online shaped fixtures. Rust owns snapshot validation and transaction-level reconciliation. A Python standard-library runner imports JSON, stages a late payment in SQLite, exercises restart recovery and exports structured evidence. There are no external Rust or Python dependencies, production integrations or network downloads.

## Run the workflow

From the project root:

```sh
cargo test --offline --locked
python3 -m unittest scripts.test_cutover
cargo run --offline --locked -- cutover
```

The workflow imports the paged JSON under `fixtures/qbo/`, checks page sequence, entity identity and links, exact integer cents, split payment legs and invoice balances against the original normalised fixtures. It reconciles all three target snapshots using the reviewed crosswalks. The report identifies the two swapped allocations (`2001`, `2002`) and the missing R100.00 split for payment `2003`.

The supplied late payment `2004` is staged and applied transactionally. Replaying it leaves one allocation. Separate subprocess checks terminate before commit and after commit, then restart and reprocess the event. The default sign-off target is `target-aligned`; select another target to see a fail-closed decision:

```sh
cargo run --offline --locked -- cutover --target target-swapped
cargo run --offline --locked -- cutover --target target-incomplete
```

Blocked sign-off exits with status 1. Invalid or inconsistent inputs exit with status 2. The workflow keeps its durable staging database at `.cutover/state.sqlite3`, writes JSON evidence to `target/cutover-report.json`, and writes the human-readable report beside it as `target/cutover-report.txt`. Use `--state` and `--report` to choose other paths.

Render the JSON evidence as a standalone browser review:

```sh
python3 scripts/render_review.py target/cutover-report.json target/cutover-review.html
```

The JSON contract is documented in [Report schema](docs/REPORT.md). The original two-directory aggregate CLI remains available and retains its existing output and exit codes:

```sh
cargo run --offline --locked -- fixtures/source fixtures/target-aligned
cargo run --offline --locked -- fixtures/source fixtures/target-swapped
cargo run --offline --locked -- fixtures/source fixtures/target-incomplete
```

An aggregate match alone is not sufficient for sign-off. See [Input contract and fixtures](docs/INPUTS.md) and [Roadmap](ROADMAP.md).

- [MIT licence](LICENSE)
