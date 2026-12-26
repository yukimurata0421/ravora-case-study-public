# Rehearse a storage migration

The [offline conversation](../README.md#offline-console) uses SQLite.
The optional storage example runs PostgreSQL and Redis on private Unix
sockets. DuckDB computes aggregate measurements. You can run the example
on generated data without copying chat logs or connecting to a broadcaster.

## Run it on Linux

Use an unprivileged account, Python 3.13 or newer and at least 2 GiB of
free space in `/dev/shm`. Install PostgreSQL 18 with its command-line tools
and the vector extension, and Redis 8. The rehearsal starts its own
temporary instances. Leave any system services alone.

Run from the root of this checkout. Set `PG_BIN` to the directory that
contains `initdb`, `postgres`, `pg_dump` and `pg_restore`. Check that
`pg_config` reports the same installation as the vector extension.

```bash
python3 -m venv .venv
.venv/bin/python -m pip install '.[console,observations,youtube-live,storage]'
PG_BIN="$(pg_config --bindir)"
.venv/bin/python scripts/ray_data_trial.py \
  --postgres-bin "$PG_BIN" --redis-server "$(command -v redis-server)" \
  --verify --compare
```

The [trial](../scripts/ray_data_trial.py) makes an empty ledger,
checks concurrent writers, stops its disposable cache, restarts its
database and restores a backup to a second database. The
[integration cases](../tests/test_ray_data_trial.py) also test a change of
storage engine in both directions. A feature already marked as complete
and one added after the switch must both survive the return to SQLite.

Check these fields in the final report.

| Field | Expected | Meaning |
| --- | --- | --- |
| `source` | `synthetic` | Only generated data entered the rehearsal. |
| `isolation.blocked_network` | `0` | The trial did not try to open an external connection. |
| `isolation.blocked_database` | `0` | All database opens were within the trial’s scope. |
| `redis_stop_fallback` | `true` | The local path continued when the cache stopped. |
| `unknown_retained_after_restart` | `true` | An unresolved request stayed reserved. |
| `restore.matched` | `true` | The restored tables matched their source. |

Timing fields describe this run on your machine. They do not measure
speech recognition, a remote text model, audio generation or viewer latency.

## How the switch works

- [Database routing](../src/ravora/database.py) reads `RAVORA_DATA_BINDING`
  when opening a shared store. With no binding, a fresh checkout uses SQLite.
  The [runtime](../src/ravora/postgres/runtime.py) checks the state directory,
  socket, schema and SQL digest. All processes sharing a ledger need the same
  setting before writes resume. A bad binding must fail closed.
- [PostgreSQL](../src/ravora/postgres/migration.py) holds conversations,
  evidence, privacy decisions, reservations, news and expression history.
  [Archive import](../src/ravora/postgres/archives.py) checks the source
  schema before copying related tables.
- [Redis](../src/ravora/postgres/transient.py) stores short-lived state.
  Local ownership still determines playback order. This implementation
  provides no handoff of speaker ownership between machines.
- [DuckDB](../src/ravora/postgres/analytics.py) produces reports on demand.
  Check sample counts and held replies before comparing latency percentiles.

## Return to SQLite

Use the rehearsal’s `test_public_archive_routing_and_return_to_sqlite`
as a worked example. Stop related writers and take a current backup before
switching. Once PostgreSQL has accepted writes, an old SQLite copy may
lack new spending and opt-outs. Run the [return exporter](../src/ravora/postgres/rollback.py)
from a maintenance process without an active binding. Choose a new output
directory. It creates a unified schema-42 ledger, legacy files under
`state/` and a `verified.json` receipt after the checks finish.

For this package, use `unified.sqlite3` as `conversation.sqlite3` in a fresh
state directory with the exported auxiliary files. Keep the schema-40
ledger and split speech history together for older readers. Check the
turns, privacy commands, budget holds and article history before opening
the new directory for writes. Retain both the pre-switch backup and the
original export for investigation. The rehearsal leaves existing user
services and configuration alone.
