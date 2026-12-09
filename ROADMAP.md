# ERP Cutover Lab roadmap

The working starter parses local snapshots, validates their links and compares aggregate counts and money. The next milestone is a cutover that finance can sign off using transaction-level evidence.

1. **Import the source snapshot.** Read the API-shaped JSON from disk and pin the cutoff. Validate the page sequence, record identity, payment splits and the conversion from decimal money to integer cents. Record incomplete pages, ambiguous customer matches and missing invoices as issues. Check the result against the supplied normalised snapshot.
2. **Reconcile the allocation.** Align source and target customers and invoices using the reviewed crosswalks. Show each missing, unexpected or changed allocation with the payment reference, both invoice IDs and the amount. Add acceptance checks for the two exact errors in the swapped case and the missing R100 split in the incomplete case. Keep the balanced summary visible so the reviewer can see both checks.
3. **Apply the late payment to local staging.** Journal progress durably and key the applied transaction by source identity and version. Interrupt once before recording the transaction and once after recording it but before responding. Restart in both cases, reprocess the same input and check that the target ends at R2,530.00 with payment `2004` applied once. Verify the updated source invoice balance against the staged allocations.
4. **Review and export.** Add a small local review surface with drill-down from the total to each affected invoice and payment. An unresolved mapping or allocation blocks sign-off. Export the cutoff, reviewed mappings, exception details, and exact source and target totals.

Start with the supplied ZAR cases, then add revised payments, unapplied cash and credit documents after the first workflow passes.
