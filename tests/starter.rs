use std::path::Path;
use std::process::Command;

fn compare(target: &str) -> (i32, String) {
    let fixtures = Path::new(env!("CARGO_MANIFEST_DIR")).join("fixtures");
    let output = Command::new(env!("CARGO_BIN_EXE_erp-cutover-lab"))
        .arg(fixtures.join("source"))
        .arg(fixtures.join(target))
        .output()
        .expect("run starter CLI");
    assert!(output.stderr.is_empty(), "{:?}", output.stderr);
    (
        output.status.code().expect("program exit status"),
        String::from_utf8(output.stdout).expect("UTF-8 output"),
    )
}

#[test]
fn aligned_snapshots_have_the_same_totals() {
    let (status, stdout) = compare("target-aligned");
    assert_eq!(status, 0);
    assert!(stdout.contains("open_minor=265000"));
    assert!(stdout.contains("open_delta_minor=0"));
    assert!(stdout.contains("result=aggregate_match"));
}

#[test]
fn missing_allocation_raises_the_open_balance() {
    let (status, stdout) = compare("target-incomplete");
    assert_eq!(status, 1);
    assert!(stdout.contains("target currency=ZAR invoices=4 allocations=3 billed_minor=330000 applied_minor=55000 open_minor=275000"));
    assert!(stdout.contains("open_delta_minor=10000"));
    assert!(stdout.contains("result=aggregate_mismatch"));
}

#[test]
fn swapped_payments_reproduce_the_limit_of_aggregate_checks() {
    let (aligned_status, aligned_output) = compare("target-aligned");
    let (swapped_status, swapped_output) = compare("target-swapped");
    assert_eq!(aligned_status, 0);
    assert_eq!(swapped_status, 0);
    assert_eq!(aligned_output, swapped_output);
}
