# ERP Cutover Lab roadmap

The backend cutover workflow now runs offline against the supplied synthetic records. Each target case receives its own fail-closed sign-off decision. The default selected case is the aligned target; the swapped and incomplete targets remain deliberate negative examples.

1. **Import the source snapshot — complete.** Read all supplied QBO-shaped JSON pages, validate per-entity page sequence, IDs, customer and invoice links, decimal-to-cent conversion, payment splits and invoice balances. Compare the imported snapshot with the normalised source fixtures and expected balances. Pin the source cutoff in the evidence report.
2. **Reconcile allocations — complete.** Rust maps source customers and invoices through the reviewed crosswalks and compares every target allocation. It reports the exact swapped payments `2001` and `2002`, the missing R100.00 leg of split payment `2003`, invoice balance differences and mapping issues. Aggregate totals remain visible alongside transaction findings.
3. **Apply the late payment — complete.** Python standard-library orchestration stages payment `2004` durably in SQLite with source identity, version and payload hash checks. Application and invoice balance update share one transaction. A replay is idempotent. Real subprocess termination checks cover both before and after commit, followed by restart and reprocessing.
4. **Review and export — complete for the supplied workflow.** The workflow exports versioned JSON evidence and a human-readable report with the cutoff, amounts, reviewed mapping pairs, issues, allocation records, durable apply result and sign-off blockers. `scripts/render_review.py` creates a standalone browser review from the JSON contract. A failed run replaces the latest approval with a blocked evidence report.

After the supplied workflow is reviewed, follow-on scope is revised payments, unapplied cash and credit documents. Production integrations remain out of scope.
