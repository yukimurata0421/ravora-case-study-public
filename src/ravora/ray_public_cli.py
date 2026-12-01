#!/usr/bin/env python3
"""Print Ray's public observation JSON (aggregates only) from a read-only SQLite snapshot.

The site validates this export before writing its public snapshot.
"""
import argparse
from pathlib import Path
import sqlite3
import sys
import time


from ravora.database import Database
from ravora.budget_status import scheduled_limits
from ravora.settings import load_settings, SettingsError
from ravora.ray_cloud_billing import DEFAULT_SNAPSHOT, SCHEMA as BILLING_SCHEMA, read_snapshot
from ravora.ray_public import dumps, project


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--db', type=Path, default=Path('state/conversation.sqlite3'))
    parser.add_argument('--billing-snapshot', type=Path, default=DEFAULT_SNAPSHOT)
    args = parser.parse_args()
    try:
        with Database.existing(args.db, readonly=True).connect() as db:
            db.execute('BEGIN')
            try:
                limits = scheduled_limits(load_settings(Path('.env'), environ={}))
            except (SettingsError, ValueError, OSError):
                limits = None
            value = project(db, time.time(), limits)
    except (ValueError, OSError, KeyError, sqlite3.Error) as exc:
        parser.exit(1, f'{type(exc).__name__}\n')
    billing = read_snapshot(args.billing_snapshot, value['generated_at'])
    if billing is not None:
        value.update(schema=BILLING_SCHEMA, billing=billing)
    print(dumps(value))


if __name__ == '__main__':
    main()
