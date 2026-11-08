"""
fix_daily_report_csv.py -- one-time repair for daily_report.csv

Run this from the project folder:
    cd C:\\Users\\krish\\OneDrive\\Desktop\\TTTTT
    python fix_daily_report_csv.py

What it does:
  1. Backs up daily_report.csv to daily_report.csv.bak (never touched again).
  2. Prints every line's field count, so you can see exactly which rows
     are from the old schema.
  3. Rewrites daily_report.csv keeping only the current header plus rows
     that already match today's 26-column schema. Rows from the old
     schema are dropped from the live file (they still exist in the
     .bak file if you want to recover them by hand later).
"""

import csv
import os
import shutil
import sys

from config import DAILY_REPORT_CSV
from daily_report import DAILY_REPORT_HEADERS


def main():
    if not os.path.exists(DAILY_REPORT_CSV):
        print(f"{DAILY_REPORT_CSV} does not exist yet -- nothing to fix.")
        sys.exit(0)

    backup_path = DAILY_REPORT_CSV + ".bak"
    shutil.copy(DAILY_REPORT_CSV, backup_path)
    print(f"Backed up {DAILY_REPORT_CSV} -> {backup_path}\n")

    with open(DAILY_REPORT_CSV, newline="") as f:
        rows = list(csv.reader(f))

    target_len = len(DAILY_REPORT_HEADERS)
    print(f"Current schema expects {target_len} columns.\n")

    good_rows = []
    dropped = 0
    for i, row in enumerate(rows, start=1):
        print(f"line {i}: {len(row)} fields")
        if row == DAILY_REPORT_HEADERS:
            continue  # skip stray/duplicate header rows
        if len(row) == target_len:
            good_rows.append(row)
        else:
            dropped += 1
            preview = ", ".join(row[:3])
            print(f"  -> dropping (expected {target_len}, got {len(row)}): {preview}...")

    with open(DAILY_REPORT_CSV, "w", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(DAILY_REPORT_HEADERS)
        writer.writerows(good_rows)

    print(f"\nDone. Kept {len(good_rows)} rows, dropped {dropped} old-schema rows.")
    print(f"Original file preserved at {backup_path} in case you want to recover any of the dropped rows.")


if __name__ == "__main__":
    main()