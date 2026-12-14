"""Resolve a medicine name using local AMMPS/RMMG and CNOPS data only."""

import argparse
from dataclasses import asdict
import json
from pathlib import Path
import sqlite3

from active_substance_resolution import ActiveSubstanceResolver


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('name')
    parser.add_argument('--ammps-db',type=Path)
    parser.add_argument('--cnops-db',type=Path)
    parser.add_argument('--snapshot',help='AMMPS snapshot ID (default: latest available by creation time)')
    args = parser.parse_args()
    if args.ammps_db is None and args.cnops_db is None:
        parser.error('Supply --ammps-db and/or --cnops-db')
    try:
        resolver = ActiveSubstanceResolver(args.ammps_db,args.cnops_db,snapshot_id=args.snapshot)
        result = resolver.resolve(args.name)
    except (OSError,ValueError,sqlite3.Error) as error:
        parser.exit(1,f'Local resolution failed: {error}\n')
    print(json.dumps(asdict(result),ensure_ascii=False,indent=2))
    return 0


if __name__=='__main__':
    raise SystemExit(main())
