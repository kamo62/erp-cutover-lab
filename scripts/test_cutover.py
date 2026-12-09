import copy
from contextlib import redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

from scripts.cutover import (
    WorkflowError,
    main,
    money_minor,
    normalize_source,
    parse_late_payment,
    read_reviewed_crosswalks,
    run_interruption_checks,
    stage_payment,
    validate_expected_source,
)


ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "fixtures"


class ImportTests(unittest.TestCase):
    def test_pages_normalize_to_fixture_ids_links_split_and_balances(self):
        with tempfile.TemporaryDirectory(prefix="erp-cutover-test-import-") as temporary:
            scratch = Path(temporary) / "source"
            source = normalize_source(FIXTURES / "qbo", FIXTURES, scratch)
            expected = validate_expected_source(source, FIXTURES)

        self.assertEqual(source["cutoff_utc"], "2026-01-31T16:00:00Z")
        self.assertEqual((source["customer_count"], source["invoice_count"], source["payment_count"]), (3, 4, 3))
        self.assertEqual((source["billed_minor"], source["applied_minor"], source["open_minor"]), (330000, 65000, 265000))
        self.assertEqual(len(source["allocations"]), 4)
        self.assertEqual(sum(row["payment_ref"] == "2003" for row in source["allocations"]), 2)
        self.assertEqual(expected["source"]["open_by_invoice_minor"]["1003"], 45000)
        maps = read_reviewed_crosswalks(FIXTURES)
        self.assertEqual(maps["customers"][0], {"source_customer_id": "101", "target_customer_id": "T-C01"})
        self.assertEqual(len(maps["customers"]), 3)
        self.assertEqual(len(maps["invoices"]), 4)

    def test_subcent_money_is_rejected_without_rounding(self):
        with self.assertRaisesRegex(WorkflowError, "precision below cents"):
            money_minor("1.001", "test money")


class DurableApplyTests(unittest.TestCase):
    def _event(self, scratch: Path):
        source = normalize_source(FIXTURES / "qbo", FIXTURES, scratch / "source")
        return parse_late_payment(FIXTURES / "cutover/late-payment.json", source, FIXTURES)

    def test_replay_rejects_identity_version_and_payload_changes(self):
        with tempfile.TemporaryDirectory(prefix="erp-cutover-test-conflict-") as temporary:
            scratch = Path(temporary)
            event = self._event(scratch)
            state = scratch / "state.sqlite3"
            stage_payment(state, event, FIXTURES)

            bad_identity = copy.deepcopy(event)
            bad_identity["source_id"] = "9999"
            with self.assertRaisesRegex(WorkflowError, "identity does not match"):
                stage_payment(state, bad_identity, FIXTURES)

            bad_version = copy.deepcopy(event)
            bad_version["source_version"] = "1"
            with self.assertRaisesRegex(WorkflowError, "identity, version or payload changed"):
                stage_payment(state, bad_version, FIXTURES)

            bad_payload = copy.deepcopy(event)
            bad_payload["payload_hash"] = "0" * 64
            with self.assertRaisesRegex(WorkflowError, "identity, version or payload changed"):
                stage_payment(state, bad_payload, FIXTURES)

    def test_process_death_on_both_sides_of_commit_recovers_once(self):
        with tempfile.TemporaryDirectory(prefix="erp-cutover-test-import-") as temporary:
            source = normalize_source(FIXTURES / "qbo", FIXTURES, Path(temporary) / "source")
            event = parse_late_payment(FIXTURES / "cutover/late-payment.json", source, FIXTURES)
            results = run_interruption_checks(ROOT / "scripts/cutover.py", FIXTURES, event)
        self.assertEqual(results["before_commit"]["applied_rows_after_interrupt"], 0)
        self.assertEqual(results["before_commit"]["applied_rows_after_restart"], 1)
        self.assertEqual(results["after_commit"]["applied_rows_after_interrupt"], 1)
        self.assertEqual(results["after_commit"]["applied_rows_after_restart"], 1)
        self.assertTrue(results["before_commit"]["replay_idempotent"])
        self.assertTrue(results["after_commit"]["replay_idempotent"])

    def test_malformed_export_replaces_previous_approved_evidence(self):
        with tempfile.TemporaryDirectory(prefix="erp-cutover-test-failure-report-") as temporary:
            root = Path(temporary)
            shutil.copytree(FIXTURES, root / "fixtures")
            invoice_page = root / "fixtures/qbo/invoices-page-1.json"
            payload = json.loads(invoice_page.read_text(encoding="utf-8"))
            payload["QueryResponse"]["startPosition"] = 2
            invoice_page.write_text(json.dumps(payload), encoding="utf-8")
            report_path = root / "target/cutover-report.json"
            report_path.parent.mkdir(parents=True)
            report_path.write_text(json.dumps({"signoff": {"eligible": True}}), encoding="utf-8")

            with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                exit_code = main([
                    "--root", str(root),
                    "--engine", str(ROOT / "target/debug/erp-cutover-lab"),
                    "--report", str(report_path),
                    "--target", "target-swapped",
                ])
            report = json.loads(report_path.read_text(encoding="utf-8"))
            html_path = root / "target/cutover-review.html"
            rendered = subprocess.run(
                [sys.executable, str(ROOT / "scripts/render_review.py"), str(report_path), str(html_path)],
                text=True,
                capture_output=True,
                check=False,
            )
            html = html_path.read_text(encoding="utf-8") if html_path.is_file() else ""

        self.assertEqual(exit_code, 2)
        self.assertEqual(report["workflow_status"], "blocked")
        self.assertEqual(report["cutoff_utc"], None)
        self.assertEqual(report["import"]["status"], "blocked")
        self.assertEqual(report["import"]["issues"][0]["code"], "SOURCE_IMPORT_FAILED")
        self.assertEqual(report["signoff"]["selected_target"], "target-swapped")
        self.assertFalse(report["signoff"]["eligible"])
        self.assertIn("source_import_failed", report["signoff"]["blockers"])
        self.assertEqual(report["cases"], {})
        self.assertIsNone(report["late_payment"])
        self.assertEqual(rendered.returncode, 0, rendered.stderr)
        self.assertIn("SOURCE_IMPORT_FAILED", html)

    def test_overlapping_output_paths_leave_existing_state_untouched(self):
        with tempfile.TemporaryDirectory(prefix="erp-cutover-test-output-paths-") as temporary:
            state = Path(temporary) / "state.json"
            state.write_bytes(b"durable state")
            with redirect_stderr(io.StringIO()) as errors:
                exit_code = main([
                    "--root", str(ROOT),
                    "--engine", str(ROOT / "target/debug/erp-cutover-lab"),
                    "--state", str(state),
                    "--report", str(state),
                ])
            self.assertEqual(exit_code, 2)
            self.assertIn("need distinct paths", errors.getvalue())
            self.assertEqual(state.read_bytes(), b"durable state")


if __name__ == "__main__":
    unittest.main()
