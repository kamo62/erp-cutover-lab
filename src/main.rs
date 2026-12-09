use std::collections::{HashMap, HashSet};
use std::env;
use std::fs;
use std::path::Path;
use std::process::ExitCode;

const INVOICES: &str = "invoice_id\tcustomer_id\tcurrency\ttotal_minor";
const ALLOCATIONS: &str = "payment_ref\tcustomer_id\tinvoice_id\tamount_minor";

struct Invoice {
    customer: String,
    total: u64,
    applied: u64,
}

#[derive(PartialEq, Eq)]
struct Snapshot {
    invoices: usize,
    allocations: usize,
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
            self.invoices, self.allocations, self.billed, self.applied, self.open()
        );
    }
}

fn rows(path: &Path, header: &str) -> Result<Vec<(String, [String; 4])>, String> {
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
            let fields: [String; 4] = values
                .try_into()
                .map_err(|_| format!("{location}: expected four fields"))?;
            if fields.iter().any(|value| value.trim().is_empty()) {
                return Err(format!("{location}: fields must be non-empty"));
            }
            Ok((location, fields))
        })
        .collect()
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
    let mut invoices = HashMap::new();
    let mut billed = 0;
    for (location, [id, customer, currency, total]) in
        rows(&directory.join("invoices.tsv"), INVOICES)?
    {
        if currency != "ZAR" {
            return Err(format!("{location}: only ZAR is supported"));
        }
        let total = amount(&total, &location)?;
        let invoice = Invoice {
            customer,
            total,
            applied: 0,
        };
        if invoices.insert(id, invoice).is_some() {
            return Err(format!("{location}: duplicate invoice ID"));
        }
        billed = add(billed, total, &location)?;
    }

    let mut payments = HashSet::new();
    let mut applied = 0;
    for (location, [payment, customer, invoice_id, value]) in
        rows(&directory.join("allocations.tsv"), ALLOCATIONS)?
    {
        let invoice = invoices
            .get_mut(&invoice_id)
            .ok_or_else(|| format!("{location}: invoice {invoice_id} is missing"))?;
        if customer != invoice.customer {
            return Err(format!(
                "{location}: allocation customer differs from invoice customer"
            ));
        }
        if !payments.insert((payment, invoice_id)) {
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
    }

    Ok(Snapshot {
        invoices: invoices.len(),
        allocations: payments.len(),
        billed,
        applied,
    })
}

fn run() -> Result<ExitCode, String> {
    let args: Vec<_> = env::args_os().skip(1).collect();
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
    if source == target {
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
