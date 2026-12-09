#!/usr/bin/env python3
"""Create a timestamped SQLite backup of DormFinder under database/backups/."""
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import apy  # noqa: E402


def main():
    label = sys.argv[1] if len(sys.argv) > 1 else 'manual'
    path = apy.backup_database(label)
    print(f'Backup created: {path}')


if __name__ == '__main__':
    main()
