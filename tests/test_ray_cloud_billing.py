from datetime import datetime
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch


from ravora import ray_cloud_billing as billing

NOW = datetime.fromisoformat("2026-11-29T20:00:00+09:00").timestamp()
CONFIG = {
    "table": "fixture-project.test_billing.gcp_billing_export_v1_AAAA_BBBB_CCCC",
    "ray_project": "fixture-project",
    "location": "US",
    "service_ids": {"gemini": "AAAA-BBBB-CCCC", "tts": "DDDD-EEEE-FFFF"},
}


class RayCloudBillingTests(unittest.TestCase):
    def query(self, rows):
        def run(command, **options):
            self.assertIn("--maximum_bytes_billed=104857600", command)
            self.assertIn("--parameter=invoice_month:STRING:202611", command)
            self.assertIn("WHERE project.id = @ray_project", command[-1])
            self.assertEqual(options["timeout"], 60)
            return subprocess.CompletedProcess(command, 0, json.dumps(rows))
        with patch.object(billing.time, "time", return_value=NOW):
            return billing.fetch(CONFIG, NOW, run=run)

    def test_provider_rows_preserve_currency_and_negative_credits(self):
        rows = [{"currency": "JPY", "net_cost": "-2.7123456", "latest_usage_at": str(int(NOW - 60)),
                 "exported_at": str(int(NOW - 30))}]
        result = self.query(rows)
        self.assertEqual(result["net_cost"], -2.712346)
        self.assertEqual(result["services"], ["gemini", "tts"])
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "billing.json"
            billing.write_snapshot(path, result)
            self.assertEqual(billing.read_snapshot(path, NOW), result)
            self.assertIsNone(billing.read_snapshot(path, NOW + billing.MAX_AGE + 1))
            self.assertIsNone(billing.read_snapshot(path, NOW + 3 * 86400))
            path.write_text(json.dumps(result | {"project_id": "unexpected"}))
            self.assertIsNone(billing.read_snapshot(path, NOW))

    @unittest.skipUnless(__import__("importlib.util").util.find_spec("jsonschema"), "observations extra required")
    def test_observation_collector_accepts_only_current_aggregate_fields(self):
        from ravora.ray_public_contract import validate
        from ravora.ray_page import render
        from ravora.database import Database
        from ravora.ray_public import project
        with tempfile.TemporaryDirectory() as folder:
            with Database(Path(folder) / 'test.db').connect() as db:
                report = project(db, NOW)
        now = report['generated_at']
        report['schema'] = billing.SCHEMA
        report['billing'] = dict(month=billing.invoice_month(now), currency='USD', net_cost=-1.25,
                                 services=['tts'], exported_at=now-20, latest_usage_at=now-30, fetched_at=now)
        self.assertEqual(validate(report, now), report)
        display = report | {'pipeline':report['pipeline'] | {'collected_at': now}}
        self.assertIn('-1.250000 USD', render(display))
        report['billing']['project_id'] = 'fixture'
        with self.assertRaises(ValueError):
            validate(report, now)

    def test_missing_rows_and_mixed_currencies_are_unknown(self):
        with self.assertRaises(billing.BillingPending):
            self.query([])
        with self.assertRaisesRegex(ValueError, "NO_UNIQUE_CURRENCY_TOTAL"):
            self.query([{"currency": "JPY"}, {"currency": "USD"}])

    def test_missing_table_when_bq_wraps_the_error(self):
        def run(command, **options):
            return subprocess.CompletedProcess(command, 1, "Error: Not found:\nTable\n[table]")
        with self.assertRaisesRegex(billing.BillingPending, "Table not ready"):
            billing.fetch(CONFIG, NOW, run=run)


if __name__ == "__main__":
    unittest.main()
