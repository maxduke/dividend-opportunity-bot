#!/usr/bin/env python3
"""Import historical benchmark valuation CSV rows into local SQLite storage."""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src import database
from src.valuation_fetcher import import_valuation_csv


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Import historical benchmark valuation CSV into benchmark_valuation_snapshots"
    )
    parser.add_argument("--csv", required=True, help="Path to CSV file")
    parser.add_argument("--benchmark", required=True, help="Benchmark code, e.g. SPCLLHCP or 000922")
    parser.add_argument("--name", help="Optional benchmark display name")
    parser.add_argument("--db", default=os.getenv("DB_FILE", "rules.db"), help="SQLite DB path")
    parser.add_argument(
        "--decimal-yield",
        action="store_true",
        help="Convert decimal dividend yields (e.g. 0.045) to percentages (4.5)",
    )
    parser.add_argument(
        "--overwrite",
        action="store_true",
        help="Allow overwriting existing csindex/etf_holdings records",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    database.db_close()
    database.DB_FILE = args.db
    database.db_init()
    try:
        count = import_valuation_csv(
            args.csv,
            args.benchmark,
            benchmark_name=args.name,
            decimal_yield=args.decimal_yield,
            overwrite=args.overwrite,
        )
        print(f"Imported {count} valuation rows for {args.benchmark.upper()} into {args.db}")
        return 0
    finally:
        database.db_close()


if __name__ == "__main__":
    raise SystemExit(main())
