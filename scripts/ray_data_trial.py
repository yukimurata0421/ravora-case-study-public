#!/usr/bin/env python3
"""日本語枠のデータ構成を一時環境で試す。指定時だけ移行元SQLiteを読み取り専用で開く。"""

import argparse
import contextlib
import json
import os
from pathlib import Path
import pwd
import re
import resource
import shutil
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


@contextlib.contextmanager
def cluster(binpath, folder):
    if os.geteuid() == 0 or folder.stat().st_mode & 0o077:
        raise ValueError('PRIVATE_OWNER_REQUIRED')
    username = pwd.getpwuid(os.geteuid()).pw_name
    root = folder / 'cluster'
    sock = folder / 'pg'
    sock.mkdir(mode=0o700)
    if len(str(sock).encode()) > 85:
        raise ValueError('SOCKET_PATH_TOO_LONG')

    def run(tool, *args):
        return subprocess.run(
            [str(binpath / tool), *args],
            cwd=folder,
            check=True,
            timeout=45,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
        )

    run(
        'initdb',
        '-U',
        username,
        '--auth-local=peer',
        '--auth-host=reject',
        '--no-locale',
        '--encoding=UTF8',
        '--data-checksums',
        '-D',
        str(root),
    )
    with (root / 'postgresql.conf').open('a') as conf:
        conf.write(f"""
listen_addresses=''
unix_socket_directories='{sock}'
unix_socket_permissions=0700
shared_buffers='24MB'
work_mem='4MB'
maintenance_work_mem='16MB'
temp_file_limit='128MB'
min_wal_size='32MB'
max_wal_size='192MB'
wal_compression=on
max_connections=24
max_worker_processes=2
max_parallel_workers_per_gather=0
timezone='Asia/Tokyo'
jit=off
io_method=sync
fsync=on
synchronous_commit=on
log_min_error_statement=panic
log_parameter_max_length_on_error=0
log_statement=none
log_error_verbosity=terse
""")
    try:
        run('pg_ctl', '-D', str(root), '-l', str(folder / 'startup.log'), '-w', '-t', '30', 'start')
        import psycopg

        with psycopg.connect(
            host=str(sock),
            port=5432,
            dbname='postgres',
            user=username,
            requirepeer=username,
            connect_timeout=3,
            autocommit=True,
        ) as db:
            require(db.execute('show listen_addresses').fetchone() == ('',), 'PG_TCP_ENABLED')
            require(Path(db.execute('show data_directory').fetchone()[0]) == root, 'UNEXPECTED_DATA_DIRECTORY')
            db.execute('CREATE DATABASE ray_dev')
        with psycopg.connect(
            host=str(sock),
            port=5432,
            dbname='ray_dev',
            user=username,
            requirepeer=username,
            connect_timeout=3,
            autocommit=True,
        ) as db:
            db.execute('CREATE EXTENSION vector')
            require(
                db.execute("SELECT '[1,0]'::vector <=> '[0,1]'::vector").fetchone() == (1.0,), 'VECTOR_REQUIRED'
            )

        def restart():
            run('pg_ctl', '-D', str(root), '-m', 'fast', '-w', '-t', '30', 'stop')
            run('pg_ctl', '-D', str(root), '-l', str(folder / 'startup.log'), '-w', '-t', '30', 'start')

        yield sock, restart
    finally:
        if (root / 'postmaster.pid').exists():
            run('pg_ctl', '-D', str(root), '-m', 'fast', '-w', '-t', '30', 'stop')
        if (root / 'postmaster.pid').exists():
            raise RuntimeError('POSTMASTER_UNRESOLVED')


@contextlib.contextmanager
def transient(binary, folder):
    import redis

    path = folder / 'cache.sock'
    # このプロセスが所有する試験用ソケット以外からは接続できない。
    if path.exists() or path.is_symlink():
        raise FileExistsError('REDIS_SOCKET_EXISTS')
    command = [
        str(binary),
        '--port',
        '0',
        '--unixsocket',
        str(path),
        '--unixsocketperm',
        '700',
        '--save',
        '',
        '--appendonly',
        'no',
        '--daemonize',
        'no',
        '--protected-mode',
        'yes',
        '--maxmemory',
        '32mb',
        '--maxmemory-policy',
        'noeviction',
        '--dir',
        str(folder),
        '--loglevel',
        'warning',
        '--logfile',
        str(folder / 'redis.log'),
    ]
    cache = subprocess.Popen(command, cwd=folder, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL)
    try:
        for _ in range(200):
            if cache.poll() is not None:
                raise RuntimeError('REDIS_FAILED')
            if path.is_socket():
                break
            time.sleep(0.01)
        else:
            raise TimeoutError('REDIS_SOCKET')
        with redis.Redis(unix_socket_path=str(path), socket_timeout=1) as client:
            config = client.config_get('port', 'appendonly', 'save')
            if config != {'port': '0', 'appendonly': 'no', 'save': ''}:
                raise RuntimeError('REDIS_PERSISTENCE_OR_TCP')
        yield path
    finally:
        if cache.poll() is None:
            cache.terminate()
            cache.wait(10)


def guard(base, source, *, cache=None):
    from ravora.postgres.archives import paths

    checks = dict(redis_connections=0, blocked_network=0, blocked_database=0)
    allowed = set()
    if source is not None:
        files = [source / 'conversation.sqlite3', source / 'ja-features/speech.sqlite3']
        files.extend(p for _, _, p in paths(source))
        allowed = {p.as_uri() + '?mode=ro' for p in files}

    cache = base / 'cache.sock' if cache is None else cache.resolve(strict=True)
    require(cache.is_relative_to(base), 'LOCAL_CACHE_REQUIRED')

    def local(event, args):
        if event == 'socket.connect' and str(args[1]) == str(cache):
            checks['redis_connections'] += 1
            return
        if event in ('socket.connect', 'socket.getaddrinfo'):
            checks['blocked_network'] += 1
            raise ValueError('LOCAL_TRIAL_ONLY')
        if event == 'sqlite3.connect':
            name = str(args[0])
            if name in allowed or name == ':memory:':
                return
            from urllib.parse import urlsplit, unquote

            path = Path(unquote(urlsplit(name).path)) if name.startswith('file:') else Path(name)
            if not path.resolve().is_relative_to(base):
                checks['blocked_database'] += 1
                raise ValueError('SQLITE_SOURCE_NOT_ALLOWED')

    sys.addaudithook(local)
    return checks


def migrate(target, source):
    import psycopg
    from ravora import luna_budget, scheduled_budget, ray_speech
    from ravora.postgres.archives import archives
    from ravora.postgres.migration import snapshot, import_snapshot, schema_digest
    from ravora.postgres.store import Store
    from datetime import datetime, timezone, timedelta

    started = time.perf_counter()
    now = time.time()
    month = datetime.fromtimestamp(now, timezone(timedelta(hours=9))).strftime('%Y-%m')
    with (
        snapshot(source / 'conversation.sqlite3', source / 'ja-features/speech.sqlite3') as frozen,
        archives(source) as related,
    ):
        balances = luna_budget.usage(frozen, now)
        auxiliary = scheduled_budget.auxiliary_used(frozen, month)
        states = frozen.execute(
            'SELECT state,count(*) FROM provider_calls GROUP BY state ORDER BY state'
        ).fetchall()
        with psycopg.connect(**target.params(), autocommit=True) as admin:
            admin.execute("SET statement_timeout='90s'")
            admin.execute("SET idle_in_transaction_session_timeout='90s'")
            counts = import_snapshot(frozen, admin, target.schema, related=related)
        with contextlib.closing(Store(target, target.directory.parent / 'readonly', readonly=True)) as store:
            with store.connect() as db:
                require(db.execute('SHOW transaction_read_only').fetchone() == ('on',), 'SNAPSHOT_NOT_READONLY')
                require(balances == luna_budget.usage(db, now), 'LUNA_BALANCE_MISMATCH')
                require(auxiliary == scheduled_budget.auxiliary_used(db, month), 'AUX_BALANCE_MISMATCH')
                require(
                    ray_speech.conversation_choice(db, store=store) == ray_speech.conversation_choice(frozen),
                    'SPEECH_CHOICE_MISMATCH',
                )
                require(
                    db.execute(
                        'SELECT state,count(*) FROM provider_calls GROUP BY state ORDER BY state'
                    ).fetchall()
                    == states,
                    'PROVIDER_STATES_MISMATCH',
                )
    return dict(
        source='read_only',
        tables=len(counts),
        rows=sum(counts.values()),
        verified_rows=counts,
        checked_at=now,
        schema_sha256=schema_digest(),
        ledger_matched=True,
        dispatched=dict(states).get('dispatched', 0),
        unknown=dict(states).get('outcome_unknown', 0),
        elapsed_ms=round((time.perf_counter() - started) * 1000, 1),
    )


def run_checks(target, cache):
    """実装の共通経路を架空の入力だけで確認する。実データのコピーには書き込まない。"""
    import unittest
    from test_ray_data_trial import DataTrial

    DataTrial.target, DataTrial.cache = target, cache
    cases = unittest.defaultTestLoader.loadTestsFromTestCase(DataTrial)
    result = unittest.TextTestRunner(verbosity=1).run(cases)
    require(result.testsRun and result.wasSuccessful() and not result.skipped, 'TRIAL_CHECK_FAILED')
    return result.testsRun


def compare_writes(target, base, seed):
    """空の開発台帳同士で開始・返答確定・再生記録の同時書き込みを比較する。"""
    from concurrent.futures import ThreadPoolExecutor
    from dataclasses import replace
    import threading
    import psycopg
    from ravora.luna_program import LunaOnlyStore
    from ravora.postgres.migration import snapshot, import_snapshot
    from ravora.postgres.store import Store
    from ravora.voice_evaluation import percentile

    parallel = 4
    per_writer = 8
    db = replace(target, schema='ray_concurrent')
    sqlite = LunaOnlyStore.create_trial(base / 'concurrent.sqlite3')
    with psycopg.connect(**db.params(), autocommit=True) as admin, snapshot(seed) as frozen:
        import_snapshot(frozen, admin, db.schema)

    def batch(store, run):
        start = threading.Barrier(parallel, timeout=8)

        def write(worker):
            times = []
            start.wait()
            for revision in range(per_writer):
                turn = f'turn-{run}-{worker}-{revision}'
                then = time.perf_counter()
                store.start(turn, f'offline:test-{worker}', '動作確認')
                store.finish(turn, '確認できたわ。', 'completed', {})
                require(store.played(turn, memory_enabled=False, relationship_enabled=False), 'PLAY_LOST')
                times.append((time.perf_counter() - then) * 1000)
            return times

        with ThreadPoolExecutor(max_workers=parallel) as pool:
            return [ms for durations in pool.map(write, range(parallel)) for ms in durations]

    results = {}
    with contextlib.closing(Store(db, base / 'pg-comparison')) as pg:
        stores = dict(sqlite=sqlite, postgresql=pg)
        samples = {name: [] for name in stores}
        for run, name in enumerate(('sqlite', 'postgresql', 'postgresql', 'sqlite')):
            samples[name].extend(batch(stores[name], run))
        for name, store in stores.items():
            with store.connect() as cx:
                actual = cx.execute("""SELECT count(*),count(DISTINCT turn_id),sum(played)
                    FROM conversation_turns WHERE status='completed'""").fetchone()
            count = len(samples[name])
            require(
                count == parallel * per_writer * 2 and actual == (count, count, count),
                'CONCURRENT_WRITE_MISMATCH',
            )
            results[name] = dict(
                turns=count,
                recorded=actual[2],
                p50=percentile(samples[name], 0.5),
                p95=percentile(samples[name], 0.95),
                p99=percentile(samples[name], 0.99),
            )
    return dict(workers=parallel, turn_ms=results)


def restore_example(binpath, base, target, held):
    """実データの読み取り前に架空の枠だけを退避し、別DBへの復元と再開を確認する。"""
    from dataclasses import replace
    from datetime import date

    import psycopg
    from ravora import luna_budget, ray_speech
    from ravora.comments import Comment, CommentInbox
    from ravora.postgres.store import Store
    from ravora.twitch_schedule import slots_on

    require(
        target.directory == base / 'pg' and target.database == 'ray_dev' and target.schema == 'ray_trial',
        'ONLY_SYNTHETIC_BACKUP',
    )
    slot = next(s for s in slots_on(date(2026, 12, 25)) if s.arm == 'ja-19')
    post = Comment('twitch', 'demo', 'example', 'guest', 'Guest', '陶芸の話が好きです', time.time())
    with contextlib.closing(Store(target, base / 'demo')) as store:
        with contextlib.closing(CommentInbox(store, scope='cloud')) as inbox:
            require(inbox.put(post) == 'queued', 'SAMPLE_INGEST')
        key = store.candidate_memory(post.viewer, '陶芸が好き', [post.receipt], scope='cloud', tags=['陶芸'])
        store.approve_memory(key, reviewed_non_sensitive=True)
        store.privacy_command('separate-viewer', 'demo', '!ray-delete', time.time(), time.time())
        store.news_bank(slot).record(slot.start, 'trend:sample', 31, 'held', reason='sample')
        with store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            plan = ray_speech.freeze(db, slot.start, 'draft', 'topic')

    def contents(db):
        # 架空の少量データだけ。復元先の全テーブル、全行、採番位置を照合する。
        names = db.execute("SELECT tablename FROM pg_tables WHERE schemaname=current_schema()").fetchall()
        tables = {
            name: db.execute(
                psycopg.sql.SQL('SELECT to_jsonb(t)::text FROM {} t ORDER BY 1').format(
                    psycopg.sql.Identifier(name)
                )
            ).fetchall()
            for (name,) in names
        }
        sequences = db.execute("""SELECT sequencename,last_value FROM pg_sequences
            WHERE schemaname=current_schema() ORDER BY 1""").fetchall()
        return tables, sequences

    restored = replace(target, database='ray_restored')
    with psycopg.connect(**target.params(), autocommit=True) as admin:
        require(Path(admin.execute('SHOW data_directory').fetchone()[0]) == base / 'cluster', 'WRONG_CLUSTER')
        source = contents(admin)
        admin.execute('CREATE DATABASE ray_restored')
    backup = base / 'example.dump'
    options = ['--host', str(target.directory), '--port', str(target.port), '--no-password', '--no-owner']
    for command in (
        [binpath / 'pg_dump', *options, '-Fc', '-n', target.schema, '-f', backup, target.database],
        [binpath / 'pg_restore', *options, '--single-transaction', '-d', restored.database, backup],
    ):
        subprocess.run(command, cwd=base, check=True, timeout=45, stdin=subprocess.DEVNULL)
    with psycopg.connect(**restored.params(), autocommit=True) as admin:
        require(contents(admin) == source, 'RESTORED_DATA_MISMATCH')
        admin.execute('CREATE EXTENSION vector')
    with contextlib.closing(Store(restored, base / 'restored')) as store:
        with store.connect() as db:
            require(luna_budget.usage(db, time.time())['total'] == held, 'RESTORED_BALANCE_MISMATCH')
            require(
                db.execute("SELECT count(*) FROM provider_calls WHERE state='outcome_unknown'").fetchone()
                == (1,),
                'RESTORED_UNKNOWN_MISMATCH',
            )
            require(ray_speech.freeze(db, slot.start, 'draft', 'topic') == plan, 'RESTORED_PLAN_MISMATCH')
        require(store.news_bank(slot).summary(slot.start) == {'held': 1}, 'RESTORED_NEWS_MISMATCH')
        require(store.privacy_preferences(['separate-viewer'])['separate-viewer'][0] == 1, 'RESTORED_OPT_OUT')
        require(
            [r['memory_id'] for r in store.search_memory(post.viewer, '陶芸', scope='cloud')] == [key],
            'RESTORED_MEMORY_MISMATCH',
        )
        store.start('after-restore', 'offline:demo', '復元後の確認')
    return dict(
        source='synthetic',
        tables=len(source[0]),
        sequences=len(source[1]),
        matched=True,
        new_turn=True,
        unknown_preserved=True,
    )


def rehearse(args, base):
    import psycopg
    from ravora import database, luna_budget
    from ravora.postgres.analytics import report
    from ravora.postgres.migration import snapshot, import_snapshot
    from ravora.postgres.store import Target, Store
    from ravora.postgres.transient import Runtime
    from ravora.luna_transport import PROFILE
    from ravora.providers import ProviderError

    isolation = guard(base, args.state)
    results = dict(source='read_only' if args.state else 'synthetic', isolation=isolation)
    with cluster(args.postgres_bin, base) as (directory, restart):
        target = Target(directory, 'ray_dev', 'ray_trial')
        sqlite = base / 'seed.sqlite3'
        database.Database(sqlite)
        with psycopg.connect(**target.params(), autocommit=True) as admin, snapshot(sqlite) as frozen:
            import_snapshot(frozen, admin, target.schema)
            results['postgresql'] = admin.execute('SHOW server_version').fetchone()[0].split()[0]
            results['pgvector'] = admin.execute(
                "SELECT extversion FROM pg_extension WHERE extname='vector'"
            ).fetchone()[0]
        if args.compare:
            results['writers'] = compare_writes(target, base, sqlite)
        with contextlib.ExitStack() as stack:
            with transient(args.redis_server, base) as socket:
                if args.verify:
                    results['checks'] = run_checks(target, socket)
                runtime = Runtime(socket)
                stack.callback(runtime.close)
                results['redis'] = runtime.client.info('server')['redis_version']
                q = runtime.queue('demo', lambda: True)
                stack.callback(q.close)
                q.put('配信準備の動作確認。')
                require(runtime.client.llen(q.channel) == 1, 'QUEUE_NOT_IN_REDIS')
                with contextlib.closing(Store(target, base / 'demo', transient=runtime)) as store:
                    store.start('demo', 'offline:demo', '動作確認')
                    key = store.prepare_call(
                        'demo',
                        'openai',
                        'stream_generate',
                        dict(
                            service_tier=PROFILE.tier, effort=PROFILE.effort, route='ws', purpose='viewer_reply'
                        ),
                        model=PROFILE.model,
                        mode='cloud',
                    )
                    held = PROFILE.reserve(80)
                    limits = luna_budget.Limits(held, hour=held)
                    require(
                        luna_budget.reserve(store, key, 80, PROFILE.output_limit, 1, limits) == held,
                        'HOLD_MISSING',
                    )
                    store.call_state(key, 'outcome_unknown')
            # ここで停止するのはこの試験が起動したRedisだけ。再送しないことを確かめる。
            require(q.get(timeout=1) == '配信準備の動作確認。' and q.empty() and q.detached, 'REDIS_QUEUE_LOSS')
            results['redis_stop_fallback'] = True
        restart()
        with contextlib.closing(Store(target, base / 'demo')) as store:
            with store.connect() as db:
                require(luna_budget.usage(db, time.time())['total'] == held, 'HOLD_LOST_ON_RESTART')
            blocked = store.prepare_call(
                'demo',
                'openai',
                'stream_generate',
                dict(service_tier=PROFILE.tier, effort=PROFILE.effort, route='ws', purpose='viewer_reply'),
                model=PROFILE.model,
                mode='cloud',
            )
            try:
                luna_budget.reserve(store, blocked, 80, PROFILE.output_limit, 1, limits)
            except ProviderError as exc:
                require(str(exc) == 'DUPLICATE_LUNA_DISPATCH', 'WRONG_DUPLICATE_GUARD')
            else:
                raise ValueError('DUPLICATE_HOLD_AFTER_RESTART')
        results['unknown_retained_after_restart'] = True
        if args.verify:
            results['restore'] = restore_example(args.postgres_bin, base, target, held)
        if args.state is not None:
            target = Target(directory, 'ray_dev', 'ray_snapshot')
            results['migration'] = migrate(target, args.state)
        started = time.perf_counter()
        results['analytics'] = report(target, now=results.get('migration', {}).get('checked_at'))
        import _duckdb

        results['duckdb'] = _duckdb.__version__
        results['analytics_ms'] = round((time.perf_counter() - started) * 1000, 1)
    require(not isolation['blocked_network'] and not isolation['blocked_database'], 'TRIAL_BOUNDARY')
    return results


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        '--postgres-bin', required=True, type=Path, help='pgvector導入済みのPostgreSQL binディレクトリ'
    )
    parser.add_argument('--redis-server', required=True, type=Path)
    parser.add_argument('--libraries', type=Path, help='data-trialのインストール先。仮想環境に導入済みなら省略')
    parser.add_argument('--state', type=Path, help='移行元の日本語配信state。省略すると試験データだけ')
    parser.add_argument('--verify', action='store_true', help='架空データでの統合試験と別DBへの復元を含める')
    parser.add_argument('--compare', action='store_true', help='空の開発台帳で4並列の書き込みを比較')
    args = parser.parse_args()
    require(os.geteuid() != 0, 'DO_NOT_RUN_AS_ROOT')
    os.umask(0o077)
    args.postgres_bin = args.postgres_bin.resolve(strict=True)
    # 複数のコマンドを同じ実行ファイルにリンクするパッケージはargv[0]で動作を決める。
    args.redis_server = args.redis_server.absolute()
    require(args.redis_server.is_file() and os.access(args.redis_server, os.X_OK), 'REDIS_SERVER_REQUIRED')
    if args.state is not None:
        args.state = args.state.resolve(strict=True)
    if args.libraries is not None:
        sys.path.insert(0, str(args.libraries.resolve(strict=True)))
    sys.path[:0] = [str(ROOT / 'src'), str(ROOT / 'scripts'), str(ROOT / 'tests')]
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    soft, hard = resource.getrlimit(resource.RLIMIT_AS)
    cap = min(soft if soft != resource.RLIM_INFINITY else 3 * 1024**3, 3 * 1024**3)
    resource.setrlimit(resource.RLIMIT_AS, (cap, hard))
    os.sched_setscheduler(0, os.SCHED_IDLE, os.sched_param(0))
    require(shutil.disk_usage('/dev/shm').free >= 2 * 1024**3, 'TRIAL_SPACE_REQUIRED')
    base = Path(tempfile.mkdtemp(prefix='ray-data-', dir='/dev/shm'))
    try:
        library = os.environ.get('LD_LIBRARY_PATH', '')
        os.environ.clear()
        os.environ.update(
            HOME=str(base),
            TMPDIR=str(base),
            TZ='Asia/Tokyo',
            LC_ALL='C.UTF-8',
            PATH='/usr/bin:/bin',
            LD_LIBRARY_PATH=library,
            OPENBLAS_NUM_THREADS='1',
            OMP_NUM_THREADS='1',
            MKL_NUM_THREADS='1',
            RAYON_NUM_THREADS='1',
        )
        tempfile.tempdir = str(base)
        time.tzset()
        result = rehearse(args, base)
    except Exception as exc:
        # 原本の行、本文、接続情報やSQLパラメータは出さない。
        reason = getattr(exc, 'sqlstate', None)
        if isinstance(exc, (RuntimeError, ValueError)) and re.fullmatch('[A-Z][A-Z_0-9]{2,70}', str(exc)):
            reason = str(exc)
        if isinstance(exc, ModuleNotFoundError):
            reason = exc.name
        print('TRIAL_FAILED', type(exc).__name__, reason or 'UNAVAILABLE', file=sys.stderr)
        return 1
    finally:
        if not (base / 'cluster/postmaster.pid').exists() and not (base / 'cache.sock').exists():
            shutil.rmtree(base)
        else:
            raise RuntimeError('TRIAL_SHUTDOWN_UNCONFIRMED')
    print(json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False))
    return 0


if __name__ == '__main__':
    sys.exit(main())
