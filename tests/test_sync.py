"""Offline unit tests for scripts/run_sync.py and scripts/sheets_client.py."""

import datetime
import pathlib
import sys
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import audit_transactions as audit  # noqa: E402
import run_sync  # noqa: E402
import sheets_client as sc  # noqa: E402


class _FakeSheetsClient:
    def __init__(self, ranges: dict[str, list[list[str]]]):
        self.ranges = ranges
        self.applied_batches: list[list[dict]] = []

    def read_range(self, spreadsheet_id: str, a1_range: str) -> list[list[str]]:
        return self.ranges.get(a1_range, [])

    def apply_batch(self, spreadsheet_id: str, ops: list[dict]) -> int:
        self.applied_batches.append(ops)
        return len(ops)


class TestRunSync(unittest.TestCase):
    def _ts(self, y: int, m: int, d: int) -> int:
        return int(datetime.datetime(y, m, d, 12, 0, tzinfo=datetime.timezone.utc).timestamp())

    def test_run_sync_processes_form_rule_then_audits_transactions_with_new_override(self):
        _, _, fallback_db = audit.load_index_metadata()

        def dicts_to_matrix(rows, headers):
            return [headers] + [[r.get(h, "") for h in headers] for r in rows]

        card_headers = ["Card Name", "Issuer", "Network", "Annual Fee", "Cardholder", "Base Earn Rate", "Bonus Categories & Multipliers", "Preference"]
        rule_headers = ["Category", "#1 Best Card", "#1 Earn Rate", "#1 Key Condition / Notes", "#2 Best Card", "#2 Earn Rate", "Watch-Out"]
        override_headers = ["Merchant Name", "Keywords / Aliases", "Best Card", "Effective Rate", "Backup Card", "MCC / Category Note", "Linked Category"]

        fake_client = _FakeSheetsClient(
            {
                "Cards!A1:Z200": dicts_to_matrix(fallback_db["cards"], card_headers),
                "Category_Rules!A1:Z200": dicts_to_matrix(fallback_db["categoryRules"], rule_headers),
                "Merchant_Overrides!A1:Z500": dicts_to_matrix(fallback_db["merchantOverrides"], override_headers),
                "Audit_Findings!A1:L500": [
                    audit.AUDIT_HEADERS,
                    [
                        "2026-12-04", "$2.78", "CVS", "CVS Pharmacy", "Discover It", "Yael",
                        "Chase Freedom Flex", "3%", "Dismissed", "$0.00", "", "2026-12-05 08:00",
                    ],
                ],
                "'Form Responses 1'!A1:D500": [
                    ["Timestamp", "Request", "Details", "Status"],
                    ["12/12/2026 15:39:01", "Ca Del Sole is a restaurant", "", ""],
                    ["12/11/2026 10:00:00", "Already Handled is groceries", "", "Processed (2026-12-11)"],
                    ["12/13/2026 09:10:00", "[FIX ME] US Postal Service: Not streaming", '{"type":"fix_me","query":"US Postal Service","feedback":"Not streaming"}', ""],
                ],
            }
        )

        simplefin_payload = {
            "accounts": [
                {
                    "id": "acc-flex",
                    "name": "Chase Freedom Flex (3519)",
                    "org": {"name": "Chase Bank", "domain": "www.chase.com"},
                    "transactions": [
                        {
                            "id": "t-cadelsole",
                            "posted": self._ts(2026, 11, 29),
                            "amount": "-366.77",
                            "payee": "Sole",
                            "description": "CA DEL SOLE",
                        }
                    ],
                },
                {
                    "id": "acc-disc",
                    "name": "Discover it (1510)",
                    "org": {"name": "Capital One", "domain": "www.capitalone.com"},
                    "transactions": [
                        {
                            "id": "t-cvs",
                            "posted": self._ts(2026, 12, 4),
                            "amount": "-2.78",
                            "payee": "CVS",
                            "description": "CVS/PHARMACY #09858",
                        }
                    ],
                },
            ]
        }

        summary = run_sync.run_sync(
            fake_client,
            "FAKE_SHEET_ID",
            "https://user:pass@example.invalid/simplefin",
            simplefin_payload=simplefin_payload,
        )

        self.assertEqual(summary["rules_processed"], 1)
        self.assertEqual(summary["rules_for_review"], 1)
        self.assertEqual(summary["rules_skipped"], 0)
        self.assertEqual(summary["transactions_audited"], 2)
        # CA DEL SOLE resolved as OK (Form rule ran before audit); CVS kept Dismissed!
        self.assertEqual(summary["status_counts"], {"OK": 1, "Dismissed": 1})

        # Batch 1: Merchant_Overrides append + Form Responses 1 Processed + Needs Code Review
        self.assertEqual(len(fake_client.applied_batches), 2)
        override_batch = fake_client.applied_batches[0]
        self.assertEqual(override_batch[0]["op"], "append")
        self.assertEqual(override_batch[0]["data"][0][0], "Ca Del Sole")
        self.assertEqual(override_batch[1]["range"], "'Form Responses 1'!D2")
        self.assertEqual(override_batch[2]["range"], "'Form Responses 1'!D4")
        self.assertIn("Needs Code Review", override_batch[2]["data"][0][0])

        # Batch 2: Audit_Findings clear + write with Missed Cash Back
        audit_batch = fake_client.applied_batches[1]
        self.assertEqual(audit_batch[0]["op"], "clear")
        self.assertEqual(audit_batch[1]["op"], "write")
        written_rows = audit_batch[1]["data"]
        self.assertEqual(written_rows[0], audit.AUDIT_HEADERS)
        self.assertEqual(len(written_rows), 3)

    def test_matrix_to_dicts_and_workflow_template(self):
        dicts = sc.matrix_to_dicts([["A", "B"], ["1", "two"], ["", ""]])
        self.assertEqual(dicts, [{"A": "1", "B": "two"}])

        wf = (ROOT / "scripts" / "github-actions-template" / "daily-sync.yml").read_text(encoding="utf-8")
        self.assertIn("python scripts/run_sync.py", wf)
        self.assertIn("scripts/requirements.txt", wf)
        self.assertIn("SIMPLEFIN_ACCESS_URL", wf)
        self.assertIn("GOOGLE_SERVICE_ACCOUNT_JSON", wf)


if __name__ == "__main__":
    unittest.main(verbosity=2)
