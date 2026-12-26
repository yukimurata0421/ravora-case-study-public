#!/usr/bin/env python3
"""Sample production ledgers and emit state changes to the operator journal."""
import argparse
import json
import os
from pathlib import Path
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))

from ravora.program_health import collect


def changes(previous, current):
    for name in ('budget','x','reading'):
        old, new = previous.get(name), current[name]
        if new is None:
            if old is not None or not previous:
                yield 4, name + '_unobserved', None
            continue
        if old is None and previous:
            yield 6, name + '_observed', None
        old = old or {}
        if name == 'budget':
            if old.get('can_fetch') != new['can_fetch']:
                yield (6 if new['can_fetch'] else 4), ('x_budget_available' if new['can_fetch'] else 'x_budget_insufficient'), new['remaining_usd']
            continue
        if current['slot'] != previous.get('slot'):
            old = {}
        if name == 'x':
            if new['last_denied_at'] is not None and new['last_denied_at'] != old.get('last_denied_at'):
                yield (6 if new['restored_at'] else 4), 'x_fetch_budget_denied', new['last_denied_at']
            if new['restored_at'] is not None and new['restored_at'] != old.get('restored_at'):
                yield 6, 'x_fetch_restored', new['restored_at']
            if new['last_outcome'] in ('rate_limit','error','no_credentials') and new['last_outcome'] != old.get('last_outcome'):
                yield 4, 'x_fetch_' + new['last_outcome'], None
        else:
            if new['state'] != old.get('state') and new['state'] in ('failed','overdue','interrupted'):
                yield (6 if new['state']=='interrupted' else 4), 'reading_' + new['state'], new.get('last_played_at')
            if new['state'] in ('clear','recovered') and old.get('state') in ('failed','overdue','interrupted') and new.get('last_played_at') != old.get('last_played_at'):
                yield 6, 'reading_playback_resumed', new['last_played_at']
            if new['detected_at'] is not None and new['detected_at'] != old.get('detected_at'):
                yield (4 if new['state']=='stalled' else 6), 'reading_repeated_timeout', new['detected_at']
            if new['recovered_at'] is not None and new['recovered_at'] != old.get('recovered_at'):
                yield 6, 'reading_sentence_completed', new['recovered_at']
            if new['state'] == 'moved_on' and new['state'] != old.get('state'):
                yield 5, 'reading_moved_on', None

    current_slot = next((row for row in current.get('slots',()) if row['slot']==current['slot']), None)
    prior_slot = next((row for row in previous.get('slots',()) if row['slot']==current['slot']), None)
    def goal_unmet(slot):
        return (slot and slot['end_reason'] == 'scheduled_end' and slot['goal'] is not None
                and slot['completed_topics'] is not None and slot['completed_topics'] < slot['goal'])

    if current_slot:
        if goal_unmet(current_slot) and not goal_unmet(prior_slot):
            yield 4, 'topic_goal_unmet', current_slot['slot']
        if current_slot['end_reason']=='failed' and (prior_slot or {}).get('end_reason')!='failed':
            yield 4, 'scheduled_broadcast_failed', current_slot['slot']
        for provider in ('google_trends','google_news'):
            outcome = current_slot['sources'][provider]['last_outcome']
            prior = prior_slot['sources'][provider]['last_outcome'] if prior_slot else None
            if outcome != prior and outcome in ('error','rate_limit'):
                yield 4, provider + '_failed', None
            if outcome=='ok' and prior in ('error','rate_limit'):
                yield 6, provider + '_restored', current_slot['sources'][provider]['last_success_at']


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--state', type=Path, default=ROOT/'state')
    parser.add_argument('--config', type=Path, required=True)
    args = parser.parse_args()
    out = args.state/'program_health.json'
    try:
        previous = json.loads(out.read_text())
    except (FileNotFoundError, ValueError):
        previous = {}
    health = collect(args.state/'conversation.sqlite3',args.state/'world_topics.sqlite3',args.config,time.time())
    with tempfile.NamedTemporaryFile(mode='w', dir=out.parent, prefix='.program_health-', delete=False) as tmp:
        try:
            json.dump(health, tmp, allow_nan=False)
            tmp.flush()
            os.fsync(tmp.fileno())
            os.replace(tmp.name, out)
        finally:
            Path(tmp.name).unlink(missing_ok=True)
    for priority, event, detail in changes(previous, health):
        print(f'<{priority}>RAY_PROGRAM_HEALTH ' + json.dumps(dict(event=event, slot=health['slot'], detail=detail)))


if __name__ == '__main__':
    main()
