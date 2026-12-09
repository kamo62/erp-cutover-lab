#!/usr/bin/env python3
"""Offline QBO-shaped import, reconciliation orchestration, and durable apply."""

from __future__ import annotations

import argparse
import csv
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import tempfile
from typing import Any, Iterable


SCHEMA_VERSION = "1.0"
ENTITY_KEYS = {"Customer": "Customer", "Invoice": "Invoice", "Payment": "Payment"}
ENTITY_FILE_STEMS = {"Customer": "customers", "Invoice": "invoices", "Payment": "payments"}


class WorkflowError(Exception):
    """An input, consistency, or durable-apply failure that blocks sign-off."""


class SourceImportError(WorkflowError):
    """A source export or cutoff validation failure."""


def require(condition: bool, message: str) -> None:
    if not condition:
        raise WorkflowError(message)


def money_minor(value: Any, location: str, *, allow_zero: bool = False) -> int:
    if isinstance(value, bool):
        raise WorkflowError(f"{location}: boolean is not a money amount")
    try:
        amount = value if isinstance(value, Decimal) else Decimal(str(value))
    except (InvalidOperation, ValueError) as error:
        raise WorkflowError(f"{location}: invalid decimal money amount") from error
    require(amount.is_finite(), f"{location}: money amount must be finite")
    require(amount >= 0, f"{location}: money amount cannot be negative")
    minor = amount * 100
    require(minor == minor.to_integral_value(), f"{location}: amount has precision below cents")
    result = int(minor)
    require(allow_zero or result > 0, f"{location}: amount must be greater than zero")
    return result


def positive_integer(value: Any, location: str) -> int:
    try:
        decimal = Decimal(str(value))
    except (InvalidOperation, ValueError) as error:
        raise WorkflowError(f"{location}: expected an integer") from error
    require(decimal.is_finite() and decimal == decimal.to_integral_value(), f"{location}: expected an integer")
    result = int(decimal)
    require(result > 0, f"{location}: expected a positive integer")
    return result


def load_json(path: Path) -> tuple[Any, bytes]:
    try:
        raw = path.read_bytes()
        value = json.loads(raw, parse_float=Decimal, parse_int=Decimal)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
        raise WorkflowError(f"{path}: cannot read JSON: {error}") from error
    return value, raw


def utc_time(value: Any, location: str) -> str:
    require(isinstance(value, str), f"{location}: expected an ISO-8601 timestamp")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as error:
        raise WorkflowError(f"{location}: invalid ISO-8601 timestamp") from error
    require(parsed.tzinfo is not None and parsed.utcoffset() == timezone.utc.utcoffset(parsed), f"{location}: timestamp must be UTC")
    return parsed.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def read_tsv(path: Path, headers: list[str]) -> list[dict[str, str]]:
    try:
        with path.open("r", encoding="utf-8-sig", newline="") as handle:
            reader = csv.DictReader(handle, delimiter="\t")
            require(reader.fieldnames == headers, f"{path}: unexpected TSV header")
            rows = list(reader)
    except OSError as error:
        raise WorkflowError(f"{path}: {error}") from error
    for number, row in enumerate(rows, start=2):
        require(all(row.get(header) and row[header].strip() for header in headers), f"{path}:{number}: fields must be non-empty")
    return rows


def page_number(path: Path) -> int:
    match = re.search(r"-page-(\d+)\.json$", path.name)
    require(match is not None, f"{path}: expected a page-N.json filename")
    return int(match.group(1))


def read_pages(directory: Path, entity: str) -> tuple[list[dict[str, Any]], str]:
    paths = sorted(directory.glob(f"{ENTITY_FILE_STEMS[entity]}-page-*.json"), key=page_number)
    require(bool(paths), f"{directory}: no {entity.lower()} pages found")
    pages: list[tuple[int, int, str, list[dict[str, Any]]]] = []
    for path in paths:
        value, _raw = load_json(path)
        require(isinstance(value, dict), f"{path}: page must be a JSON object")
        response = value.get("QueryResponse")
        require(isinstance(response, dict), f"{path}: QueryResponse must be an object")
        records = response.get(ENTITY_KEYS[entity])
        require(isinstance(records, list), f"{path}: {entity} must be an array")
        start = positive_integer(response.get("startPosition"), f"{path}: startPosition")
        maximum = positive_integer(response.get("maxResults"), f"{path}: maxResults")
        require(len(records) <= maximum, f"{path}: page contains more rows than maxResults")
        observed = utc_time(value.get("time"), f"{path}: time")
        pages.append((start, maximum, observed, records))

    pages.sort(key=lambda page: page[0])
    next_position = 1
    cutoff: str | None = None
    records: list[dict[str, Any]] = []
    for start, _maximum, observed, page_records in pages:
        require(start == next_position, f"{entity}: page sequence expected startPosition {next_position}, got {start}")
        next_position = start + len(page_records)
        require(cutoff is None or cutoff == observed, f"{entity}: page timestamps do not share one snapshot cutoff")
        cutoff = observed
        for record in page_records:
            require(isinstance(record, dict), f"{entity}: each record must be an object")
            records.append(record)
    return records, cutoff or ""


def unique_entities(records: Iterable[dict[str, Any]], entity: str) -> dict[str, dict[str, Any]]:
    by_id: dict[str, dict[str, Any]] = {}
    for number, record in enumerate(records, start=1):
        entity_id = record.get("Id")
        require(isinstance(entity_id, str) and entity_id.strip(), f"{entity}[{number}]: Id must be a non-empty string")
        require(entity_id not in by_id, f"{entity}: duplicate entity ID {entity_id}")
        by_id[entity_id] = record
    return by_id


def reference_value(record: dict[str, Any], key: str, location: str) -> str:
    reference = record.get(key)
    require(isinstance(reference, dict), f"{location}: {key} must be an object")
    value = reference.get("value")
    require(isinstance(value, str) and value.strip(), f"{location}: {key}.value must be a non-empty string")
    return value


def currency_value(record: dict[str, Any], location: str) -> str:
    currency = reference_value(record, "CurrencyRef", location)
    require(currency == "ZAR", f"{location}: only ZAR is supported")
    return currency


def parse_payment(payment: dict[str, Any], invoices: dict[str, dict[str, Any]], customers: dict[str, dict[str, Any]], location: str) -> tuple[list[dict[str, Any]], int]:
    payment_id = payment.get("Id")
    customer_id = reference_value(payment, "CustomerRef", location)
    require(customer_id in customers, f"{location}: customer {customer_id} is missing")
    currency = currency_value(payment, location)
    lines = payment.get("Line")
    require(isinstance(lines, list) and lines, f"{location}: Payment.Line must be a non-empty array")
    allocations: list[dict[str, Any]] = []
    line_total = 0
    seen_invoices: set[str] = set()
    for line_number, line in enumerate(lines, start=1):
        line_location = f"{location}.Line[{line_number}]"
        require(isinstance(line, dict), f"{line_location}: line must be an object")
        line_minor = money_minor(line.get("Amount"), f"{line_location}.Amount")
        links = line.get("LinkedTxn")
        require(isinstance(links, list) and len(links) == 1, f"{line_location}: exactly one linked transaction is supported")
        link = links[0]
        require(isinstance(link, dict), f"{line_location}: linked transaction must be an object")
        require(link.get("TxnType") == "Invoice", f"{line_location}: linked transaction must be an Invoice")
        invoice_id = link.get("TxnId")
        require(isinstance(invoice_id, str) and invoice_id in invoices, f"{line_location}: invoice {invoice_id!r} is missing")
        invoice = invoices[invoice_id]
        linked_customer = reference_value(invoice, "CustomerRef", f"Invoice {invoice_id}")
        require(linked_customer == customer_id, f"{line_location}: payment and invoice customers differ")
        require(currency_value(invoice, f"Invoice {invoice_id}") == currency, f"{line_location}: payment and invoice currencies differ")
        require(invoice_id not in seen_invoices, f"{line_location}: duplicate payment-to-invoice allocation")
        seen_invoices.add(invoice_id)
        line_total += line_minor
        allocations.append({
            "payment_ref": payment_id,
            "customer_id": customer_id,
            "invoice_id": invoice_id,
            "amount_minor": line_minor,
        })

    total_minor = money_minor(payment.get("TotalAmt"), f"Payment {payment_id}.TotalAmt")
    unapplied_minor = money_minor(payment.get("UnappliedAmt"), f"Payment {payment_id}.UnappliedAmt", allow_zero=True)
    require(total_minor == line_total + unapplied_minor, f"Payment {payment_id}: TotalAmt differs from allocated and unapplied amounts")
    return allocations, total_minor


def normalize_source(qbo_directory: Path, fixture_directory: Path, scratch_directory: Path) -> dict[str, Any]:
    customers_rows, customer_cutoff = read_pages(qbo_directory, "Customer")
    invoice_rows, invoice_cutoff = read_pages(qbo_directory, "Invoice")
    payment_rows, payment_cutoff = read_pages(qbo_directory, "Payment")
    cutoffs = {customer_cutoff, invoice_cutoff, payment_cutoff}
    require(len(cutoffs) == 1, "Customer, Invoice and Payment pages do not share one cutoff")
    cutoff = customer_cutoff

    customers = unique_entities(customers_rows, "Customer")
    invoices = unique_entities(invoice_rows, "Invoice")
    payments = unique_entities(payment_rows, "Payment")
    for customer_id, customer in customers.items():
        require(currency_value(customer, f"Customer {customer_id}") == "ZAR", f"Customer {customer_id}: unsupported currency")

    normalized_invoices: list[dict[str, Any]] = []
    for invoice_id, invoice in invoices.items():
        customer_id = reference_value(invoice, "CustomerRef", f"Invoice {invoice_id}")
        require(customer_id in customers, f"Invoice {invoice_id}: customer {customer_id} is missing")
        normalized_invoices.append({
            "invoice_id": invoice_id,
            "customer_id": customer_id,
            "currency": currency_value(invoice, f"Invoice {invoice_id}"),
            "total_minor": money_minor(invoice.get("TotalAmt"), f"Invoice {invoice_id}.TotalAmt"),
            "reported_open_minor": money_minor(invoice.get("Balance"), f"Invoice {invoice_id}.Balance", allow_zero=True),
        })

    normalized_allocations: list[dict[str, Any]] = []
    for payment_id, payment in payments.items():
        require(isinstance(payment.get("SyncToken"), str) and payment["SyncToken"].isdigit(), f"Payment {payment_id}: SyncToken must be a numeric string")
        allocations, _payment_total = parse_payment(payment, invoices, customers, f"Payment {payment_id}")
        normalized_allocations.extend(allocations)

    applied_by_invoice: dict[str, int] = {invoice_id: 0 for invoice_id in invoices}
    allocation_keys: set[tuple[str, str]] = set()
    for allocation in normalized_allocations:
        key = (allocation["payment_ref"], allocation["invoice_id"])
        require(key not in allocation_keys, f"duplicate payment-to-invoice allocation {key[0]} -> {key[1]}")
        allocation_keys.add(key)
        applied_by_invoice[allocation["invoice_id"]] += allocation["amount_minor"]
    for invoice in normalized_invoices:
        invoice_id = invoice["invoice_id"]
        applied = applied_by_invoice[invoice_id]
        require(applied <= invoice["total_minor"], f"Invoice {invoice_id}: allocations exceed TotalAmt")
        computed_open = invoice["total_minor"] - applied
        require(computed_open == invoice["reported_open_minor"], f"Invoice {invoice_id}: Balance differs from TotalAmt minus imported allocations")
        invoice["applied_minor"] = applied
        invoice["open_minor"] = computed_open

    normalized_invoices.sort(key=lambda row: row["invoice_id"])
    normalized_allocations.sort(key=lambda row: (row["payment_ref"], row["invoice_id"]))
    compare_original_snapshot(fixture_directory, customers, payments, normalized_invoices, normalized_allocations)
    write_snapshot(scratch_directory, normalized_invoices, normalized_allocations)
    return {
        "cutoff_utc": cutoff,
        "customer_count": len(customers),
        "invoice_count": len(normalized_invoices),
        "payment_count": len(payments),
        "allocation_count": len(normalized_allocations),
        "billed_minor": sum(row["total_minor"] for row in normalized_invoices),
        "applied_minor": sum(row["amount_minor"] for row in normalized_allocations),
        "open_minor": sum(row["open_minor"] for row in normalized_invoices),
        "invoices": normalized_invoices,
        "allocations": normalized_allocations,
    }


def compare_original_snapshot(
    fixture_directory: Path,
    customers: dict[str, dict[str, Any]],
    payments: dict[str, dict[str, Any]],
    invoices: list[dict[str, Any]],
    allocations: list[dict[str, Any]],
) -> None:
    invoice_fixture = read_tsv(fixture_directory / "source/invoices.tsv", ["invoice_id", "customer_id", "currency", "total_minor"])
    allocation_fixture = read_tsv(fixture_directory / "source/allocations.tsv", ["payment_ref", "customer_id", "invoice_id", "amount_minor"])
    customer_map = read_tsv(fixture_directory / "customer-map.tsv", ["source_customer_id", "target_customer_id"])
    invoice_map = read_tsv(fixture_directory / "invoice-map.tsv", ["source_invoice_id", "target_invoice_id"])
    expected_customers = {row["source_customer_id"] for row in customer_map}
    expected_invoices = {row["source_invoice_id"] for row in invoice_map}
    expected_payments = {row["payment_ref"] for row in allocation_fixture}
    require(set(customers) == expected_customers, "imported Customer IDs differ from the reviewed customer crosswalk")
    require({row["invoice_id"] for row in invoices} == expected_invoices, "imported Invoice IDs differ from the reviewed invoice crosswalk")
    require(set(payments) == expected_payments, "imported Payment IDs differ from fixtures/source/allocations.tsv")

    imported_invoice_rows = {
        (row["invoice_id"], row["customer_id"], row["currency"], str(row["total_minor"]))
        for row in invoices
    }
    expected_invoice_rows = {
        (row["invoice_id"], row["customer_id"], row["currency"], row["total_minor"])
        for row in invoice_fixture
    }
    require(imported_invoice_rows == expected_invoice_rows, "imported invoice IDs, customer links or exact cents differ from fixtures/source/invoices.tsv")

    imported_allocation_rows = {
        (row["payment_ref"], row["customer_id"], row["invoice_id"], str(row["amount_minor"]))
        for row in allocations
    }
    expected_allocation_rows = {
        (row["payment_ref"], row["customer_id"], row["invoice_id"], row["amount_minor"])
        for row in allocation_fixture
    }
    require(imported_allocation_rows == expected_allocation_rows, "imported payment links, split legs or exact cents differ from fixtures/source/allocations.tsv")


def read_reviewed_crosswalks(fixture_directory: Path) -> dict[str, list[dict[str, str]]]:
    customers = read_tsv(fixture_directory / "customer-map.tsv", ["source_customer_id", "target_customer_id"])
    invoices = read_tsv(fixture_directory / "invoice-map.tsv", ["source_invoice_id", "target_invoice_id"])
    return {
        "customers": [
            {"source_customer_id": row["source_customer_id"], "target_customer_id": row["target_customer_id"]}
            for row in customers
        ],
        "invoices": [
            {"source_invoice_id": row["source_invoice_id"], "target_invoice_id": row["target_invoice_id"]}
            for row in invoices
        ],
    }


def write_snapshot(directory: Path, invoices: list[dict[str, Any]], allocations: list[dict[str, Any]]) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / "invoices.tsv").open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle, delimiter="\t", lineterminator="\n")
        writer.writerow(["invoice_id", "customer_id", "currency", "total_minor"])
        for row in invoices:
            writer.writerow([row["invoice_id"], row["customer_id"], row["currency"], row["total_minor"]])
    with (directory / "allocations.tsv").open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle, delimiter="\t", lineterminator="\n")
        writer.writerow(["payment_ref", "customer_id", "invoice_id", "amount_minor"])
        for row in allocations:
            writer.writerow([row["payment_ref"], row["customer_id"], row["invoice_id"], row["amount_minor"]])


def validate_expected_source(source: dict[str, Any], fixture_directory: Path) -> dict[str, Any]:
    value, _raw = load_json(fixture_directory / "expected.json")
    expected_source = value["source"]
    for key in ("billed_minor", "applied_minor", "open_minor"):
        require(source[key] == expected_source[key], f"imported source {key} differs from fixtures/expected.json")
    imported_open = {row["invoice_id"]: row["open_minor"] for row in source["invoices"]}
    require(imported_open == expected_source["open_by_invoice_minor"], "imported per-invoice balances differ from fixtures/expected.json")
    return value


def parse_late_payment(path: Path, base_source: dict[str, Any], fixture_directory: Path) -> dict[str, Any]:
    data, raw = load_json(path)
    require(isinstance(data, dict), f"{path}: CDC payload must be an object")
    cutoff = base_source["cutoff_utc"]
    event_time = utc_time(data.get("time"), f"{path}: time")
    require(event_time > cutoff, "late-payment CDC time must be after the snapshot cutoff")
    changes = data.get("CDCResponse")
    require(isinstance(changes, list) and len(changes) == 1, f"{path}: exactly one CDC change batch is supported")
    batch = changes[0]
    require(isinstance(batch, dict) and isinstance(batch.get("QueryResponse"), list), f"{path}: CDC QueryResponse must be an array")
    responses = batch["QueryResponse"]
    require(len(responses) == 2, f"{path}: expected one Invoice and one Payment response")
    changed_invoices: list[dict[str, Any]] = []
    changed_payments: list[dict[str, Any]] = []
    next_position = {"Invoice": 1, "Payment": 1}
    for response in responses:
        require(isinstance(response, dict), f"{path}: CDC response page must be an object")
        start = positive_integer(response.get("startPosition"), f"{path}: CDC startPosition")
        maximum = positive_integer(response.get("maxResults"), f"{path}: CDC maxResults")
        entities = [(key, response[key]) for key in ("Invoice", "Payment") if key in response]
        require(len(entities) == 1, f"{path}: each CDC response must contain exactly one supported entity array")
        kind, records = entities[0]
        require(start == next_position[kind], f"{path}: CDC {kind} page sequence expected startPosition {next_position[kind]}, got {start}")
        require(isinstance(records, list) and len(records) <= maximum, f"{path}: invalid CDC {kind} page size")
        next_position[kind] += len(records)
        require(len(records) == 1 and isinstance(records[0], dict), f"{path}: exactly one changed {kind} is supported")
        (changed_invoices if kind == "Invoice" else changed_payments).extend(records)
    changed_invoice = unique_entities(changed_invoices, "CDC Invoice")
    changed_payment = unique_entities(changed_payments, "CDC Payment")
    require(len(changed_invoice) == 1 and len(changed_payment) == 1, f"{path}: expected one changed invoice and one payment")

    invoice_id, invoice = next(iter(changed_invoice.items()))
    payment_id, payment = next(iter(changed_payment.items()))
    base_invoices = {row["invoice_id"]: row for row in base_source["invoices"]}
    require(invoice_id in base_invoices, f"{path}: changed invoice {invoice_id} is absent from the base snapshot")
    prior_invoice = base_invoices[invoice_id]
    require(invoice.get("SyncToken") == "1", f"Invoice {invoice_id}: expected SyncToken 1 for the supplied update")
    require(payment.get("SyncToken") == "0", f"Payment {payment_id}: expected SyncToken 0")
    require(reference_value(invoice, "CustomerRef", f"Invoice {invoice_id}") == prior_invoice["customer_id"], f"Invoice {invoice_id}: customer identity changed")
    require(currency_value(invoice, f"Invoice {invoice_id}") == prior_invoice["currency"], f"Invoice {invoice_id}: currency changed")
    require(money_minor(invoice.get("TotalAmt"), f"Invoice {invoice_id}.TotalAmt") == prior_invoice["total_minor"], f"Invoice {invoice_id}: TotalAmt changed")
    payment_allocations, payment_total = parse_payment(payment, {invoice_id: invoice}, {prior_invoice["customer_id"]: {}}, f"Payment {payment_id}")
    require(payment_total == 12000 and len(payment_allocations) == 1, "late payment must be one R120.00 allocation")
    allocation = payment_allocations[0]
    require(allocation["invoice_id"] == invoice_id and allocation["customer_id"] == prior_invoice["customer_id"], "late payment does not link to the changed invoice and customer")
    updated_open = money_minor(invoice.get("Balance"), f"Invoice {invoice_id}.Balance", allow_zero=True)
    require(prior_invoice["open_minor"] - allocation["amount_minor"] == updated_open, f"Invoice {invoice_id}: CDC Balance does not equal prior balance less late payment")

    expected_late = validate_expected_source(base_source, fixture_directory)["cases"]["late-payment"]
    require(payment_id == expected_late["payment_ref"], "late payment ID differs from fixtures/expected.json")
    expected_delta = expected_late["applied_minor"] - validate_expected_source(base_source, fixture_directory)["source"]["applied_minor"]
    require(allocation["amount_minor"] == expected_delta, "late payment amount differs from fixtures/expected.json")
    return {
        "event_time_utc": event_time,
        "source_identity": f"Payment:{payment_id}",
        "source_id": payment_id,
        "source_version": payment["SyncToken"],
        "invoice_source_id": invoice_id,
        "invoice_source_version": invoice["SyncToken"],
        "customer_source_id": allocation["customer_id"],
        "amount_minor": allocation["amount_minor"],
        "reported_invoice_open_minor": updated_open,
        "payload_hash": hashlib.sha256(canonical_json({"payment": payment, "invoice": invoice})).hexdigest(),
        "raw_file_hash": hashlib.sha256(raw).hexdigest(),
        "allocation": allocation,
    }


def canonical_json(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), default=lambda item: str(item)).encode("utf-8")


def database_connection(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path, timeout=15, isolation_level=None)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    connection.execute("PRAGMA journal_mode = WAL")
    connection.execute("PRAGMA synchronous = FULL")
    return connection


def create_schema(connection: sqlite3.Connection) -> None:
    connection.executescript(
        """
        CREATE TABLE IF NOT EXISTS invoices (
            invoice_id TEXT PRIMARY KEY,
            customer_id TEXT NOT NULL,
            currency TEXT NOT NULL CHECK (currency = 'ZAR'),
            total_minor INTEGER NOT NULL CHECK (total_minor >= 0),
            open_minor INTEGER NOT NULL CHECK (open_minor >= 0)
        );
        CREATE TABLE IF NOT EXISTS allocations (
            payment_ref TEXT NOT NULL,
            customer_id TEXT NOT NULL,
            invoice_id TEXT NOT NULL REFERENCES invoices(invoice_id),
            amount_minor INTEGER NOT NULL CHECK (amount_minor > 0),
            source_identity TEXT,
            source_version TEXT,
            PRIMARY KEY (payment_ref, invoice_id)
        );
        CREATE TABLE IF NOT EXISTS staged_payments (
            source_identity TEXT PRIMARY KEY,
            source_id TEXT NOT NULL,
            source_version TEXT NOT NULL,
            payload_hash TEXT NOT NULL,
            customer_id TEXT NOT NULL,
            invoice_id TEXT NOT NULL REFERENCES invoices(invoice_id),
            amount_minor INTEGER NOT NULL CHECK (amount_minor > 0),
            expected_open_minor INTEGER NOT NULL CHECK (expected_open_minor >= 0),
            invoice_source_version TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS applied_payments (
            source_identity TEXT PRIMARY KEY,
            source_id TEXT NOT NULL,
            source_version TEXT NOT NULL,
            payload_hash TEXT NOT NULL,
            customer_id TEXT NOT NULL,
            invoice_id TEXT NOT NULL REFERENCES invoices(invoice_id),
            amount_minor INTEGER NOT NULL CHECK (amount_minor > 0),
            invoice_open_minor_after INTEGER NOT NULL CHECK (invoice_open_minor_after >= 0)
        );
        """
    )


def fixture_target_snapshot(directory: Path) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    invoice_rows = read_tsv(directory / "invoices.tsv", ["invoice_id", "customer_id", "currency", "total_minor"])
    allocation_rows = read_tsv(directory / "allocations.tsv", ["payment_ref", "customer_id", "invoice_id", "amount_minor"])
    invoices = [
        {
            "invoice_id": row["invoice_id"],
            "customer_id": row["customer_id"],
            "currency": row["currency"],
            "total_minor": int(row["total_minor"]),
            "applied_minor": 0,
            "open_minor": int(row["total_minor"]),
        }
        for row in invoice_rows
    ]
    by_id = {row["invoice_id"]: row for row in invoices}
    allocations: list[dict[str, Any]] = []
    for row in allocation_rows:
        amount = int(row["amount_minor"])
        invoice = by_id[row["invoice_id"]]
        invoice["applied_minor"] += amount
        invoice["open_minor"] -= amount
        allocations.append({
            "payment_ref": row["payment_ref"],
            "customer_id": row["customer_id"],
            "invoice_id": row["invoice_id"],
            "amount_minor": amount,
        })
    require(all(row["open_minor"] >= 0 for row in invoices), f"{directory}: allocations exceed invoice totals")
    return invoices, allocations


def seed_state(path: Path, fixtures: Path) -> None:
    connection = database_connection(path)
    try:
        create_schema(connection)
        existing = connection.execute("SELECT COUNT(*) FROM invoices").fetchone()[0]
        if existing == 0:
            invoices, allocations = fixture_target_snapshot(fixtures / "target-aligned")
            connection.execute("BEGIN IMMEDIATE")
            for invoice in invoices:
                connection.execute(
                    "INSERT INTO invoices(invoice_id, customer_id, currency, total_minor, open_minor) VALUES (?, ?, ?, ?, ?)",
                    (invoice["invoice_id"], invoice["customer_id"], invoice["currency"], invoice["total_minor"], invoice["open_minor"]),
                )
            for allocation in allocations:
                connection.execute(
                    "INSERT INTO allocations(payment_ref, customer_id, invoice_id, amount_minor) VALUES (?, ?, ?, ?)",
                    (allocation["payment_ref"], allocation["customer_id"], allocation["invoice_id"], allocation["amount_minor"]),
                )
            connection.commit()
        verify_state_baseline(connection, fixtures)
    except Exception:
        if connection.in_transaction:
            connection.rollback()
        raise
    finally:
        connection.close()


def verify_state_baseline(connection: sqlite3.Connection, fixtures: Path) -> None:
    invoices, allocations = fixture_target_snapshot(fixtures / "target-aligned")
    actual_invoices = connection.execute("SELECT invoice_id, customer_id, currency, total_minor FROM invoices ORDER BY invoice_id").fetchall()
    expected_invoice_rows = [tuple(row[key] for key in ("invoice_id", "customer_id", "currency", "total_minor")) for row in sorted(invoices, key=lambda row: row["invoice_id"])]
    require([tuple(row) for row in actual_invoices] == expected_invoice_rows, "durable state invoice identities or totals differ from the aligned fixture")

    actual_allocations = connection.execute(
        "SELECT payment_ref, customer_id, invoice_id, amount_minor FROM allocations ORDER BY payment_ref, invoice_id"
    ).fetchall()
    expected_base = [tuple(row[key] for key in ("payment_ref", "customer_id", "invoice_id", "amount_minor")) for row in sorted(allocations, key=lambda row: (row["payment_ref"], row["invoice_id"]))]
    applied = connection.execute("SELECT * FROM applied_payments ORDER BY source_identity").fetchall()
    if applied:
        require(len(applied) == 1 and applied[0]["source_identity"] == "Payment:2004", "durable state contains an unsupported applied payment")
        expected_base.append(("2004", "T-C03", "T-I04", 12000))
    require([tuple(row) for row in actual_allocations] == sorted(expected_base, key=lambda row: (row[0], row[2])), "durable state allocations differ from the fixture and recorded late payment")


def stage_payment(path: Path, event: dict[str, Any], fixture_directory: Path) -> None:
    seed_state(path, fixture_directory)
    require(event.get("source_identity") == f"Payment:{event.get('source_id')}", "staged payment identity does not match source entity ID")
    require(isinstance(event.get("source_version"), str) and event["source_version"].isdigit(), "staged payment version must be a numeric string")
    require(isinstance(event.get("invoice_source_version"), str) and event["invoice_source_version"].isdigit(), "staged invoice version must be a numeric string")
    require(isinstance(event.get("payload_hash"), str) and re.fullmatch(r"[0-9a-f]{64}", event["payload_hash"]) is not None, "staged payment payload hash must be lowercase SHA-256")
    connection = database_connection(path)
    values = (
        event["source_identity"],
        event["source_id"],
        event["source_version"],
        event["payload_hash"],
        "T-C03",
        "T-I04",
        event["amount_minor"],
        event["reported_invoice_open_minor"],
        event["invoice_source_version"],
    )
    try:
        connection.execute("BEGIN IMMEDIATE")
        current = connection.execute("SELECT * FROM staged_payments WHERE source_identity = ?", (event["source_identity"],)).fetchone()
        if current is None:
            connection.execute(
                "INSERT INTO staged_payments(source_identity, source_id, source_version, payload_hash, customer_id, invoice_id, amount_minor, expected_open_minor, invoice_source_version) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                values,
            )
        else:
            actual_values = tuple(current[key] for key in (
                "source_identity", "source_id", "source_version", "payload_hash", "customer_id", "invoice_id", "amount_minor", "expected_open_minor", "invoice_source_version"
            ))
            require(actual_values == values, "staged payment identity, version or payload changed")
        connection.commit()
    except Exception:
        if connection.in_transaction:
            connection.rollback()
        raise
    finally:
        connection.close()


def apply_staged_payment(path: Path, crash: str | None = None) -> bool:
    connection = database_connection(path)
    try:
        connection.execute("BEGIN IMMEDIATE")
        staged = connection.execute("SELECT * FROM staged_payments WHERE source_identity = 'Payment:2004'").fetchone()
        require(staged is not None, "Payment:2004 has not been staged")
        applied = connection.execute("SELECT * FROM applied_payments WHERE source_identity = ?", (staged["source_identity"],)).fetchone()
        if applied is not None:
            fields = ("source_id", "source_version", "payload_hash", "customer_id", "invoice_id", "amount_minor")
            require(all(applied[field] == staged[field] for field in fields), "applied payment identity, version or payload conflicts with staged data")
            allocation = connection.execute(
                "SELECT customer_id, invoice_id, amount_minor, source_identity, source_version FROM allocations WHERE payment_ref = ?",
                (staged["source_id"],),
            ).fetchall()
            require(len(allocation) == 1, "applied payment allocation record is missing or duplicated")
            require(tuple(allocation[0]) == (staged["customer_id"], staged["invoice_id"], staged["amount_minor"], staged["source_identity"], staged["source_version"]), "applied payment allocation payload differs from staged data")
            current_invoice = connection.execute("SELECT open_minor FROM invoices WHERE invoice_id = ?", (staged["invoice_id"],)).fetchone()
            require(current_invoice is not None and current_invoice["open_minor"] == applied["invoice_open_minor_after"], "applied invoice balance differs from recorded event")
            connection.rollback()
            return False

        invoice = connection.execute("SELECT * FROM invoices WHERE invoice_id = ?", (staged["invoice_id"],)).fetchone()
        require(invoice is not None, "staged payment invoice is missing")
        require(invoice["customer_id"] == staged["customer_id"] and invoice["currency"] == "ZAR", "staged payment customer or currency does not match invoice")
        require(invoice["open_minor"] >= staged["amount_minor"], "staged payment exceeds invoice open balance")
        open_after = invoice["open_minor"] - staged["amount_minor"]
        require(open_after == staged["expected_open_minor"], "staged payment does not produce the CDC invoice balance")
        duplicate = connection.execute(
            "SELECT 1 FROM allocations WHERE payment_ref = ? OR (invoice_id = ? AND payment_ref = ?)",
            (staged["source_id"], staged["invoice_id"], staged["source_id"]),
        ).fetchone()
        require(duplicate is None, "payment reference already exists without a matching applied event")
        connection.execute(
            "INSERT INTO allocations(payment_ref, customer_id, invoice_id, amount_minor, source_identity, source_version) VALUES (?, ?, ?, ?, ?, ?)",
            (staged["source_id"], staged["customer_id"], staged["invoice_id"], staged["amount_minor"], staged["source_identity"], staged["source_version"]),
        )
        connection.execute("UPDATE invoices SET open_minor = ? WHERE invoice_id = ?", (open_after, staged["invoice_id"]))
        connection.execute(
            "INSERT INTO applied_payments(source_identity, source_id, source_version, payload_hash, customer_id, invoice_id, amount_minor, invoice_open_minor_after) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (staged["source_identity"], staged["source_id"], staged["source_version"], staged["payload_hash"], staged["customer_id"], staged["invoice_id"], staged["amount_minor"], open_after),
        )
        if crash == "before-commit":
            os._exit(70)
        connection.commit()
        if crash == "after-commit":
            os._exit(71)
        return True
    except Exception:
        if connection.in_transaction:
            connection.rollback()
        raise
    finally:
        connection.close()


def run_apply_worker(db_path: Path, crash: str | None) -> int:
    apply_staged_payment(db_path, crash=crash)
    return 0


def invoke_worker(script: Path, db_path: Path, crash: str | None) -> subprocess.CompletedProcess[str]:
    args = [sys.executable, str(script), "--apply-worker", "--db", str(db_path)]
    if crash:
        args.extend(["--crash", crash])
    return subprocess.run(args, text=True, capture_output=True, check=False)


def run_interruption_checks(script: Path, fixtures: Path, event: dict[str, Any]) -> dict[str, Any]:
    results: dict[str, Any] = {}
    with tempfile.TemporaryDirectory(prefix="erp-cutover-interrupt-") as temporary:
        scratch = Path(temporary)
        for name, crash, expected_exit, rows_after_crash in (
            ("before_commit", "before-commit", 70, 0),
            ("after_commit", "after-commit", 71, 1),
        ):
            db_path = scratch / f"{name}.sqlite3"
            seed_state(db_path, fixtures)
            stage_payment(db_path, event, fixtures)
            crashed = invoke_worker(script, db_path, crash)
            require(crashed.returncode == expected_exit, f"{name}: worker exited {crashed.returncode}, expected {expected_exit}; stderr={crashed.stderr.strip()}")
            connection = database_connection(db_path)
            try:
                applied_after_crash = connection.execute("SELECT COUNT(*) FROM applied_payments").fetchone()[0]
                allocation_after_crash = connection.execute("SELECT COUNT(*) FROM allocations WHERE payment_ref = '2004'").fetchone()[0]
            finally:
                connection.close()
            require(applied_after_crash == rows_after_crash and allocation_after_crash == rows_after_crash, f"{name}: crash left an unexpected partial transaction")
            recovered = invoke_worker(script, db_path, None)
            require(recovered.returncode == 0, f"{name}: restart/replay failed: {recovered.stderr.strip()}")
            connection = database_connection(db_path)
            try:
                applied_after_replay = connection.execute("SELECT COUNT(*) FROM applied_payments").fetchone()[0]
                allocation_after_replay = connection.execute("SELECT COUNT(*) FROM allocations WHERE payment_ref = '2004'").fetchone()[0]
                invoice_open = connection.execute("SELECT open_minor FROM invoices WHERE invoice_id = 'T-I04'").fetchone()[0]
            finally:
                connection.close()
            require(applied_after_replay == 1 and allocation_after_replay == 1, f"{name}: replay did not apply exactly once")
            require(invoice_open == 63000, f"{name}: replay produced the wrong target invoice balance")
            results[name] = {
                "worker_exit_code": expected_exit,
                "applied_rows_after_interrupt": applied_after_crash,
                "allocation_rows_after_interrupt": allocation_after_crash,
                "applied_rows_after_restart": applied_after_replay,
                "allocation_rows_after_restart": allocation_after_replay,
                "invoice_open_minor_after_restart": invoice_open,
                "replay_idempotent": True,
            }
    return results


def db_snapshot(connection: sqlite3.Connection) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    invoices = [dict(row) for row in connection.execute("SELECT invoice_id, customer_id, currency, total_minor, open_minor FROM invoices ORDER BY invoice_id")]
    applied_by_invoice = {row["invoice_id"]: 0 for row in invoices}
    allocations: list[dict[str, Any]] = []
    for row in connection.execute("SELECT payment_ref, customer_id, invoice_id, amount_minor FROM allocations ORDER BY payment_ref, invoice_id"):
        allocation = dict(row)
        allocations.append(allocation)
        applied_by_invoice[allocation["invoice_id"]] += allocation["amount_minor"]
    for invoice in invoices:
        invoice["applied_minor"] = applied_by_invoice[invoice["invoice_id"]]
        require(invoice["total_minor"] - invoice["applied_minor"] == invoice["open_minor"], f"durable invoice {invoice['invoice_id']} open balance does not match allocation records")
    return invoices, allocations


def rust_reconcile(engine: Path, source_dir: Path, target_dir: Path, fixtures: Path) -> dict[str, Any]:
    result = subprocess.run(
        [str(engine), "reconcile-json", str(source_dir), str(target_dir), str(fixtures / "customer-map.tsv"), str(fixtures / "invoice-map.tsv")],
        text=True,
        capture_output=True,
        check=False,
    )
    require(result.returncode == 0, f"Rust reconciliation failed ({result.returncode}): {result.stderr.strip()}")
    try:
        parsed = json.loads(result.stdout)
    except json.JSONDecodeError as error:
        raise WorkflowError(f"Rust reconciliation emitted invalid JSON: {error}") from error
    require(isinstance(parsed, dict), "Rust reconciliation result must be an object")
    return parsed


def verify_reconciliation(name: str, reconciliation: dict[str, Any], expected: dict[str, Any]) -> None:
    case_expected = expected["cases"][name]
    target = reconciliation["target"]
    require(target["open_minor"] == case_expected["open_minor"], f"{name}: target open balance differs from fixtures/expected.json")
    source = reconciliation["source"]
    aggregate_matches = all(source[key] == target[key] for key in ("invoice_count", "allocation_count", "billed_minor", "applied_minor", "open_minor"))
    expected_aggregate = case_expected["aggregate_status"] == "match"
    require(aggregate_matches == expected_aggregate, f"{name}: aggregate comparison differs from fixtures/expected.json")

    actual_errors = []
    for issue in reconciliation["allocation_issues"]:
        expected_row = issue["expected"]
        actual_row = issue["actual"]
        actual_errors.append({
            "payment_ref": issue["payment_ref"],
            "expected": None if expected_row is None else {
                "customer_id": expected_row["customer_id"],
                "invoice_id": expected_row["invoice_id"],
                "amount_minor": expected_row["amount_minor"],
            },
            "actual": None if actual_row is None else {
                "customer_id": actual_row["customer_id"],
                "invoice_id": actual_row["invoice_id"],
                "amount_minor": actual_row["amount_minor"],
            },
        })
    require(actual_errors == case_expected["allocation_errors"], f"{name}: allocation findings differ from fixtures/expected.json")


def issue_counts(reconciliation: dict[str, Any]) -> dict[str, int]:
    return {
        "mapping": len(reconciliation["mapping_issues"]),
        "invoice": len(reconciliation["invoice_issues"]),
        "allocation": len(reconciliation["allocation_issues"]),
    }


def signoff_for(reconciliation: dict[str, Any], import_verified: bool, late_verified: bool) -> dict[str, Any]:
    blockers: list[str] = []
    if not import_verified:
        blockers.append("source_import_not_verified")
    for kind, count in issue_counts(reconciliation).items():
        if count:
            blockers.append(f"{kind}_issues:{count}")
    if reconciliation["open_delta_minor"] != 0:
        blockers.append(f"open_balance_delta_minor:{reconciliation['open_delta_minor']}")
    if not reconciliation["signoff_eligible"]:
        blockers.append("rust_reconciliation_not_eligible")
    if not late_verified:
        blockers.append("late_payment_apply_not_verified")
    return {"decision": "approved" if not blockers else "blocked", "eligible": not blockers, "blockers": blockers}


def amount_text(minor: int) -> str:
    sign = "-" if minor < 0 else ""
    value = abs(minor)
    return f"{sign}R{value // 100:,}.{value % 100:02d}"


def human_report(report: dict[str, Any]) -> str:
    lines = [
        "ERP Cutover Lab",
        f"Source cutoff: {report['cutoff_utc']}",
        f"Selected target: {report['signoff']['selected_target']}",
        f"Sign-off: {report['signoff']['decision'].upper()}",
        f"Source balances: billed {amount_text(report['import']['billed_minor'])}, applied {amount_text(report['import']['applied_minor'])}, open {amount_text(report['import']['open_minor'])}.",
        "",
        "Target reconciliation cases:",
    ]
    for name, case in report["cases"].items():
        summary = case["target"]
        lines.append(f"- {name}: open {amount_text(summary['open_minor'])}; sign-off {case['signoff']['decision']}.")
        for issue in case["allocation_issues"]:
            expected = issue["expected"]
            actual = issue["actual"]
            if expected is None:
                expected_text = "unexpected allocation"
            else:
                expected_text = f"expected {expected['customer_id']}/{expected['invoice_id']} {amount_text(expected['amount_minor'])}"
            if actual is None:
                actual_text = "actual missing"
            else:
                actual_text = f"actual {actual['customer_id']}/{actual['invoice_id']} {amount_text(actual['amount_minor'])}"
            lines.append(f"  payment {issue['payment_ref']}: {expected_text}; {actual_text}.")
        for issue in case["invoice_issues"]:
            lines.append(f"  invoice issue {issue['source_invoice_id']} -> {issue['target_invoice_id']}: {issue['status']}.")
        for issue in case["mapping_issues"]:
            lines.append(f"  mapping issue {issue['kind']}: {issue['message']}.")

    late = report["late_payment"]
    lines.extend([
        "",
        f"Late payment: {late['payment']['source_identity']} version {late['payment']['source_version']} applied {late['applied_count']} time(s); target invoice {late['payment']['target_invoice_id']} open {amount_text(late['target_invoice_open_minor'])}; total open {amount_text(late['open_minor'])}.",
        f"Subprocess recovery: before commit {late['interruption_checks']['before_commit']['applied_rows_after_restart']} allocation after restart; after commit {late['interruption_checks']['after_commit']['applied_rows_after_restart']} allocation after restart.",
        f"JSON evidence: {report['report_path']}",
    ])
    blockers = report["signoff"]["blockers"]
    if blockers:
        lines.append("Sign-off blockers: " + ", ".join(blockers))
    return "\n".join(lines) + "\n"


def atomic_write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary_name, path)
    finally:
        if os.path.exists(temporary_name):
            os.unlink(temporary_name)


def write_report_files(report_path: Path, human_path: Path, report: dict[str, Any], human: str) -> None:
    atomic_write(report_path, json.dumps(report, indent=2, sort_keys=True) + "\n")
    atomic_write(human_path, human)


def blocked_report(
    root: Path,
    report_path: Path,
    selected_target: str,
    *,
    phase: str,
    message: str | None = None,
) -> tuple[dict[str, Any], str]:
    if phase == "source_import_failed":
        import_status = "blocked"
        import_issues = [{"code": "SOURCE_IMPORT_FAILED", "message": message or "Source import failed."}]
        workflow_issues: list[dict[str, str]] = []
        blockers = ["source_import_failed"]
    elif phase == "workflow_incomplete":
        import_status = "not_started"
        import_issues = []
        workflow_issues = [{"code": "WORKFLOW_INCOMPLETE", "message": message or "Workflow did not complete."}]
        blockers = ["workflow_incomplete"]
    else:
        import_status = "not_completed"
        import_issues = []
        workflow_issues = [{"code": "WORKFLOW_FAILED", "message": message or "Workflow failed."}]
        blockers = ["workflow_failed"]

    try:
        crosswalks = read_reviewed_crosswalks(root / "fixtures")
    except Exception:
        crosswalks = {"customers": [], "invoices": []}
    report = {
        "schema_version": SCHEMA_VERSION,
        "generated_at_utc": datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
        "workflow_status": "running" if phase == "workflow_incomplete" else "blocked",
        "cutoff_utc": None,
        "currency": "ZAR",
        "import": {
            "status": import_status,
            "customer_count": None,
            "invoice_count": None,
            "payment_count": None,
            "allocation_count": None,
            "billed_minor": None,
            "applied_minor": None,
            "open_minor": None,
            "invoices": [],
            "allocations": [],
            "issues": import_issues,
        },
        "crosswalks": crosswalks,
        "workflow_issues": workflow_issues,
        "cases": {},
        "late_payment": None,
        "signoff": {
            "selected_target": selected_target,
            "decision": "blocked",
            "eligible": False,
            "blockers": blockers,
        },
        "report_path": str(report_path),
    }
    if phase == "source_import_failed":
        detail = f"Source import error: {message}"
    elif phase == "workflow_incomplete":
        detail = message or "Workflow did not finish."
    else:
        detail = f"Workflow error: {message}"
    human = "\n".join([
        "ERP Cutover Lab",
        "Source cutoff: unavailable",
        f"Selected target: {selected_target}",
        "Sign-off: BLOCKED",
        f"Import status: {import_status}",
        detail,
        "",
        f"JSON evidence: {report_path}",
        "",
    ])
    return report, human


def build_late_snapshot(source_dir: Path, event: dict[str, Any], target_invoices: list[dict[str, Any]], target_allocations: list[dict[str, Any]], temporary: Path) -> tuple[Path, Path]:
    source_invoices = [dict(row) for row in read_tsv(source_dir / "invoices.tsv", ["invoice_id", "customer_id", "currency", "total_minor"])]
    source_allocations = [dict(row) for row in read_tsv(source_dir / "allocations.tsv", ["payment_ref", "customer_id", "invoice_id", "amount_minor"])]
    source_allocations.append({
        "payment_ref": event["source_id"],
        "customer_id": event["customer_source_id"],
        "invoice_id": event["invoice_source_id"],
        "amount_minor": str(event["amount_minor"]),
    })
    source_late = temporary / "source-late"
    target_late = temporary / "target-late"
    write_snapshot(source_late, [
        {**row, "total_minor": int(row["total_minor"])}
        for row in source_invoices
    ], [
        {**row, "amount_minor": int(row["amount_minor"])}
        for row in source_allocations
    ])
    target_late.mkdir(parents=True, exist_ok=True)
    write_snapshot(target_late, target_invoices, target_allocations)
    return source_late, target_late


def run_workflow(root: Path, engine: Path, state_path: Path, report_path: Path, selected_target: str) -> tuple[dict[str, Any], str]:
    fixtures = root / "fixtures"
    qbo = fixtures / "qbo"
    report_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.parent.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(prefix="erp-cutover-import-") as import_temp:
        source_dir = Path(import_temp) / "source"
        try:
            imported = normalize_source(qbo, fixtures, source_dir)
            expected = validate_expected_source(imported, fixtures)
            event = parse_late_payment(fixtures / "cutover/late-payment.json", imported, fixtures)
        except Exception as error:
            raise SourceImportError(str(error)) from error
        crosswalks = read_reviewed_crosswalks(fixtures)

        reconciliations: dict[str, dict[str, Any]] = {}
        for name in ("target-aligned", "target-swapped", "target-incomplete"):
            reconciliations[name] = rust_reconcile(engine, source_dir, fixtures / name, fixtures)
            verify_reconciliation(name, reconciliations[name], expected)

        interruption_checks = run_interruption_checks(Path(__file__).resolve(), fixtures, event)
        stage_payment(state_path, event, fixtures)
        inserted = apply_staged_payment(state_path)
        replay_inserted = apply_staged_payment(state_path)
        require(inserted or replay_inserted is False, "late payment was not staged or replayed")
        require(replay_inserted is False, "late payment replay unexpectedly inserted a second application")

        connection = database_connection(state_path)
        try:
            applied_rows = connection.execute("SELECT * FROM applied_payments WHERE source_identity = ?", (event["source_identity"],)).fetchall()
            require(len(applied_rows) == 1, "late payment must have exactly one durable applied event")
            applied_row = applied_rows[0]
            require(applied_row["source_version"] == event["source_version"] and applied_row["payload_hash"] == event["payload_hash"], "durable applied event version or payload hash differs from CDC input")
            target_invoices, target_allocations = db_snapshot(connection)
        finally:
            connection.close()

        late_expected = expected["cases"]["late-payment"]
        late_invoice = next(row for row in target_invoices if row["invoice_id"] == late_expected["target_invoice_id"])
        target_open_minor = sum(row["open_minor"] for row in target_invoices)
        require(late_invoice["open_minor"] == late_expected["target_invoice_open_minor"], "late-payment target invoice balance differs from fixtures/expected.json")
        require(target_open_minor == late_expected["open_minor"], "late-payment total open balance differs from fixtures/expected.json")
        expected_late_delta = late_expected["applied_minor"] - expected["source"]["applied_minor"]
        require(applied_row["amount_minor"] == expected_late_delta, "durable late-payment amount differs from fixtures/expected.json")

        with tempfile.TemporaryDirectory(prefix="erp-cutover-late-reconcile-") as late_temp:
            source_late, target_late = build_late_snapshot(source_dir, event, target_invoices, target_allocations, Path(late_temp))
            late_reconciliation = rust_reconcile(engine, source_late, target_late, fixtures)
            require(late_reconciliation["signoff_eligible"], "late-payment reconciliation is not eligible")
            require(late_reconciliation["source"]["open_minor"] == late_expected["open_minor"], "late source open balance differs from expected fixture")
            require(late_reconciliation["target"]["open_minor"] == late_expected["open_minor"], "late target open balance differs from expected fixture")

        case_reports: dict[str, Any] = {}
        late_verified = (
            len(applied_rows) == 1
            and replay_inserted is False
            and late_reconciliation["signoff_eligible"]
            and target_open_minor == late_expected["open_minor"]
            and late_invoice["open_minor"] == late_expected["target_invoice_open_minor"]
        )
        for name, reconciliation in reconciliations.items():
            case_reports[name] = {
                "target": reconciliation["target"],
                "open_delta_minor": reconciliation["open_delta_minor"],
                "mapping_issues": reconciliation["mapping_issues"],
                "invoice_issues": reconciliation["invoice_issues"],
                "allocation_records": reconciliation["allocation_records"],
                "allocation_issues": reconciliation["allocation_issues"],
                "signoff": signoff_for(reconciliation, True, late_verified),
            }

        selected_reconciliation = reconciliations[selected_target]
        selected_signoff = signoff_for(selected_reconciliation, True, late_verified)
        report = {
            "schema_version": SCHEMA_VERSION,
            "generated_at_utc": datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
            "cutoff_utc": imported["cutoff_utc"],
            "currency": "ZAR",
            "workflow_status": "complete",
            "import": {
                "status": "verified",
                "customer_count": imported["customer_count"],
                "invoice_count": imported["invoice_count"],
                "payment_count": imported["payment_count"],
                "allocation_count": imported["allocation_count"],
                "billed_minor": imported["billed_minor"],
                "applied_minor": imported["applied_minor"],
                "open_minor": imported["open_minor"],
                "invoices": imported["invoices"],
                "allocations": imported["allocations"],
                "issues": [],
            },
            "crosswalks": crosswalks,
            "workflow_issues": [],
            "cases": case_reports,
            "late_payment": {
                "status": "verified" if late_verified else "blocked",
                "event_time_utc": event["event_time_utc"],
                "payment": {
                    "source_identity": event["source_identity"],
                    "source_id": event["source_id"],
                    "source_version": event["source_version"],
                    "payload_hash_sha256": event["payload_hash"],
                    "amount_minor": event["amount_minor"],
                    "source_customer_id": event["customer_source_id"],
                    "source_invoice_id": event["invoice_source_id"],
                    "target_customer_id": applied_row["customer_id"],
                    "target_invoice_id": applied_row["invoice_id"],
                },
                "applied_count": len(applied_rows),
                "replay_idempotent": replay_inserted is False,
                "target_invoice_open_minor": late_invoice["open_minor"],
                "open_minor": target_open_minor,
                "reconciliation": late_reconciliation,
                "interruption_checks": interruption_checks,
                "state_path": str(state_path),
            },
            "signoff": {
                "selected_target": selected_target,
                "decision": selected_signoff["decision"],
                "eligible": selected_signoff["eligible"],
                "blockers": selected_signoff["blockers"],
            },
            "report_path": str(report_path),
        }

    human = human_report(report)
    human_path = report_path.with_suffix(".txt")
    write_report_files(report_path, human_path, report, human)
    return report, human


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run the offline ERP Cutover Lab workflow")
    parser.add_argument("--root", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--engine", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--state", type=Path, help="SQLite durable staging database")
    parser.add_argument("--report", type=Path, help="JSON evidence output path")
    parser.add_argument("--target", choices=("target-aligned", "target-swapped", "target-incomplete"), default="target-aligned", help="target snapshot used for the sign-off decision")
    parser.add_argument("--apply-worker", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--db", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--crash", choices=("before-commit", "after-commit"), help=argparse.SUPPRESS)
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(sys.argv[1:] if argv is None else argv)
    if args.apply_worker:
        if args.db is None:
            print("apply worker requires --db", file=sys.stderr)
            return 2
        try:
            return run_apply_worker(args.db, args.crash)
        except Exception as error:
            print(str(error), file=sys.stderr)
            return 2
    if args.root is None or args.engine is None:
        print("workflow requires the Rust --root and --engine arguments", file=sys.stderr)
        return 2
    root = args.root.resolve()
    state_path = (args.state or (root / ".cutover/state.sqlite3")).resolve()
    report_path = (args.report or (root / "target/cutover-report.json")).resolve()
    human_path = report_path.with_suffix(".txt")
    if len({state_path, report_path, human_path.resolve()}) != 3:
        print("cutover blocked: state, JSON evidence and text evidence need distinct paths", file=sys.stderr)
        return 2
    initial_report, initial_human = blocked_report(
        root,
        report_path,
        args.target,
        phase="workflow_incomplete",
        message="Workflow started but has not produced verified evidence yet.",
    )
    try:
        write_report_files(report_path, human_path, initial_report, initial_human)
        report, human = run_workflow(root, args.engine.resolve(), state_path, report_path, args.target)
    except Exception as error:
        phase = "source_import_failed" if isinstance(error, SourceImportError) else "workflow_failed"
        failure_report, failure_human = blocked_report(
            root,
            report_path,
            args.target,
            phase=phase,
            message=str(error),
        )
        try:
            write_report_files(report_path, human_path, failure_report, failure_human)
        except OSError as write_error:
            print(f"cutover blocked: {error}; could not write blocked evidence: {write_error}", file=sys.stderr)
            return 2
        print(f"cutover blocked: {error}", file=sys.stderr)
        return 2
    sys.stdout.write(human)
    return 0 if report["signoff"]["eligible"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
