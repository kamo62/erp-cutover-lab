"""Render a local reconciliation report as a standalone browser document."""

import argparse
import json
from html import escape
from pathlib import Path


def money(amount):
    sign = "-" if amount < 0 else ""
    rand, cents = divmod(abs(amount), 100)
    return f"{sign}R{rand:,}.{cents:02}"


def display(value):
    return "—" if value is None else escape(str(value))


def table(section, title, headings, rows):
    if not rows:
        return f"<h2>{display(title)}</h2><p>None recorded.</p>"
    columns = "".join(f'<th scope="col">{display(value)}</th>' for value in headings)
    body = "".join(
        "<tr>" + "".join(f"<td>{display(value)}</td>" for value in row) + "</tr>"
        for row in rows
    )
    return (
        f'<div class="table" tabindex="0" role="region" aria-labelledby="{section}">'
        f'<table><caption id="{section}">{display(title)}</caption>'
        f"<thead><tr>{columns}</tr></thead><tbody>{body}</tbody></table></div>"
    )


def allocation_rows(records):
    rows = []
    for record in records:
        sides = []
        for name in ("expected", "actual"):
            side = record[name]
            sides.extend(
                (side["invoice_id"], money(side["amount_minor"])) if side else (None, None)
            )
        rows.append((record["payment_ref"], record["status"].replace("_", " "), *sides))
    return rows


def case_review(key, source, case):
    target = case["target"]
    summaries = [
        (label, money(source[field]), money(target[field]))
        for label, field in (("Invoiced", "billed_minor"), ("Applied", "applied_minor"), ("Open", "open_minor"))
    ]
    summary_table = table(f"{key}-totals", "Balance totals", ("Amount", "Source", "Target"), summaries)

    mapping_rows = [
        (issue["source_id"], issue["target_id"], issue["message"])
        for issue in case["mapping_issues"]
    ]
    mappings = table(f"{key}-mappings", "Mapping exceptions", ("Source ID", "Target ID", "Issue"), mapping_rows)
    invoice_rows = [
        (
            issue["source_invoice_id"], issue["target_invoice_id"], issue["status"].replace("_", " "),
            money(issue["expected"]["open_minor"]) if issue["expected"] else None,
            money(issue["actual"]["open_minor"]) if issue["actual"] else None,
        )
        for issue in case["invoice_issues"]
    ]
    invoices = table(
        f"{key}-invoices", "Invoice exceptions", ("Source invoice", "Target invoice", "Issue", "Source open", "Target open"),
        invoice_rows,
    )
    allocation_headings = ("Payment", "Result", "Expected target invoice", "Expected", "Actual invoice", "Actual")
    issues = table(
        f"{key}-exceptions", "Allocation exceptions", allocation_headings, allocation_rows(case["allocation_issues"]),
    )
    all_allocations = table(
        f"{key}-allocations", "All compared allocations", allocation_headings, allocation_rows(case["allocation_records"]),
    )
    return f"""
    {summary_table}
    {issues}
    {invoices}
    {mappings}
    <details><summary>Review every allocation</summary>{all_allocations}</details>
    """


def late_review(late):
    payment = late["payment"]
    recovery = table(
        "recovery", "Restart checks", ("Interrupted", "Applied on restart", "Invoice open", "Replay"),
        [
            (
                when.replace("_", " "),
                result["applied_rows_after_restart"],
                money(result["invoice_open_minor_after_restart"]),
                "idempotent" if result["replay_idempotent"] is True else "failed",
            )
            for when, result in late["interruption_checks"].items()
        ],
    )
    return f"""
    <section>
      <h2>Late payment</h2>
      <p>Payment {display(payment["source_id"])} for {money(payment["amount_minor"])}
      was applied {display(late["applied_count"])} time(s) to invoice {display(payment["target_invoice_id"])}.
      Open after staging <strong>{money(late["open_minor"])}</strong>.</p>
      {recovery}
    </section>
    """


def render(report):
    if report["schema_version"] != "1.0":
        raise ValueError("unsupported report schema version")
    signoff = report["signoff"]
    selected = signoff["selected_target"]
    status = "Sign-off approved" if signoff["eligible"] is True else "Sign-off blocked"
    cutoff = display(report["cutoff_utc"])
    source = report["import"]
    cases = report["cases"]
    selected_review = case_review("selected", source, cases[selected]) if selected in cases else ""
    evidence_issues = table(
        "workflow-issues", "Workflow exceptions", ("Code", "Details"),
        [
            (issue["code"], issue["message"])
            for issue in source.get("issues", []) + report.get("workflow_issues", [])
        ],
    ) if source.get("issues") or report.get("workflow_issues") else ""

    reviewed = report.get("crosswalks", {})
    crosswalks = "".join(
        table(
            f"reviewed-{entity}s", f"Reviewed {entity} mappings", ("Source ID", "Target ID"),
            [(row[f"source_{entity}_id"], row[f"target_{entity}_id"]) for row in reviewed.get(f"{entity}s", [])],
        )
        for entity in ("customer", "invoice")
        if reviewed.get(f"{entity}s")
    )
    if crosswalks:
        crosswalks = f"<details><summary>Reviewed crosswalks</summary>{crosswalks}</details>"

    alternatives = []
    for index, (name, case) in enumerate(cases.items()):
        if name == selected:
            continue
        label = f"{display(name)} · {display(case['signoff']['decision'])}"
        alternatives.append(
            f"<details><summary>{label}</summary>{case_review(f'case{index}', source, case)}</details>"
        )
    alternative_review = (
        f"<section><h2>Other target cases</h2>{''.join(alternatives)}</section>" if alternatives else ""
    )
    blockers = "".join(f"<li>{display(reason)}</li>" for reason in signoff["blockers"])
    if blockers:
        blockers = f"<ul>{blockers}</ul>"
    late = late_review(report["late_payment"]) if report["late_payment"] else ""
    return f"""<!doctype html>
<html lang="en-ZA">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>ERP Cutover Review</title>
  <style>
    * {{ box-sizing: border-box; }}
    body {{ background: #f5f7fb; color: #162039; font: 1rem/1.55 system-ui, sans-serif; margin: 0; }}
    main {{ max-width: 72rem; margin: auto; padding: clamp(1rem, 4vw, 3rem); }}
    header {{ padding-bottom: 1rem; border-bottom: 1px solid #bac5d8; }}
    h1 {{ margin: 0 0 0.5rem; font-size: clamp(2rem, 6vw, 3rem); line-height: 1.14; }}
    h2, caption {{ font-weight: 650; font-size: 1.25rem; }}
    caption {{ text-align: left; margin-bottom: .5rem; }}
    section, details, .table {{ margin-top: 1.5rem; }}
    .table {{ overflow-x: auto; }}
    table {{ border-collapse: collapse; width: 100%; font-variant-numeric: tabular-nums; }}
    td, th {{ border-bottom: 1px solid #ccd4e1; padding: .55rem .8rem; text-align: left; }}
    td {{ background: #fff; }}
    th {{ background: #e7edf7; }}
    summary {{ cursor: pointer; }}
    :focus-visible {{ outline: 2px solid #284aba; outline-offset: -2px; }}
  </style>
</head>
<body>
  <main>
    <header>
      <h1>ERP Cutover Review</h1>
      <p><strong>{status}</strong></p>
      <p>Cutoff <strong>{cutoff}</strong></p>
      <p>Report generated <strong>{display(report["generated_at_utc"])}</strong></p>
      <p>Selected target <strong>{display(selected)}</strong></p>
      {blockers}
    </header>
    {evidence_issues}
    {selected_review}
    {crosswalks}
    {late}
    {alternative_review}
  </main>
</body>
</html>
"""


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("report", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    try:
        if args.report.resolve() == args.output.resolve():
            raise ValueError("HTML output needs a different path from the JSON evidence")
        result = render(json.loads(args.report.read_text(encoding="utf-8")))
        args.output.write_text(result, encoding="utf-8")
    except (OSError, ValueError, KeyError, TypeError) as error:
        parser.exit(2, f"Cannot render cutover review: {error}\n")


if __name__ == "__main__":
    main()
