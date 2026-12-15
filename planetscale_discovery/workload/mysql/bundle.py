"""Write the MySQL workload bundle.

The bundle is a directory:

- ``workload.csv``: one row for each statement and interval, in the columns
  of a CSV query log: ``timestamp``, ``schema``, ``query``,
  ``times_called``, ``total_query_time_us``, ``rows_sent``, ``rows_examined``.
  ``query`` is the digest text as MySQL gives it, after redact_sql(). It is not
  always SQL that parses, because MySQL rewrites some keywords in a digest.
- ``schema.sql``: SHOW CREATE TABLE for each base table in scope.
- ``manifest.json``: when the capture ran, its intervals and the
  performance_schema settings.
- ``coverage.json``: the statements the digest table could not describe.
- ``README.md``: the same, for a person.
- ``burst.csv``, only when capture_log is on and a query log window falls
  inside the capture: each statement of the slow log with its literal values.
  See burst.py.
- ``histograms.tsv``, only when distributions are declared and a declared
  column has a histogram: each histogram with its values. See histograms.py.

The two filters of the PostgreSQL ``workload.sql`` apply to ``workload.csv``:
an allowlist of statement kinds, and statements that name a captured table.
A digest text that may be cut is left out too. Each exclusion is counted in
``coverage.json`` and the README.
"""

import csv
import hashlib
import io
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from planetscale_discovery.common.sanitize import statement_kind
from planetscale_discovery.workload.bundle import _write_json, _write_text
from planetscale_discovery.workload.codes import label
from planetscale_discovery.workload.mysql.capture import EVENT_COUNTS

SCHEMA_VERSION = 1

# REPLACE is MySQL's delete-then-insert. MERGE does not exist on MySQL.
PLANNABLE_KINDS = frozenset({"SELECT", "INSERT", "UPDATE", "DELETE", "REPLACE"})

CSV_COLUMNS = (
    "timestamp",
    "schema",
    "query",
    "times_called",
    "total_query_time_us",
    "rows_sent",
    "rows_examined",
)

EXCLUDED_KIND = "not a SELECT, INSERT, UPDATE, DELETE or REPLACE"
EXCLUDED_NO_TABLE = "names no captured table"
EXCLUDED_CUT = "digest text may be cut"

FILES = ("workload.csv", "schema.sql", "manifest.json", "coverage.json", "README.md")

# A digest quotes each name, and writes a qualified one as `crm` . `leads`.
QUALIFIED_NAME = re.compile(r"(`(?:[^`]|``)+`)\s*\.\s*(`(?:[^`]|``)+`)")
QUOTED_NAME = re.compile(r"`((?:[^`]|``)+)`")
# An unquoted MySQL name: letters, digits, $, _ and the characters from U+0080.
# It can start with a digit.
UNQUOTED_NAME = re.compile("[0-9a-z_$\u0080-\uffff]+")

# SHOW CREATE TABLE gives the table's next AUTO_INCREMENT value, a number that
# comes from the rows. A column's AUTO_INCREMENT attribute has no "=" and stays.
NEXT_ID_OPTION = re.compile(r" AUTO_INCREMENT=\d+")


def bundle_dir_name(merged: Dict[str, Any]) -> str:
    """workload-<id>, where the id comes from the server and the window."""
    material = "|".join(
        str(part)
        for part in (
            merged.get("server_uuid"),
            merged.get("start"),
            merged.get("end"),
        )
    )
    return f"workload-{hashlib.sha256(material.encode()).hexdigest()[:8]}"


def write_bundle(
    out_dir: Path,
    merged: Dict[str, Any],
    schema: Dict[str, Any],
    collector_version: str,
    schema_source: str,
    log: Optional[Dict[str, Any]] = None,
    *,
    histograms: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Write every file, and return the coverage for the finalize summary.

    log is burst.build()'s result, when capture_log is on. histograms is the
    distribution tier's latest reading, when distributions are declared.
    """
    out_dir.mkdir(parents=True, exist_ok=True)
    captured = captured_tables(schema)
    included, excluded = split_statements(merged["statements"], captured)
    coverage = render_coverage(merged, excluded)
    if log is not None:
        coverage["log"] = log["coverage"]
    if histograms is not None:
        coverage["histograms"] = histogram_coverage(histograms)
    manifest = render_manifest(merged, schema, collector_version, schema_source)

    _write_text(out_dir / "workload.csv", render_workload_csv(included))
    _write_text(out_dir / "schema.sql", render_schema_sql(schema))
    _write_json(out_dir / "manifest.json", manifest)
    _write_json(out_dir / "coverage.json", coverage)
    if histograms is not None and histograms.get("columns"):
        from planetscale_discovery.workload.mysql.histograms import FILE, render_tsv

        _write_text(out_dir / FILE, render_tsv(histograms))
    _write_text(
        out_dir / "README.md",
        render_readme(merged, schema, coverage, len(included), log),
    )
    return {
        "included_statements": len(included),
        "coverage": coverage,
        "caveats": caveats(merged, schema, coverage, log),
    }


def histogram_coverage(reading: Dict[str, Any]) -> Dict[str, Any]:
    """What the histogram reading holds, with no value."""
    return {
        "read_at": reading.get("read_at"),
        "columns": [
            {
                "column": f"{c['schema']}.{c['table']}.{c['column']}",
                "histogram_type": c.get("histogram_type"),
                "buckets": c.get("buckets"),
                "sampling_rate": c.get("sampling_rate"),
                "last_updated": c.get("last_updated"),
            }
            for c in reading.get("columns") or []
        ],
        "missing": [
            f"{m['schema']}.{m['table']}.{m['column']}"
            for m in reading.get("missing") or []
        ],
        "notes": list(reading.get("notes") or []),
    }


def captured_tables(schema: Dict[str, Any]) -> Set[Tuple[str, str]]:
    """Each captured table as (database, name), in lower case."""
    return {
        (str(table["schema"]).lower(), str(table["name"]).lower())
        for table in schema.get("tables") or []
    }


def names_a_captured_table(
    text: str,
    default_schema: Optional[str],
    captured: Set[Tuple[str, str]],
    qualified_name: "re.Pattern[str]" = QUALIFIED_NAME,
) -> bool:
    """Whether a digest text names a captured table.

    A qualified name counts when its database and its table were both
    captured, so `other` . `leads` does not count when only crm.leads was. An
    unqualified name counts when its table was captured in the statement's
    default database, which the digest row records. A digest quotes every
    name. Statement text from a log need not, so its caller passes a pattern
    that also matches shop.orders.
    """
    qualified = set()

    def take(match: "re.Match[str]") -> str:
        database, table = (_unquote(part) for part in match.groups())
        qualified.add((database.lower(), table.lower()))
        return " "

    rest = qualified_name.sub(take, text)
    if qualified & captured:
        return True
    names = set()

    def take_bare(match: "re.Match[str]") -> str:
        names.add(match.group(1).replace("``", "`").lower())
        return " "

    # A quoted name is whole: `order-items` is one name, not two words.
    rest = QUOTED_NAME.sub(take_bare, rest)
    names.update(UNQUOTED_NAME.findall(rest.lower()))
    default = str(default_schema or "").lower()
    return bool(names & {name for db, name in captured if db == default})


def kind(text: str) -> Optional[str]:
    """The statement's leading keyword. A query in parentheses, as in
    (SELECT ...) UNION (SELECT ...), which MySQL needs for an ORDER BY or a
    LIMIT in one branch, is the query inside them."""
    return statement_kind(text.lstrip("( \t\r\n"))


def _unquote(name: str) -> str:
    if name.startswith("`") and name.endswith("`"):
        name = name[1:-1]
    return name.replace("``", "`")


def split_statements(
    statements: Sequence[Dict[str, Any]], captured: Set[Tuple[str, str]]
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """The statements workload.csv holds, and the rest with a reason each."""
    included, excluded = [], []
    for statement in statements:
        text = statement.get("text") or ""
        if (kind(text) or "").upper() not in PLANNABLE_KINDS:
            excluded.append({**statement, "excluded_reason": EXCLUDED_KIND})
        elif statement.get("possibly_cut"):
            # Before the table check: a cut can remove the table's name.
            excluded.append({**statement, "excluded_reason": EXCLUDED_CUT})
        elif not names_a_captured_table(text, statement.get("schema"), captured):
            excluded.append({**statement, "excluded_reason": EXCLUDED_NO_TABLE})
        else:
            included.append(statement)
    return included, excluded


def render_workload_csv(statements: Sequence[Dict[str, Any]]) -> str:
    """One row for each statement in each interval where it ran."""
    out = io.StringIO()
    writer = csv.writer(out, lineterminator="\n")
    writer.writerow(CSV_COLUMNS)
    for statement in statements:
        for interval in statement["intervals"]:
            writer.writerow(
                (
                    _rfc3339(interval["end"]),
                    statement["schema"] or "",
                    statement["text"],
                    interval["calls"],
                    f"{interval['timer_wait_ps'] / 1_000_000:.3f}",
                    interval["rows_sent"],
                    interval["rows_examined"],
                )
            )
    return out.getvalue()


def render_schema_sql(schema: Dict[str, Any]) -> str:
    """SHOW CREATE TABLE for each table, after a USE for its database."""
    tables = schema.get("tables") or []
    lines = [
        "-- Schema captured by ps-discovery with SHOW CREATE TABLE.",
        f"-- {len(tables)} tables, read at {schema.get('read_at')}.",
        "",
    ]
    current = None
    for table in tables:
        if table["schema"] != current:
            current = table["schema"]
            lines += [f"USE {quote_mysql(current)};", ""]
        create = NEXT_ID_OPTION.sub("", table["create"])
        lines += [f"{create.rstrip().rstrip(';')};", ""]
    return "\n".join(lines)


def quote_mysql(name: str) -> str:
    return "`" + str(name).replace("`", "``") + "`"


def render_manifest(
    merged: Dict[str, Any],
    schema: Dict[str, Any],
    collector_version: str,
    schema_source: str,
) -> Dict[str, Any]:
    return {
        "schema_version": SCHEMA_VERSION,
        "engine": "mysql",
        "collector_version": collector_version,
        "capture": {
            "start": merged["start"],
            "end": merged["end"],
            "covered_seconds": merged["covered_seconds"],
            "snapshots": merged["snapshots"],
            "usable_snapshots": merged["usable_snapshots"],
            "failed_snapshots": merged["failed_snapshots"],
        },
        "server": {"version": merged["server"]["version"]},
        "performance_schema": merged["settings"],
        "schema": {
            "source": schema_source,
            "read_at": schema.get("read_at"),
            "databases": schema.get("databases") or [],
            "tables": len(schema.get("tables") or []),
            "unreadable_tables": len(schema.get("failed") or []),
        },
        "intervals": [
            {
                "start": i["start"],
                "end": i["end"],
                "seconds": i["seconds"],
                "calls": i["calls"],
                "skipped": i["skipped"],
            }
            for i in merged["intervals"]
        ],
    }


def render_coverage(
    merged: Dict[str, Any], excluded: Sequence[Dict[str, Any]]
) -> Dict[str, Any]:
    """Counts over the intervals that were not skipped."""
    counted = [i for i in merged["intervals"] if not i["skipped"]]
    coverage: Dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "engine": "mysql",
        "intervals": len(merged["intervals"]),
        "skipped_intervals": len(merged["intervals"]) - len(counted),
        "server_restarts": sum(1 for i in counted if i["restarted"]),
        "digest_calls": sum(i["calls"] for i in counted),
        "overflow_calls": sum(i["overflow_calls"] for i in counted),
        "digest_lost": sum(i["digest_lost"] or 0 for i in counted),
        "intervals_without_event_counts": sum(
            1 for i in counted if any(i[name] is None for name in EVENT_COUNTS.values())
        ),
    }
    for name in EVENT_COUNTS.values():
        coverage[name] = sum(i[name] or 0 for i in counted)
    reasons: Dict[str, Dict[str, int]] = {}
    for statement in excluded:
        entry = reasons.setdefault(
            statement["excluded_reason"], {"statements": 0, "calls": 0}
        )
        entry["statements"] += 1
        entry["calls"] += sum(i["calls"] for i in statement["intervals"])
    coverage["excluded"] = dict(sorted(reasons.items()))
    return coverage


def caveats(
    merged: Dict[str, Any],
    schema: Dict[str, Any],
    coverage: Dict[str, Any],
    log: Optional[Dict[str, Any]] = None,
) -> List[str]:
    """What qualifies the bundle, each with its code."""
    notes = []
    if coverage["overflow_calls"] or coverage["digest_lost"]:
        notes.append(
            f"{label('digest_table_full')}: "
            f"{max(coverage['overflow_calls'], coverage['digest_lost'])} "
            "statements ran after the digest table filled, so they have no row "
            "of their own and are not in workload.csv. Raise "
            "performance_schema_digests_size, or empty the table with TRUNCATE "
            "before the next capture."
        )
    without = (
        coverage["binary_protocol_executions"]
        + coverage["sql_executes"]
        + coverage["stored_program_statements"]
    )
    if without:
        notes.append(
            f"{label('statements_without_digest')}: {without} statements have "
            "no usable digest text: "
            f"{coverage['binary_protocol_executions']} prepared statements run "
            f"over the binary protocol, {coverage['sql_executes']} SQL EXECUTE "
            f"statements and {coverage['stored_program_statements']} statements "
            "inside stored programs. The digest calls to compare with are "
            f"{coverage['digest_calls']}."
        )
    cut = coverage["excluded"].get(EXCLUDED_CUT)
    if cut:
        notes.append(
            f"{label('digest_text_cut')}: {cut['statements']} statements, "
            f"{cut['calls']} calls, have a digest text that ends with ... or "
            "is 90% or more of the digest length limit in bytes, so the text "
            "may be cut. They are left out of workload.csv. Raise "
            "max_digest_length and "
            "performance_schema_max_digest_length to keep them."
        )
    if coverage["server_restarts"]:
        notes.append(
            f"{label('server_restarted')}: the server restarted during "
            f"{coverage['server_restarts']} intervals. In each, the statements "
            "between the earlier snapshot and the restart are not counted."
        )
    if coverage["skipped_intervals"]:
        notes.append(
            f"{label('server_changed')}: {coverage['skipped_intervals']} "
            "intervals were skipped, because their two snapshots came from "
            "different servers, as after a failover."
        )
    if coverage["intervals_without_event_counts"]:
        notes.append(
            f"{label('statement_read_failed')}: in "
            f"{coverage['intervals_without_event_counts']} intervals the "
            "statement counts by event name could not be read, so the "
            "statements without a digest are not counted there."
        )
    if merged.get("untimed_instruments"):
        notes.append(
            f"{label('statement_timing_off')}: when init ran, the instruments "
            f"{', '.join(merged['untimed_instruments'])} counted statements but "
            "did not time them, so the total time in workload.csv of the "
            "statements they count is 0, or covers only the time after timing "
            "was turned on."
        )
    if schema.get("failed"):
        names = ", ".join(f"{t['schema']}.{t['name']}" for t in schema["failed"])
        notes.append(
            f"SHOW CREATE TABLE failed for {len(schema['failed'])} tables, so "
            f"schema.sql leaves them out: {names}."
        )
    tier = coverage.get("histograms") or {}
    notes += list(tier.get("notes") or [])
    missing = tier.get("missing") or []
    if missing:
        notes.append(
            f"{label('histogram_missing')}: {len(missing)} declared columns had no "
            f"histogram at the last collect, so histograms.tsv leaves them out: "
            f"{', '.join(missing)}."
        )
    if log is not None:
        notes += log_caveats(log)
    return notes


def log_caveats(log: Dict[str, Any]) -> List[str]:
    """What qualifies burst.csv: the windows left out, and each window's warnings."""
    counted = log["coverage"]
    notes = []
    if counted["windows_outside_capture"]:
        notes.append(
            f"{label('burst_outside_window')}: "
            f"{counted['windows_outside_capture']} query log windows fall outside "
            "the capture's first and last snapshots, so burst.csv leaves them out."
        )
    if counted.get("windows_overlapping"):
        notes.append(
            f"{label('log_windows_overlap')}: {counted['windows_overlapping']} "
            "query log windows overlap an earlier window, because collects ran "
            "closer together than capture_log_seconds. "
            + (
                f"The {counted['statements_in_overlaps']} statements in the "
                "overlaps are kept once."
                if counted["statements_in_overlaps"]
                else "No statement was in the overlaps."
            )
        )
    if counted["windows_unreadable"]:
        notes.append(
            f"{counted['windows_unreadable']} stored query log windows could not "
            "be read, so burst.csv leaves them out."
        )
    seen: Dict[str, List[str]] = {}
    for warning in log["warnings"]:
        seen.setdefault(warning["code"], []).append(warning["detail"])
    for code, details in seen.items():
        times = f" (in {len(details)} windows)" if len(details) > 1 else ""
        notes.append(f"{label(code)}: {details[0]}{times}.")
    return notes


def render_readme(
    merged: Dict[str, Any],
    schema: Dict[str, Any],
    coverage: Dict[str, Any],
    included: int,
    log: Optional[Dict[str, Any]] = None,
) -> str:
    burst_written = log is not None and log["written"]
    histograms_written = bool((coverage.get("histograms") or {}).get("columns"))
    if burst_written and histograms_written:
        holds = (
            "It holds counts and statement shapes, and two files hold values: "
            "burst.csv, the text of the statements in the slow log with their "
            "literal values, and histograms.tsv, the histograms of the declared "
            "columns with their values. No other file holds a value."
        )
    elif burst_written:
        holds = (
            "It holds counts and statement shapes, and, in burst.csv only, the text "
            "of the statements in the slow log with their literal values."
        )
    elif histograms_written:
        holds = (
            "It holds counts and statement shapes, and in histograms.tsv, the "
            "histograms of the declared columns with their values. No other file "
            "holds a value."
        )
    else:
        holds = (
            "It holds counts and statement shapes, and no value from a table "
            "or from a statement."
        )
    lines = [
        "# MySQL workload bundle",
        "",
        "ps-discovery wrote this bundle from performance_schema statement "
        f"digests on a MySQL server. {holds}",
        "",
        f"- Capture: {merged['start']} to {merged['end']}, "
        f"{_hours(merged['covered_seconds'])} of measured traffic in "
        f"{len(merged['intervals'])} intervals.",
        f"- Server: MySQL {merged['server']['version']}.",
        f"- Statements in workload.csv: {included}.",
        f"- Tables in schema.sql: {len(schema.get('tables') or [])}.",
        "",
        "## Files",
        "",
        "| File | Holds |",
        "| --- | --- |",
        "| `workload.csv` | One row for each statement and interval: the digest "
        "text, calls, total time in microseconds, rows sent and rows examined |",
        "| `schema.sql` | SHOW CREATE TABLE for each table in scope |",
        "| `manifest.json` | When the capture ran, its intervals, and the "
        "performance_schema settings |",
        "| `coverage.json` | The statements the digest table could not describe, "
        "and the statements left out of workload.csv |",
        "",
        "A digest is MySQL's normalized form of a statement. Each literal is "
        "`?`, and a list of values is `(...)`. MySQL also rewrites some "
        "keywords, for example `INTERVAL ? DAY` becomes `INTERVAL ? SQL_TSI_DAY`, "
        "so a digest text does not always parse as SQL.",
        "",
        "## Left out of workload.csv",
        "",
    ]
    if coverage["excluded"]:
        lines += ["| Reason | Statements | Calls |", "| --- | --- | --- |"]
        for reason, counts in coverage["excluded"].items():
            lines.append(f"| {reason} | {counts['statements']} | {counts['calls']} |")
    else:
        lines.append("Nothing.")
    if log is not None:
        lines += ["", *readme_log_section(log)]
    if "histograms" in coverage:
        lines += ["", *readme_histogram_section(coverage["histograms"])]
    notes = caveats(merged, schema, coverage, log)
    lines += ["", "## Caveats", ""]
    lines += [f"- {note}" for note in notes] if notes else ["None."]
    return "\n".join(lines) + "\n"


def readme_histogram_section(tier: Dict[str, Any]) -> List[str]:
    """The README's section on histograms.tsv."""
    lines = ["## histograms.tsv", ""]
    if not tier["columns"]:
        lines.append(
            "Distributions were declared, but no histogram was captured, so there "
            "is no histograms.tsv. The caveats below say why."
        )
        return lines
    lines += [
        "histograms.tsv holds the MySQL histogram of each declared column, with "
        "its values: one line per column, the column's name, a tab, and the "
        "histogram as information_schema.COLUMN_STATISTICS gives it. A string "
        "value is base64, as MySQL writes it. A histogram is built from a sample "
        "of the rows, at its sampling rate.",
        "",
        "| Column | Type | Buckets | Sampling rate | Last updated |",
        "| --- | --- | --- | --- | --- |",
    ]
    for column in tier["columns"]:
        lines.append(
            f"| {column['column']} | {column['histogram_type']} | "
            f"{column['buckets']} | {column['sampling_rate']} | "
            f"{column['last_updated']} |"
        )
    return lines


def readme_log_section(log: Dict[str, Any]) -> List[str]:
    """The README's section on burst.csv."""
    counted = log["coverage"]
    lines = ["## burst.csv", ""]
    if not log["written"]:
        lines.append(
            f"capture_log was on, but no statement in the {len(counted['windows'])} "
            "query log windows inside the capture names a captured table, so "
            "there is no burst.csv."
        )
        return lines
    lines += [
        "burst.csv holds each statement that the slow log recorded in "
        f"{len(counted['windows'])} windows, with its literal values: "
        f"{counted['statements_kept']} of the {counted['statements_read']} "
        "statements read. A statement is kept when it names a captured table. "
        "BEGIN, START TRANSACTION, COMMIT, ROLLBACK and SET autocommit are kept "
        "where they open or close a transaction that holds a kept statement, so "
        "a reader can frame each transaction per session. The rest are left "
        "out.",
        "",
        f"- Sessions: {counted['sessions']}. `session_id` is "
        "`<window>.<run>.<thread id>`, because a thread id names one connection "
        "only within one run of the server.",
        "- The slow log records a prepared statement run over the binary "
        "protocol, and an SQL EXECUTE, with its values. It does not record the "
        "statements inside a stored program, only the CALL.",
        "",
        "| Window | Source | Start | End | Statements read | Kept |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    for window in counted["windows"]:
        lines.append(
            f"| {window['window']} | {window['source']} | {window['start']} | "
            f"{window['end']} | {window['statements_read']} | "
            f"{window['statements_kept']} |"
        )
    return lines


def _hours(seconds: Optional[float]) -> str:
    return f"{(seconds or 0) / 3600:.1f} hours"


def _rfc3339(value: str) -> str:
    """2026-11-26T17:00:00.123456+00:00 as 2026-11-26T17:00:00.123456Z."""
    return value[:-6] + "Z" if value.endswith("+00:00") else value
