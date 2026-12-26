# SPDX-License-Identifier: MIT
"""Manually run one bounded Bandori import, using the same worker as Schedule."""
from __future__ import annotations

import argparse
import json
from pathlib import Path

from soyo.qq.automation_worker import bandori_sync


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', type=Path, required=True, help='Private knowledge output directory')
    parser.add_argument('--source', required=True, help='Authorized HTTPS site origin')
    parser.add_argument('--limit', type=int, choices=range(1, 11), default=10)
    args = parser.parse_args()
    result = bandori_sync({'bandori_knowledge_root': str(args.root.expanduser().absolute()),
                           'bandori_source_url': args.source}, {'limit': args.limit})
    print(json.dumps(result, ensure_ascii=True))
    return 0 if result['state'] == 'completed' else 1


if __name__ == '__main__':
    raise SystemExit(main())
