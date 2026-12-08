#!/usr/bin/env python3
"""Re-seed the demo database from the workbook: clears orders, holds, callbacks, DNC updates and call logs.

Run before each rehearsal and before the live demo (confirmed orders reduce available stock, and several
retailers share scarce stock at D006 and D007, so state must start clean). REQ: E03, DL-A.
"""

from __future__ import annotations

from telecaller.config import load_settings
from telecaller.data.repository import SQLiteRepository


def main() -> None:
    """Re-seed and report the record counts."""
    s = load_settings()
    repo = SQLiteRepository(s.paths.resolve(s.paths.database), s.paths.resolve(s.paths.workbook), reseed=True)
    print(f"re-seeded {s.paths.database}: {len(repo.retailers())} retailers, {len(repo.orders())} orders, "
          f"{len(repo.records())} records")


if __name__ == "__main__":
    main()
