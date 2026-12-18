#!/usr/bin/env python3
"""Turn the transactions in a PostgreSQL csvlog export into neki-transactions.csv.

Run it after the last neki_capture.sql run, in the directory that holds the
snapshots, on the csvlog files that cover the capture. It writes each
transaction of the captured database that ran at least partly between the first
and the last snapshot and names one of its tables or views, kept whole. neki-transactions.csv holds whatever values the log holds. It reads files only
and never connects to a database.
"""

import argparse
import csv
import json
import os
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

COLUMNS = (
    "log_time",
    "user_name",
    "database_name",
    "process_id",
    "connection_from",
    "session_id",
    "session_line_num",
    "command_tag",
    "session_start_time",
    "virtual_transaction_id",
    "transaction_id",
    "error_severity",
    "sql_state_code",
    "message",
    "detail",
    "hint",
    "internal_query",
    "internal_query_pos",
    "context",
    "query",
    "query_pos",
    "location",
    "application_name",
    "backend_type",
    "leader_pid",
    "query_id",
)
WIDTHS = (23, 24, 26)

STATEMENT_RE = re.compile(
    r"^(?:duration: ([\d.]+) ms\s+)?(?:statement|execute [^:]+): (.*)$", re.S
)
PARAMETERS_RE = re.compile(r"^parameters: (.*)$", re.S | re.I)
OFFSET_RE = re.compile(r"^([+-])(\d{2}):?(\d{2})?$")
SAVEPOINT_RE = re.compile(r"\bTO\s+(?:SAVEPOINT\s+)?\S+", re.I)
WORD_RE = re.compile(r'"((?:[^"]|"")+)"|([A-Za-z_][A-Za-z0-9_$]*)')

HEADER = (
    "timestamp",
    "session_id",
    "user",
    "schema",
    "query",
    "query_time",
    "query_id",
    "parameters",
    "command_tag",
)
# Spreadsheet formula guard. query and query_id must stay exact, because
# query is parsed as SQL and query_id joins to pg_stat_statements.
GUARDED = ("user", "schema", "parameters")
DROPPED = {
    "database": "belong to another database",
    "window": "are in transactions that ran outside the capture window",
    "duplicate": "repeat a log row already read",
    "relation": "are in transactions that name none of your tables or views",
}


def log_time(text, zone):
    stamp, _, name = text.rpartition(" ")
    when = datetime.fromisoformat(stamp)
    if zone is not None:
        return when.replace(tzinfo=zone)
    if name in ("UTC", "GMT"):
        return when.replace(tzinfo=timezone.utc)
    offset = OFFSET_RE.match(name)
    if offset is None:
        sys.exit(
            f"error: the log names its time zone as {name!r}; pass --log-timezone "
            "with the server's log_timezone setting, such as Europe/Amsterdam"
        )
    sign = -1 if offset.group(1) == "-" else 1
    minutes = int(offset.group(2)) * 60 + int(offset.group(3) or 0)
    return when.replace(tzinfo=timezone(sign * timedelta(minutes=minutes)))


def words(sql):
    found = set()
    for quoted, bare in WORD_RE.findall(sql):
        found.add(quoted.replace('""', '"') if quoted else bare.lower())
    return found


def transactions(rows):
    """Split one session's rows into transactions, a lone statement being one."""
    unit, inside = [], False
    for row in rows:
        tag = row["command_tag"].upper()
        if tag in ("BEGIN", "START TRANSACTION"):
            if unit:
                yield unit
            unit, inside = [row], True
            continue
        unit.append(row)
        closes = tag == "PREPARE TRANSACTION" or (
            tag in ("COMMIT", "ROLLBACK") and not SAVEPOINT_RE.search(row["sql"])
        )
        if not inside or closes:
            yield unit
            unit, inside = [], False
    if unit:
        yield unit


def _safe_cell(value):
    return "'" + value if value[:1] in ("=", "+", "-", "@", "\t", "\r") else value


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("logs", nargs="+", type=Path, help="csvlog files (*.csv)")
    parser.add_argument(
        "--snapshots", default=".", type=Path, help="the neki_capture.sql directory"
    )
    parser.add_argument(
        "--log-timezone",
        help="the server's log_timezone, needed when the log names its zone "
        "by an abbreviation such as CET",
    )
    args = parser.parse_args()
    os.umask(0o077)
    zone = ZoneInfo(args.log_timezone) if args.log_timezone else None

    snaps = []
    for path in sorted(args.snapshots.glob("neki-snapshot-*.jsonl")):
        with path.open() as handle:
            snaps.append({s["section"]: s["rows"] for s in map(json.loads, handle)})
    if len(snaps) < 2:
        sys.exit(f"error: {args.snapshots} holds fewer than two snapshots")
    database = snaps[-1]["server"][0]["database"]
    start = datetime.fromisoformat(snaps[0]["server"][0]["captured_at"])
    end = datetime.fromisoformat(snaps[-1]["server"][0]["captured_at"])
    relations = {t["table_name"] for t in snaps[-1].get("tables", [])}
    relations |= {
        v["view_name"] for v in snaps[-1].get("views", []) if not v["from_extension"]
    }

    sessions, csv_rows, other = {}, 0, 0
    dropped = dict.fromkeys(DROPPED, 0)
    for path in args.logs:
        with path.open(newline="", encoding="utf-8", errors="replace") as handle:
            for raw in csv.reader(handle):
                if len(raw) not in WIDTHS:
                    other += 1
                    continue
                csv_rows += 1
                r = dict(zip(COLUMNS, raw))
                statement = STATEMENT_RE.match(r["message"])
                if statement is None or r["error_severity"] != "LOG":
                    continue
                if r["database_name"] != database:
                    dropped["database"] += 1
                    continue
                when = log_time(r["log_time"], zone)
                session = sessions.setdefault(r["session_id"], {})
                line = int(r["session_line_num"])
                if line in session:
                    dropped["duplicate"] += 1
                    continue
                duration, sql = statement.groups()
                params = PARAMETERS_RE.match(r["detail"])
                session[line] = {
                    "when": when,
                    "timestamp": when.astimezone(timezone.utc).isoformat(
                        timespec="milliseconds"
                    ),
                    "session_id": r["session_id"],
                    "user": r["user_name"],
                    "schema": r["database_name"],
                    "sql": sql.strip(),
                    "query_time": f"{float(duration) / 1000:.6f}" if duration else "",
                    "query_id": r.get("query_id", ""),
                    "parameters": params.group(1).strip() if params else "",
                    "command_tag": r["command_tag"],
                }
    if not csv_rows:
        sys.exit("error: no csvlog rows found; pass the .csv files csvlog writes")

    kept, units = [], 0
    for session in sorted(sessions):
        rows = [sessions[session][n] for n in sorted(sessions[session])]
        for unit in transactions(rows):
            if not any(start <= r["when"] <= end for r in unit):
                dropped["window"] += len(unit)
            elif set().union(*(words(r["sql"]) for r in unit)) & relations:
                kept += unit
                units += 1
            else:
                dropped["relation"] += len(unit)
    if other:
        print(
            f"warning: skipped {other} lines that are not csvlog rows", file=sys.stderr
        )
    if any(dropped.values()):
        parts = [f"{n} {DROPPED[reason]}" for reason, n in dropped.items() if n]
        print(f"left out {sum(dropped.values())} statements: {'; '.join(parts)}")
    if not kept:
        sys.exit(
            f"error: no logged statement of {database} inside the capture "
            "window names one of its tables or views"
        )

    out = args.snapshots / "neki-transactions.csv"
    with out.open("w", newline="") as handle:
        writer = csv.writer(handle, lineterminator="\n")
        writer.writerow(HEADER)
        for r in kept:
            r["query"] = r.pop("sql")
            writer.writerow(_safe_cell(r[c]) if c in GUARDED else r[c] for c in HEADER)
    os.chmod(out, 0o600)

    with_values = sum(1 for r in kept if r["parameters"])
    print(
        f"wrote {out}: {len(kept)} statements in {units} transactions, "
        f"{with_values} with bind values. It holds values from your queries: "
        "review it before you send it, and delete the log files after the upload"
    )


if __name__ == "__main__":
    main()
