use std::collections::{BTreeMap, BTreeSet, HashMap, HashSet};
use std::env;
use std::fs;
use std::path::Path;
use std::process::{Command, ExitCode};

const INVOICES: &str = "invoice_id\tcustomer_id\tcurrency\ttotal_minor";
const ALLOCATIONS: &str = "payment_ref\tcustomer_id\tinvoice_id\tamount_minor";
const CUSTOMER_MAP: &str = "source_customer_id\ttarget_customer_id";
const INVOICE_MAP: &str = "source_invoice_id\ttarget_invoice_id";

#[derive(Clone)]
struct Invoice {
    customer: String,
    currency: String,
    total: u64,
    applied: u64,
}

#[derive(Clone, Debug, PartialEq, Eq, PartialOrd, Ord)]
struct Allocation {
    payment: String,
    customer: String,
    invoice: String,
    amount: u64,
}

struct Snapshot {
    invoices: BTreeMap<String, Invoice>,
    allocations: Vec<Allocation>,
    billed: u64,
    applied: u64,
}

impl Snapshot {
    fn open(&self) -> u64 {
        self.billed - self.applied
    }

    fn print(&self, label: &str) {
        println!(
            "{label} currency=ZAR invoices={} allocations={} billed_minor={} applied_minor={} open_minor={}",
            self.invoices.len(),
            self.allocations.len(),
            self.billed,
            self.applied,
            self.open()
        );
    }
}

fn rows(path: &Path, header: &str) -> Result<Vec<(String, Vec<String>)>, String> {
    let text = fs::read_to_string(path).map_err(|error| format!("{}: {error}", path.display()))?;
    let mut lines = text.lines();
    if lines.next() != Some(header) {
        return Err(format!("{}: unexpected TSV header", path.display()));
    }

    lines
        .enumerate()
        .map(|(index, line)| {
            let location = format!("{}:{}", path.display(), index + 2);
            let values: Vec<_> = line.split('\t').map(str::to_owned).collect();
            if values.iter().any(|value| value.trim().is_empty()) {
                return Err(format!("{location}: fields must be non-empty"));
            }
            Ok((location, values))
        })
        .collect()
}

fn fields<const N: usize>(values: Vec<String>, location: &str) -> Result<[String; N], String> {
    values
        .try_into()
        .map_err(|_| format!("{location}: expected {N} fields"))
}

fn amount(text: &str, location: &str) -> Result<u64, String> {
    text.parse::<u64>()
        .ok()
        .filter(|amount| *amount > 0)
        .ok_or_else(|| format!("{location}: expected a positive integer amount in cents"))
}

fn add(left: u64, right: u64, location: &str) -> Result<u64, String> {
    left.checked_add(right)
        .ok_or_else(|| format!("{location}: amount exceeds the supported range"))
}

fn read_snapshot(directory: &Path) -> Result<Snapshot, String> {
    let mut invoices = BTreeMap::new();
    let mut billed = 0;
    for (location, values) in rows(&directory.join("invoices.tsv"), INVOICES)? {
        let [id, customer, currency, total] = fields::<4>(values, &location)?;
        if currency != "ZAR" {
            return Err(format!("{location}: only ZAR is supported"));
        }
        let total = amount(&total, &location)?;
        let invoice = Invoice {
            customer,
            currency,
            total,
            applied: 0,
        };
        if invoices.insert(id, invoice).is_some() {
            return Err(format!("{location}: duplicate invoice ID"));
        }
        billed = add(billed, total, &location)?;
    }

    let mut allocation_keys = HashSet::new();
    let mut allocations = Vec::new();
    let mut applied = 0;
    for (location, values) in rows(&directory.join("allocations.tsv"), ALLOCATIONS)? {
        let [payment, customer, invoice_id, value] = fields::<4>(values, &location)?;
        let invoice = invoices
            .get_mut(&invoice_id)
            .ok_or_else(|| format!("{location}: invoice {invoice_id} is missing"))?;
        if customer != invoice.customer {
            return Err(format!(
                "{location}: allocation customer differs from invoice customer"
            ));
        }
        if !allocation_keys.insert((payment.clone(), invoice_id.clone())) {
            return Err(format!(
                "{location}: duplicate payment-to-invoice allocation"
            ));
        }
        let value = amount(&value, &location)?;
        invoice.applied = add(invoice.applied, value, &location)?;
        if invoice.applied > invoice.total {
            return Err(format!("{location}: allocations exceed the invoice total"));
        }
        applied = add(applied, value, &location)?;
        allocations.push(Allocation {
            payment,
            customer,
            invoice: invoice_id,
            amount: value,
        });
    }

    allocations.sort();
    Ok(Snapshot {
        invoices,
        allocations,
        billed,
        applied,
    })
}

fn read_crosswalk(path: &Path, header: &str) -> Result<HashMap<String, String>, String> {
    let mut source_to_target = HashMap::new();
    let mut targets = HashSet::new();
    for (location, values) in rows(path, header)? {
        let [source, target] = fields::<2>(values, &location)?;
        if source_to_target.insert(source, target.clone()).is_some() {
            return Err(format!(
                "{location}: duplicate source ID in reviewed crosswalk"
            ));
        }
        if !targets.insert(target) {
            return Err(format!(
                "{location}: target ID appears more than once in reviewed crosswalk"
            ));
        }
    }
    Ok(source_to_target)
}

fn json_string(value: &str) -> String {
    let mut escaped = String::with_capacity(value.len() + 2);
    escaped.push('"');
    for character in value.chars() {
        match character {
            '"' => escaped.push_str("\\\""),
            '\\' => escaped.push_str("\\\\"),
            '\n' => escaped.push_str("\\n"),
            '\r' => escaped.push_str("\\r"),
            '\t' => escaped.push_str("\\t"),
            character if character <= '\u{1f}' => {
                escaped.push_str(&format!("\\u{:04x}", character as u32));
            }
            character => escaped.push(character),
        }
    }
    escaped.push('"');
    escaped
}

fn json_option_string(value: Option<&str>) -> String {
    value.map(json_string).unwrap_or_else(|| "null".into())
}

fn json_invoice(id: &str, invoice: &Invoice) -> String {
    format!(
        "{{\"invoice_id\":{},\"customer_id\":{},\"currency\":{},\"total_minor\":{},\"applied_minor\":{},\"open_minor\":{}}}",
        json_string(id),
        json_string(&invoice.customer),
        json_string(&invoice.currency),
        invoice.total,
        invoice.applied,
        invoice.total - invoice.applied
    )
}

fn json_allocation(value: &Allocation) -> String {
    format!(
        "{{\"payment_ref\":{},\"customer_id\":{},\"invoice_id\":{},\"amount_minor\":{}}}",
        json_string(&value.payment),
        json_string(&value.customer),
        json_string(&value.invoice),
        value.amount
    )
}

fn json_snapshot(snapshot: &Snapshot) -> String {
    let invoices = snapshot
        .invoices
        .iter()
        .map(|(id, invoice)| json_invoice(id, invoice))
        .collect::<Vec<_>>()
        .join(",");
    let allocations = snapshot
        .allocations
        .iter()
        .map(json_allocation)
        .collect::<Vec<_>>()
        .join(",");
    format!(
        "{{\"currency\":\"ZAR\",\"invoice_count\":{},\"allocation_count\":{},\"billed_minor\":{},\"applied_minor\":{},\"open_minor\":{},\"invoices\":[{}],\"allocations\":[{}]}}",
        snapshot.invoices.len(),
        snapshot.allocations.len(),
        snapshot.billed,
        snapshot.applied,
        snapshot.open(),
        invoices,
        allocations
    )
}

#[derive(Clone)]
struct MappingIssue {
    kind: &'static str,
    source_id: Option<String>,
    target_id: Option<String>,
    message: String,
}

impl MappingIssue {
    fn json(&self) -> String {
        format!(
            "{{\"kind\":{},\"source_id\":{},\"target_id\":{},\"message\":{}}}",
            json_string(self.kind),
            json_option_string(self.source_id.as_deref()),
            json_option_string(self.target_id.as_deref()),
            json_string(&self.message)
        )
    }
}

#[derive(Clone)]
struct AllocationRecord {
    payment: String,
    status: &'static str,
    expected: Option<Allocation>,
    actual: Option<Allocation>,
}

impl AllocationRecord {
    fn json(&self) -> String {
        format!(
            "{{\"payment_ref\":{},\"status\":{},\"expected\":{},\"actual\":{}}}",
            json_string(&self.payment),
            json_string(self.status),
            self.expected
                .as_ref()
                .map(json_allocation)
                .unwrap_or_else(|| "null".into()),
            self.actual
                .as_ref()
                .map(json_allocation)
                .unwrap_or_else(|| "null".into())
        )
    }
}

fn allocation_cmp(left: &Allocation, right: &Allocation) -> std::cmp::Ordering {
    left.cmp(right)
}

fn compare_allocations(expected: Vec<Allocation>, actual: &[Allocation]) -> Vec<AllocationRecord> {
    let mut expected = expected;
    let mut actual = actual.to_vec();
    expected.sort_by(allocation_cmp);
    actual.sort_by(allocation_cmp);

    let mut expected_used = vec![false; expected.len()];
    let mut actual_used = vec![false; actual.len()];
    let mut records = Vec::new();

    for (expected_index, expected_row) in expected.iter().enumerate() {
        if let Some((actual_index, _)) =
            actual
                .iter()
                .enumerate()
                .find(|(actual_index, actual_row)| {
                    !actual_used[*actual_index] && *actual_row == expected_row
                })
        {
            expected_used[expected_index] = true;
            actual_used[actual_index] = true;
            records.push(AllocationRecord {
                payment: expected_row.payment.clone(),
                status: "matched",
                expected: Some(expected_row.clone()),
                actual: Some(actual[actual_index].clone()),
            });
        }
    }

    let mut expected_by_payment: BTreeMap<String, Vec<Allocation>> = BTreeMap::new();
    let mut actual_by_payment: BTreeMap<String, Vec<Allocation>> = BTreeMap::new();
    for (index, row) in expected.into_iter().enumerate() {
        if !expected_used[index] {
            expected_by_payment
                .entry(row.payment.clone())
                .or_default()
                .push(row);
        }
    }
    for (index, row) in actual.into_iter().enumerate() {
        if !actual_used[index] {
            actual_by_payment
                .entry(row.payment.clone())
                .or_default()
                .push(row);
        }
    }

    let payment_refs: BTreeSet<_> = expected_by_payment
        .keys()
        .chain(actual_by_payment.keys())
        .cloned()
        .collect();
    for payment in payment_refs {
        let expected_rows = expected_by_payment.remove(&payment).unwrap_or_default();
        let actual_rows = actual_by_payment.remove(&payment).unwrap_or_default();
        let paired = expected_rows.len().min(actual_rows.len());
        for index in 0..paired {
            records.push(AllocationRecord {
                payment: payment.clone(),
                status: "changed",
                expected: Some(expected_rows[index].clone()),
                actual: Some(actual_rows[index].clone()),
            });
        }
        for row in expected_rows.into_iter().skip(paired) {
            records.push(AllocationRecord {
                payment: payment.clone(),
                status: "missing",
                expected: Some(row),
                actual: None,
            });
        }
        for row in actual_rows.into_iter().skip(paired) {
            records.push(AllocationRecord {
                payment: payment.clone(),
                status: "unexpected",
                expected: None,
                actual: Some(row),
            });
        }
    }
    records.sort_by(|left, right| {
        left.payment
            .cmp(&right.payment)
            .then_with(|| {
                left.expected
                    .as_ref()
                    .or(left.actual.as_ref())
                    .cmp(&right.expected.as_ref().or(right.actual.as_ref()))
            })
            .then_with(|| left.status.cmp(right.status))
    });
    records
}

fn json_invoice_record(
    source_id: &str,
    target_id: Option<&str>,
    expected: Option<&Invoice>,
    actual: Option<&Invoice>,
    status: &str,
) -> String {
    let json_side = |id: Option<&str>, invoice: Option<&Invoice>| match (id, invoice) {
        (Some(id), Some(invoice)) => json_invoice(id, invoice),
        _ => "null".into(),
    };
    format!(
        "{{\"source_invoice_id\":{},\"target_invoice_id\":{},\"status\":{},\"expected\":{},\"actual\":{}}}",
        json_string(source_id),
        json_option_string(target_id),
        json_string(status),
        json_side(Some(source_id), expected),
        json_side(target_id, actual)
    )
}

fn reconcile(
    source: &Snapshot,
    target: &Snapshot,
    customer_map: &HashMap<String, String>,
    invoice_map: &HashMap<String, String>,
) -> String {
    let mut mapping_issues = Vec::new();
    let mut invoice_issues = Vec::new();
    let mut expected_allocations = Vec::new();
    let mut used_customer_map = HashSet::new();
    let mut used_invoice_map = HashSet::new();

    for (source_id, source_invoice) in &source.invoices {
        let Some(target_customer) = customer_map.get(&source_invoice.customer) else {
            mapping_issues.push(MappingIssue {
                kind: "missing_customer_mapping",
                source_id: Some(source_invoice.customer.clone()),
                target_id: None,
                message: "source invoice customer has no reviewed target mapping".into(),
            });
            continue;
        };
        used_customer_map.insert(source_invoice.customer.clone());
        let Some(target_id) = invoice_map.get(source_id) else {
            mapping_issues.push(MappingIssue {
                kind: "missing_invoice_mapping",
                source_id: Some(source_id.clone()),
                target_id: None,
                message: "source invoice has no reviewed target mapping".into(),
            });
            invoice_issues.push(json_invoice_record(
                source_id,
                None,
                Some(source_invoice),
                None,
                "missing",
            ));
            continue;
        };
        used_invoice_map.insert(source_id.clone());
        let Some(target_invoice) = target.invoices.get(target_id) else {
            mapping_issues.push(MappingIssue {
                kind: "mapped_target_invoice_missing",
                source_id: Some(source_id.clone()),
                target_id: Some(target_id.clone()),
                message: "reviewed target invoice is absent from the target snapshot".into(),
            });
            invoice_issues.push(json_invoice_record(
                source_id,
                Some(target_id),
                Some(source_invoice),
                None,
                "missing",
            ));
            continue;
        };
        if target_invoice.customer != *target_customer {
            mapping_issues.push(MappingIssue {
                kind: "invoice_customer_mapping_mismatch",
                source_id: Some(source_id.clone()),
                target_id: Some(target_id.clone()),
                message: "mapped target invoice belongs to a different target customer".into(),
            });
            invoice_issues.push(json_invoice_record(
                source_id,
                Some(target_id),
                Some(source_invoice),
                Some(target_invoice),
                "customer_mismatch",
            ));
        } else if source_invoice.total != target_invoice.total
            || source_invoice.applied != target_invoice.applied
        {
            invoice_issues.push(json_invoice_record(
                source_id,
                Some(target_id),
                Some(source_invoice),
                Some(target_invoice),
                "amount_mismatch",
            ));
        }
    }

    for source_customer in customer_map.keys() {
        if !used_customer_map.contains(source_customer) {
            mapping_issues.push(MappingIssue {
                kind: "unused_customer_mapping",
                source_id: Some(source_customer.clone()),
                target_id: customer_map.get(source_customer).cloned(),
                message: "reviewed customer mapping is not used by the source snapshot".into(),
            });
        }
    }
    for source_invoice in invoice_map.keys() {
        if !source.invoices.contains_key(source_invoice) {
            mapping_issues.push(MappingIssue {
                kind: "unused_invoice_mapping",
                source_id: Some(source_invoice.clone()),
                target_id: invoice_map.get(source_invoice).cloned(),
                message: "reviewed invoice mapping is not used by the source snapshot".into(),
            });
        }
    }

    let mapped_customers: HashSet<_> = customer_map.values().collect();
    for (target_id, target_invoice) in &target.invoices {
        if !invoice_map.values().any(|mapped| mapped == target_id) {
            mapping_issues.push(MappingIssue {
                kind: "unmapped_target_invoice",
                source_id: None,
                target_id: Some(target_id.clone()),
                message: "target invoice has no reviewed source mapping".into(),
            });
            invoice_issues.push(json_invoice_record(
                "",
                Some(target_id),
                None,
                Some(target_invoice),
                "unexpected",
            ));
        }
        if !mapped_customers.contains(&target_invoice.customer) {
            mapping_issues.push(MappingIssue {
                kind: "unmapped_target_customer",
                source_id: None,
                target_id: Some(target_invoice.customer.clone()),
                message: "target invoice customer has no reviewed source mapping".into(),
            });
        }
    }

    for allocation in &source.allocations {
        let customer = customer_map.get(&allocation.customer);
        let invoice = invoice_map.get(&allocation.invoice);
        if let (Some(customer), Some(invoice)) = (customer, invoice) {
            expected_allocations.push(Allocation {
                payment: allocation.payment.clone(),
                customer: customer.clone(),
                invoice: invoice.clone(),
                amount: allocation.amount,
            });
        }
    }

    let allocation_records = compare_allocations(expected_allocations, &target.allocations);
    let allocation_issues: Vec<_> = allocation_records
        .iter()
        .filter(|record| record.status != "matched")
        .map(AllocationRecord::json)
        .collect();
    let open_delta = i128::from(target.open()) - i128::from(source.open());
    let signoff_eligible = mapping_issues.is_empty()
        && invoice_issues.is_empty()
        && allocation_issues.is_empty()
        && open_delta == 0;

    format!(
        "{{\"source\":{},\"target\":{},\"open_delta_minor\":{},\"mapping_issues\":[{}],\"invoice_issues\":[{}],\"allocation_records\":[{}],\"allocation_issues\":[{}],\"signoff_eligible\":{}}}",
        json_snapshot(source),
        json_snapshot(target),
        open_delta,
        mapping_issues
            .iter()
            .map(MappingIssue::json)
            .collect::<Vec<_>>()
            .join(","),
        invoice_issues.join(","),
        allocation_records
            .iter()
            .map(AllocationRecord::json)
            .collect::<Vec<_>>()
            .join(","),
        allocation_issues.join(","),
        signoff_eligible
    )
}

fn run_reconcile_json(args: &[std::ffi::OsString]) -> Result<ExitCode, String> {
    if args.len() != 4 {
        return Err("usage: erp-cutover-lab reconcile-json <source-directory> <target-directory> <customer-map.tsv> <invoice-map.tsv>".into());
    }
    let source = read_snapshot(Path::new(&args[0]))?;
    let target = read_snapshot(Path::new(&args[1]))?;
    let customer_map = read_crosswalk(Path::new(&args[2]), CUSTOMER_MAP)?;
    let invoice_map = read_crosswalk(Path::new(&args[3]), INVOICE_MAP)?;
    println!(
        "{}",
        reconcile(&source, &target, &customer_map, &invoice_map)
    );
    Ok(ExitCode::SUCCESS)
}

fn run_cutover(args: &[std::ffi::OsString]) -> Result<ExitCode, String> {
    let root = Path::new(env!("CARGO_MANIFEST_DIR"));
    let script = root.join("scripts/cutover.py");
    let engine =
        env::current_exe().map_err(|error| format!("could not locate cutover engine: {error}"))?;
    let status = Command::new("python3")
        .arg(script)
        .arg("--root")
        .arg(root)
        .arg("--engine")
        .arg(engine)
        .args(args)
        .status()
        .map_err(|error| format!("could not start Python standard-library workflow: {error}"))?;
    Ok(ExitCode::from(status.code().unwrap_or(2) as u8))
}

fn run() -> Result<ExitCode, String> {
    let args: Vec<_> = env::args_os().skip(1).collect();
    match args.first().and_then(|arg| arg.to_str()) {
        Some("reconcile-json") => return run_reconcile_json(&args[1..]),
        Some("cutover") => return run_cutover(&args[1..]),
        _ => {}
    }

    let [source, target] = args.as_slice() else {
        return Err("usage: erp-cutover-lab <source-directory> <target-directory>".into());
    };
    let source = read_snapshot(Path::new(source))?;
    let target = read_snapshot(Path::new(target))?;
    source.print("source");
    target.print("target");
    println!(
        "open_delta_minor={}",
        i128::from(target.open()) - i128::from(source.open()),
    );

    // shortcut: aggregate comparison only. Compare mappings and allocations before cutover sign-off.
    if source.billed == target.billed
        && source.applied == target.applied
        && source.invoices.len() == target.invoices.len()
        && source.allocations.len() == target.allocations.len()
    {
        println!("result=aggregate_match");
        Ok(ExitCode::SUCCESS)
    } else {
        println!("result=aggregate_mismatch");
        Ok(ExitCode::from(1))
    }
}

fn main() -> ExitCode {
    match run() {
        Ok(status) => status,
        Err(error) => {
            eprintln!("{error}");
            ExitCode::from(2)
        }
    }
}
