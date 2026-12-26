#!/usr/bin/env python3
"""Grant one exhausted batch one more dispatch after an operator verifies recovery.

Run locally with the Host stopped. This command never starts a model, changes
the watermark or clears evidence. It is intentionally not a model tool.
"""
from __future__ import annotations

import argparse
import re
import sqlite3
from contextlib import closing
from pathlib import Path

from soyo.qq.native_cognition import MAX_ROLL_ATTEMPTS


def grant_once(path: Path, batch_id: str, attempts: int) -> bool:
    if not re.fullmatch('[a-f0-9]{64}', batch_id) or attempts < MAX_ROLL_ATTEMPTS:
        raise ValueError('An exhausted batch ID and its current attempt count are required')
    with closing(sqlite3.connect(path.resolve(strict=True).as_uri() + '?mode=rw', uri=True)) as db, db:
        # Matching the observed counter makes even a delayed, repeated command
        # harmless after the operator-approved attempt has run.
        result = db.execute("""
            UPDATE cognition_batches SET retry_once=1
            WHERE id=? AND attempts=? AND state='failed' AND retry_once=0
            AND NOT EXISTS (SELECT 1 FROM cognition_batches AS settled
                            WHERE settled.route=cognition_batches.route
                            AND settled.state IN ('applied','discarded')
                            AND settled.through_seq >= cognition_batches.through_seq)
        """, (batch_id, attempts))
        return result.rowcount == 1


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--db', type=Path, required=True)
    parser.add_argument('--batch-id', required=True)
    parser.add_argument('--expect-attempts', type=int, required=True)
    args = parser.parse_args()
    if not grant_once(args.db, args.batch_id, args.expect_attempts):
        parser.error('Batch changed, already authorized, or ineligible; no change made')
    print('Granted one dispatch for the next connected Host. No model was called.')
