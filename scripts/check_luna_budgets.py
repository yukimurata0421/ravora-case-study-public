"""過去の開発予約と配信で共用した明細を照合し、分離後の残額を試算する。読取専用。"""
import argparse
from contextlib import nullcontext
from dataclasses import dataclass
import json
from pathlib import Path
import time

from contextlib import closing, contextmanager
import sqlite3
from ravora import luna_budget


@contextmanager
def read_only(path):
    with closing(sqlite3.connect(path.resolve(strict=True).as_uri()+'?mode=ro',
                                 uri=True, timeout=2)) as db:
        db.execute('PRAGMA query_only=ON')
        db.execute('BEGIN')
        yield db


def ledger_id(db):
    filename = next(row[2] for row in db.execute('PRAGMA database_list') if row[1] == 'main')
    if not filename:
        raise ValueError('PERSISTENT_LUNA_LEDGER_REQUIRED')
    info = Path(filename).stat()
    return info.st_dev, info.st_ino


@dataclass(frozen=True)
class Allocation:
    """比較で使う配分。時間枠は配信だけ。開発の残額は一つの開発用台帳に限る。"""
    broadcast: luna_budget.Limits
    development_headroom: int
    carried: int
    study: int
    development_file: tuple[int, int] | None

    @classmethod
    def from_ledger(cls, db, now, *, previous, dev_cap, live_cap, development_db=None):
        if (not all(type(v) is int and 0 <= v <= luna_budget.TOTAL for v in (previous,dev_cap,live_cap))
                or dev_cap + live_cap > luna_budget.TOTAL):
            raise ValueError('INVALID_LUNA_ALLOCATION')
        fingerprint, study = luna_budget.comparison_balance(db,now)
        live = luna_budget.Limits(live_cap,development_sha256=fingerprint)
        spent = luna_budget.usage(db,now,live)
        headroom = dev_cap-previous-study['total']
        if headroom < 0 or live_cap < spent['total']:
            raise ValueError('LUNA_ALLOCATION_EXHAUSTED')
        destination = None
        if development_db is not None:
            destination = ledger_id(development_db)
            if destination == ledger_id(db):
                raise ValueError('SHARED_LUNA_LEDGER')
            if luna_budget.usage(development_db,now)['total'] > headroom:
                raise ValueError('LUNA_ALLOCATION_EXHAUSTED')
        return cls(live,headroom,previous,study['total'],destination)

    def _check_destination(self, db):
        if self.development_file is None or db is None or ledger_id(db) != self.development_file:
            raise ValueError('WRONG_LUNA_DEVELOPMENT_LEDGER')

    def reserve_development(self, store, key, size, output, attempts):
        """登録した開発用DBの同じ予約トランザクション内で接続先を再確認する。"""
        if store.scheduled_budget or self.development_file is None:
            raise ValueError('WRONG_LUNA_DEVELOPMENT_LEDGER')
        caps = luna_budget.Limits(self.development_headroom,luna_budget.TOTAL,luna_budget.TOTAL)
        return luna_budget.reserve(store,key,size,output,attempts,caps,
                                   check=lambda db,*_: self._check_destination(db))

    def report(self, db, now, development_db=None):
        spent = luna_budget.usage(db,now,self.broadcast)
        local = 0
        if self.development_file is not None or development_db is not None:
            if development_db is not None and ledger_id(db) == ledger_id(development_db):
                raise ValueError('SHARED_LUNA_LEDGER')
            self._check_destination(development_db)
            local = luna_budget.usage(development_db,now)['total']
        cost = self.carried+self.study
        return dict(development_sha256=self.broadcast.development_sha256,
                    prior_development_microusd=self.carried,shared_study_microusd=self.study,
                    development=dict(limit=cost+self.development_headroom, used=cost+local,
                                     remaining=max(0,self.development_headroom-local)),
                    broadcast=dict(limit=self.broadcast.total,used=spent['total'],
                                   remaining=max(0,self.broadcast.total-spent['total']),
                                   hour_left=max(0,self.broadcast.hour-spent['hour']),
                                   day_left=max(0,self.broadcast.day-spent['day'])))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--db',type=Path,required=True)
    parser.add_argument('--development-db',type=Path,help='分離後の開発用台帳がある場合に指定')
    parser.add_argument('--dev-cap-microusd',type=int,required=True)
    parser.add_argument('--live-cap-microusd',type=int,required=True)
    parser.add_argument('--prior-dev-microusd', type=int, required=True,
                        help='Verified prior usage not covered by the two input ledgers')
    args = parser.parse_args()
    inherited = args.prior_dev_microusd
    local = read_only(args.development_db) if args.development_db else nullcontext()
    with read_only(args.db) as db, local as development_db:
        now = time.time()
        split = Allocation.from_ledger(db,now,previous=inherited,dev_cap=args.dev_cap_microusd,
                                      live_cap=args.live_cap_microusd,development_db=development_db)
        print(json.dumps(dict(simulation=True,unit='microusd',**split.report(db,now,development_db)),indent=2))


if __name__ == '__main__':
    main()
