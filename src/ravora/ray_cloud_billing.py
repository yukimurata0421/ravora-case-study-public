#!/usr/bin/env python3
"""Fetch Google Cloud's monthly cost for the configured Ray project and services."""

import argparse
from datetime import datetime
from decimal import Decimal, DecimalException
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import time
from zoneinfo import ZoneInfo


PACIFIC = ZoneInfo("America/Los_Angeles")
SCHEMA = "ravora.ray_public_observation.v10"
DEFAULT_CONFIG = Path.home() / ".config/ravora/ray-cloud-billing.json"
DEFAULT_SNAPSHOT = Path.home() / ".local/state/ravora/ray-cloud-billing.json"
MAX_AGE = 12 * 3600
REFRESH_INTERVAL = 6 * 3600
SERVICES = ("gemini", "tts", "stt")
PROJECT = r"[a-z][a-z0-9-]{4,29}"

QUERY = """
SELECT
  currency,
  CAST(SUM(CAST(cost AS NUMERIC) + COALESCE((
    SELECT SUM(CAST(credit.amount AS NUMERIC)) FROM UNNEST(credits) AS credit
  ), 0)) AS STRING) AS net_cost,
  UNIX_SECONDS(MAX(export_time)) AS exported_at,
  UNIX_SECONDS(MAX(usage_start_time)) AS latest_usage_at
FROM `{table}`
WHERE project.id = @ray_project
  AND service.id IN UNNEST(@services)
  AND invoice.month = @invoice_month
GROUP BY currency
"""


class BillingPending(Exception):
    """Google has yet to export rows for the configured scope and month."""


def invoice_month(now):
    return datetime.fromtimestamp(now, PACIFIC).strftime("%Y-%m")


def validate(snapshot, now):
    fields = {"month", "currency", "net_cost", "services", "exported_at", "latest_usage_at", "fetched_at"}
    if not isinstance(snapshot, dict) or snapshot.keys() != fields:
        raise ValueError("SNAPSHOT_FIELDS")
    month, currency = snapshot["month"], snapshot["currency"]
    services = snapshot["services"]
    exported_at, fetched_at = snapshot["exported_at"], snapshot["fetched_at"]
    latest_usage_at = snapshot["latest_usage_at"]
    cost = snapshot["net_cost"]
    if (
        month != invoice_month(now)
        or not isinstance(currency, str)
        or not re.fullmatch(r"[A-Z]{3}", currency)
        or not isinstance(services, list)
        or not services
        or services != [name for name in SERVICES if name in services]
        or type(cost) not in (int, float)
        or not -1e12 <= cost <= 1e12
        or type(exported_at) not in (int, float)
        or type(fetched_at) not in (int, float)
        or type(latest_usage_at) not in (int, float)
        or not 0 < latest_usage_at <= exported_at <= fetched_at <= now + 10
        or fetched_at < now - MAX_AGE
    ):
        raise ValueError("SNAPSHOT_INVALID")
    return snapshot


def read_snapshot(path, now):
    try:
        with path.open("rb") as source:
            raw = source.read(2049)
        if len(raw) <= 2048:
            return validate(json.loads(raw), now)
    except (OSError, ValueError):
        pass
    return None


def fetch(config, now, run=subprocess.run):
    table, project = config["table"], config["ray_project"]
    service_ids = config["service_ids"]
    if (
        not re.fullmatch(rf"{PROJECT}\.[A-Za-z0-9_]+\.gcp_billing_export_(?:resource_)?v1_[A-Z0-9_]+", table)
        or not re.fullmatch(PROJECT, project)
        or not isinstance(service_ids, dict)
        or not service_ids
        or not service_ids.keys() <= set(SERVICES)
        or not all(isinstance(value, str) and re.fullmatch(r"[0-9A-F]{4}(?:-[0-9A-F]{4}){2}", value)
                   for value in service_ids.values())
        or len(set(service_ids.values())) != len(service_ids)
        or not re.fullmatch(r"[A-Za-z0-9-]+", config["location"])
    ):
        raise ValueError("CONFIG_INVALID")
    month = invoice_month(now)
    command = [
        "bq", "--format=prettyjson", f"--project_id={table.split('.')[0]}",
        f"--location={config['location']}", "query", "--use_legacy_sql=false",
        "--maximum_bytes_billed=104857600", "--max_rows=10",
        f"--parameter=ray_project:STRING:{project}",
        f"--parameter=invoice_month:STRING:{month.replace('-', '')}",
        f"--parameter=services:ARRAY<STRING>:{json.dumps(list(service_ids.values()))}",
        QUERY.format(table=table),
    ]
    result = run(command, capture_output=True, text=True, timeout=60)
    if result.returncode:
        if re.search(r"\bnot found:\s+table\b", f"{result.stdout}\n{result.stderr}", re.IGNORECASE):
            raise BillingPending("Table not ready")
        raise RuntimeError("BIGQUERY_QUERY_FAILED")
    rows = json.loads(result.stdout)
    if rows == []:
        raise BillingPending("No usage rows yet")
    if not isinstance(rows, list) or len(rows) != 1:
        raise ValueError("NO_UNIQUE_CURRENCY_TOTAL")
    row = rows[0]
    snapshot = {
        "month": month,
        "currency": row["currency"],
        "net_cost": float(Decimal(row["net_cost"]).quantize(Decimal("0.000001"))),
        "services": [name for name in SERVICES if name in service_ids],
        "exported_at": int(row["exported_at"]),
        "latest_usage_at": int(row["latest_usage_at"]),
        "fetched_at": time.time(),
    }
    return validate(snapshot, now=max(now, snapshot["fetched_at"]))


def write_snapshot(path, snapshot):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, mode="w", delete=False) as stream:
        pending = Path(stream.name)
        try:
            json.dump(snapshot, stream, allow_nan=False)
            stream.flush()
            os.fsync(stream.fileno())
            os.replace(pending, path)
        finally:
            pending.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    parser.add_argument("--snapshot", type=Path, default=DEFAULT_SNAPSHOT)
    parser.add_argument("--force", action="store_true")
    args = parser.parse_args()
    try:
        now = time.time()
        previous = read_snapshot(args.snapshot, now)
        if not args.force and previous and now - previous["fetched_at"] < REFRESH_INTERVAL:
            return 0
        config = json.loads(args.config.read_text())
        snapshot = fetch(config, now)
        write_snapshot(args.snapshot, snapshot)
    except BillingPending as pending:
        print(f"Ray billing export pending: {pending}")
        return 0
    except (OSError, KeyError, TypeError, ValueError, RuntimeError, DecimalException,
            subprocess.TimeoutExpired) as error:
        print(f"Ray billing refresh failed ({type(error).__name__})")
        return 1
    print("Ray billing snapshot refreshed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
