# ERP Cutover Lab

An offline Rust starter for checking customer receivables during an ERP migration. A finance reviewer needs to know whether every payment reached the right invoice and whether late transactions were applied once. The starter runs an aggregate check over two staged exports and gives you a fixture where that check passes despite two misallocated payments.

## Run offline

From the project root, using the installed Rust toolchain:

```sh
cargo test --offline --locked
cargo run --offline --locked -- fixtures/source fixtures/target-aligned
cargo run --offline --locked -- fixtures/source fixtures/target-swapped
cargo run --offline --locked -- fixtures/source fixtures/target-incomplete
```

The aligned and swapped targets both report **R2,650.00** outstanding and `aggregate_match`. Payment refs `2001` and `2002` are attached to each other's invoices in the swapped target. The incomplete target reports **R2,750.00** outstanding and exits with status 1. Invalid input exits with status 2. An aggregate match covers record counts and totals only. It is insufficient for cutover sign-off.

The project ships original synthetic API-shaped JSON, normalised TSVs and expected results. The CLI uses the TSVs directly. It has zero external Rust dependencies.

- [Input contract and fixtures](docs/INPUTS.md)
- [Next build and acceptance checks](ROADMAP.md)
- [MIT licence](LICENSE)
