"""Monthly cost and income of each service, from a CSV kept by hand.

    date,service,kind,usd,note
    2027-01-03,guardian-bot,hosting,-4.50,server
    2027-01-09,guardian-bot,income,10.00,first subscriber
    2027-01-31,guardian-bot,time,?,not counted yet

Costs are negative and income is positive. "?" means the amount is not known:
the month's net is then unknown too, never a smaller cost. The file lives in
data/ (outside Git); notes are never copied into the report.

    python -m services.ledger
"""

from __future__ import annotations

import argparse
import csv
import os
import re
import sys
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Any, Dict, Iterable, List, Optional

from services.common.report import Provenance, build_report, write_report

SERVICE = "ledger"
COLUMNS = ["date", "service", "kind", "usd", "note"]
KINDS = ("rpc", "hosting", "gas", "time", "other", "income")
NAME = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*$")


def parse(lines: Iterable[str]) -> List[Dict[str, Any]]:
    reader = csv.DictReader(lines)
    if reader.fieldnames != COLUMNS:
        raise ValueError(f"the first line must be: {','.join(COLUMNS)}")
    rows = []
    for row in reader:
        where = f"line {reader.line_num}"
        if None in row or None in row.values():
            raise ValueError(f"{where}: expected {len(COLUMNS)} columns")
        try:
            day = date.fromisoformat(row["date"])
            amount = None if row["usd"] == "?" else Decimal(row["usd"])
        except (ValueError, InvalidOperation):
            raise ValueError(f"{where}: bad date or amount") from None
        if amount is not None and not amount.is_finite():
            raise ValueError(f"{where}: bad date or amount")
        if not NAME.match(row["service"]) or row["kind"] not in KINDS:
            raise ValueError(f"{where}: bad service or kind")
        if amount is not None and (amount < 0 if row["kind"] == "income" else amount > 0):
            raise ValueError(f"{where}: income must be positive and costs negative")
        rows.append({"month": day.strftime("%Y-%m"), "service": row["service"], "income": row["kind"] == "income", "usd": amount})
    return rows


def monthly(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    def total(group: List[Dict[str, Any]]) -> Optional[str]:
        return None if any(r["usd"] is None for r in group) else str(sum((r["usd"] for r in group), Decimal(0)))
    out = []
    for month, service in sorted({(r["month"], r["service"]) for r in rows}):
        group = [r for r in rows if (r["month"], r["service"]) == (month, service)]
        out.append({"month": month, "service": service, "incomeUsd": total([r for r in group if r["income"]]),
                    "costUsd": total([r for r in group if not r["income"]]), "netUsd": total(group),
                    "unknownEntries": sum(r["usd"] is None for r in group)})
    return out


def main(argv: Optional[List[str]] = None) -> int:
    p = argparse.ArgumentParser(description="Monthly cost and income of each service")
    p.add_argument("--file", default=os.path.join("data", "ledger.csv"))
    p.add_argument("--out-dir", default=os.path.join("data", "services"))
    a = p.parse_args(argv)
    try:
        with open(a.file, encoding="utf-8-sig", newline="") as f:
            rows = parse(f)
    except (OSError, ValueError) as e:
        print(f"{a.file}: {e.strerror if isinstance(e, OSError) else e}", file=sys.stderr)
        return 2
    months = monthly(rows)
    unknown = sum(m["unknownEntries"] for m in months)
    net = None if unknown else str(sum((r["usd"] for r in rows), Decimal(0)))
    write_report(build_report(SERVICE, "Cost and income by service", Provenance.ASSUMED_INPUT, 30 * 86_400,
                              {"months": months}, summary={"entries": len(rows), "unknownEntries": unknown, "netUsd": net},
                              caveats=["Entered by hand; only what was written down is counted."]), a.out_dir)
    for m in months:
        show = lambda v: "unknown" if v is None else v
        print(f"{m['month']} {m['service']}: income {show(m['incomeUsd'])}, cost {show(m['costUsd'])}, net {show(m['netUsd'])}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
