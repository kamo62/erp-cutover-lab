# Inputs and reference results

All records were created for this project. Currency is ZAR and normalised amounts are positive integer cents. IDs are synthetic and are unique within the applicable source and entity type. Return and credit transactions are outside the starter schema.

## Source payloads

The files under `fixtures/qbo/` represent the subset used from QuickBooks Online Accounting API v3. There are two invoice pages at synthetic positions 1 and 3. Each fixture page holds two invoices. The fixtures preserve the source IDs and contain these fields:

| Entity | Used fields |
| --- | --- |
| Customer | `Id`, `DisplayName`, `Active`, `CurrencyRef.value` |
| Invoice | `Id`, `CustomerRef.value`, `CurrencyRef.value`, `TotalAmt`, `Balance`, `SyncToken` |
| Payment | `Id`, `CustomerRef.value`, `CurrencyRef.value`, `TotalAmt`, `UnappliedAmt`, `SyncToken`, `Line[].Amount`, `Line[].LinkedTxn[].TxnId`, `Line[].LinkedTxn[].TxnType` |

The referenced source uses `GET /v3/company/{realmId}/query` with separate entity queries and `STARTPOSITION` and `MAXRESULTS`. The example cutoff is 16:00 UTC on 31 January 2026. The late-payment fixture models the `Invoice,Payment` delta returned by `GET /v3/company/{realmId}/cdc` at 16:20 UTC. The fixture covers a single application per payment line and one invoice link per line. The Rust baseline reads the supplied normalised files. The JSON provides the contract for writing the importer in the next build. [Intuit query contract](https://static.developer.intuit.com/output_html/qbo/docs/learn/explore-the-quickbooks-online-api/data-queries.html) · [Intuit payment contract](https://developer.intuit.com/app/developer/qbo/docs/api/accounting/all-entities/Payment) · [Intuit CDC contract](https://static.developer.intuit.com/output_html/qbo/docs/learn/explore-the-quickbooks-online-api/change-data-capture.html)

## Normalised snapshot

Each source or target directory has two UTF-8 tab-separated files. They use a header followed by one row per record. Use currency `ZAR`.

- `invoices.tsv` has `invoice_id`, `customer_id`, `currency` and `total_minor`.
- `allocations.tsv` has `payment_ref`, `customer_id`, `invoice_id` and `amount_minor`. The target preserves the original payment reference. Each pair of payment reference and invoice ID is unique. A payment can be split across separate invoice rows.
- The customer and invoice map files are reviewed crosswalks for comparing distinct source and target IDs. They are fixtures for the next build.

## Hand-worked answers

`fixtures/expected.json` contains the exact amounts and the expected allocation errors for every case.

| Case | Outstanding | What must be accounted for |
| --- | ---: | --- |
| Aligned target | R2,650.00 | All four allocations point to the expected invoices. |
| Swapped target | R2,650.00 | Two R250 allocations were exchanged. Every customer and invoice still has the same balance. The target payment references identify the mismatch. |
| Incomplete target | R2,750.00 | One R100 leg of split payment `2003` is missing. |
| Late payment | R2,530.00 | Apply payment `2004` of R120 to target invoice `T-I04` once. That invoice then has R630 outstanding. |

Payment `2004` and the updated invoice balance describe the same transaction. Treat the invoice balance as a check on the staged allocation, so both records cannot reduce receivables independently.
