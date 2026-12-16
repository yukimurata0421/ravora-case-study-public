#!/usr/bin/env python3
"""Review local profile items without contacting a model or the studio."""
import argparse
from dataclasses import asdict
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))

from ravora.profile_review import Item, ProfileReview, SCOPES


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--state', type=Path, required=True, help='Local state directory outside the checkout')
    parser.add_argument('--owner', required=True, help='Local developer ID, never a credential')
    actions = parser.add_subparsers(dest='action', required=True)
    actions.add_parser('status', help='Show counts without item text')
    actions.add_parser('add', help='Import a JSON array from stdin with all items pending')
    actions.add_parser('section', help='Print a section including private text').add_argument('number', type=int)
    decide = actions.add_parser('scope', help='Set the scope for one item')
    decide.add_argument('key')
    decide.add_argument('scope', choices=SCOPES)
    actions.add_parser('candidates', help='List candidate IDs and labels only').add_argument(
        'audience', choices=('PUBLIC', 'COHOST'))
    args = parser.parse_args()
    if args.state.resolve().is_relative_to(ROOT):
        parser.error('Choose a private state directory outside the repository.')
    if not args.owner.strip():
        parser.error('A non-empty owner is required.')
    review = ProfileReview(args.state, args.owner)
    if args.action == 'add':
        try:
            items = [Item(**entry) for entry in json.load(sys.stdin)]
        except (TypeError, ValueError):
            parser.error('INVALID_REVIEW_INPUT')
        if not review.path.exists():
            review.initialize()
        review.add(items)
    elif args.action == 'scope':
        review.decide(args.key, args.scope)

    if args.action == 'section':
        result = [dict(asdict(item), scope=scope) for item, scope in review.section(args.number)]
    elif args.action == 'candidates':
        result = review.candidates(args.audience)
    else:
        result = review.status()
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
