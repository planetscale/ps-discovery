"""Write the sharding planning tools' input files.

Those tools read three things: a query workload, a schema, and a row count per
table. Those are what this writes, and nothing beyond them. A file nothing reads
is a file someone has to explain.

Every statement is emitted: there is no cap, floor or quota, because ranking a
workload needs a cost model, which belongs to the planning tools and not here.
"""

import hashlib
import json
import os
import re
import time
from collections import Counter
from pathlib import Path
from typing import (
    Any,
    Dict,
    Iterator,
    List,
    Optional,
    Sequence,
    Set,
    Tuple,
    Union,
)

from planetscale_discovery.workload import bundle_burst
from planetscale_discovery.workload.distributions import (
    DISTRIBUTIONS_SCHEMA_VERSION,
    DISTRIBUTIONS_SOURCE,
)
from planetscale_discovery.workload.valuehash import join_hash
from planetscale_discovery.workload.codes import label
from planetscale_discovery.workload.collect import MCF_KEPT
from planetscale_discovery.workload.schema_sql import (
    application_views,
    render_schema_sql,
    validate_round_trip,
)

# manifest.json's shape is set by the tool that reads it, so the version is a
# contract with that tool rather than a description of this one.
MANIFEST_SCHEMA_VERSION = 3

# column_stats.json is ours, read by the migration tooling rather than the
# planning tools, so its version moves with this repository.
# 2 added top_value_hashes: the top values, each as its unsalted join hash.
COLUMN_STATS_SCHEMA_VERSION = 2

# table_activity.json is ours as well, read by the migration tooling.
# 2 added the size, growth and peak fields.
TABLE_ACTIVITY_SCHEMA_VERSION = 2

# What the query log is for: statements that route to data.
PLANNABLE_KINDS = frozenset({"SELECT", "INSERT", "UPDATE", "DELETE", "MERGE"})

# The cardinality format. Version 1 nests each table's row count with the
# column statistics collected for it.
CARDINALITY_FILE_VERSION = 1
CARDINALITY_EXCLUDED_SCHEMAS = frozenset(
    {"pg_catalog", "information_schema", "pg_toast", "__neki"}
)
CARDINALITY_RELKIND = "r"
CARDINALITY_BASENAME = "plantest_counts.json"


def write_bundle(
    out_dir: Union[str, Path],
    merged: Dict[str, Any],
    schema_analysis: Dict[str, Any],
    collector_version: str,
    target_schemas: Optional[Sequence[str]] = None,
    bursts: Optional[Sequence[Dict[str, Any]]] = None,
    distributions: Optional[Dict[str, Any]] = None,
    distributions_hash_values: bool = False,
    schema_read: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Write the bundle and return a summary of what it holds.

    The bundle is the planning tools' input and nothing else: a query workload,
    a schema and a row count per table. The summary is returned for the command
    line to print and for the README, and is not itself a file. A reader that
    needs a number takes it from the files themselves.
    """
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(out_dir, 0o700)

    # First, so it exists before any content does.
    gitignore = out_dir / ".gitignore"
    if not gitignore.exists():
        _write_text(gitignore, "*\n")

    statements = list((merged.get("statements") or {}).values())
    covered = merged.get("covered_seconds")
    known = known_table_names(schema_analysis, target_schemas=target_schemas)
    outside = out_of_scope_names(schema_analysis, target_schemas)
    plannable, excluded = _split_by_plannability(statements, known, outside)

    identity = capture_id(merged)
    _write_text(
        out_dir / "workload.sql", render_workload_sql(plannable, covered, identity)
    )

    schema = render_schema_sql(schema_analysis, target_schemas=target_schemas)
    parse = validate_round_trip(schema["statements"])
    # A statement the parser rejects is left out, so schema.sql always parses.
    # The count is reported rather than written to a file of its own.
    schema_sql = (
        parse["clean_sql"] if parse.get("clean_sql") is not None else schema["sql"]
    )
    _write_text(out_dir / "schema.sql", f"-- neki:capture {identity}\n{schema_sql}")

    cardinality = write_cardinality(
        out_dir,
        schema_analysis,
        target_schemas,
        columns=merged.get("columns"),
        tables=merged.get("tables"),
    )
    _write_json(
        out_dir / "manifest.json",
        render_manifest(
            merged, collector_version, bundle_burst.log_reads(bursts or [], merged)
        ),
    )
    columns = render_column_stats(merged, identity)
    _write_json(out_dir / "column_stats.json", columns)
    hashed_columns = sum(1 for c in columns["columns"] if c.get("top_value_hashes"))
    _write_json(
        out_dir / "table_activity.json", render_table_activity(merged, identity)
    )

    burst_summary, outside_window, unreadable_bursts = bundle_burst.write_bursts(
        out_dir, bursts or [], merged, known
    )

    # The distribution tier's readings; absent stays absent, no file.
    distributions_summary = _write_distributions(
        out_dir, distributions, identity, distributions_hash_values
    )

    summary = {
        "capture_id": identity,
        "burst": burst_summary,
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "discovery_version": collector_version,
        "basis": merged.get("basis"),
        "covered_seconds": covered,
        "coverage": merged.get("coverage"),
        "totals": merged.get("totals"),
        "statements": {
            "collected": len(statements),
            "in_workload_sql": len(plannable),
            "excluded_from_workload_sql": len(excluded),
            "excluded_kinds": sorted({s.get("query_kind") or "" for s in excluded}),
            "excluded_calls": sum((s["counters"].get("calls") or 0) for s in excluded),
            "excluded_not_this_application": sum(
                1
                for s in excluded
                if s.get("excluded_reason") == "references no captured table"
            ),
            "excluded_truncated": sum(
                1
                for s in excluded
                if s.get("excluded_reason") == "statement text was truncated"
            ),
            "excluded_outside_schemas": sum(
                1 for s in excluded if s.get("excluded_reason") == OUTSIDE_SCHEMAS
            ),
        },
        # None means every non-system schema.
        "schemas": sorted(target_schemas) if target_schemas else None,
        "schema": {
            "statements": len(schema["statements"]),
            "tables": len(schema["tables"]),
            "views": len(schema.get("views") or []),
            "parse_ok": parse.get("ok"),
            "parse_available": parse.get("available"),
            "parse_failures": len(parse.get("failures") or []),
            # When the schema was read, and how often it changed in the window.
            "read": schema_read,
            "changes": _schema_change_count(merged),
        },
        "cardinality": cardinality,
        "distributions": distributions_summary,
        # How many columns in column_stats.json carry their top values as hashes.
        "column_stats_hashed": hashed_columns,
        "resets_observed": merged.get("resets_observed"),
        "caveats": _caveats(
            merged,
            excluded,
            parse,
            cardinality,
            burst_summary,
            outside_window,
            unreadable_bursts,
            distributions_summary,
            plannable,
            schema_read,
        ),
    }
    _write_text(out_dir / "README.md", _render_readme(summary, out_dir))
    return summary


def _write_distributions(
    out_dir: Path,
    distributions: Optional[Dict[str, Any]],
    identity: str,
    hash_values: bool,
) -> Dict[str, Any]:
    """Write distributions.json, hashing values when hash_values is true.
    No readings, no file; the notes become caveats either way."""
    distributions = distributions or {}
    notes = list(distributions.get("notes") or [])
    columns = []
    for col in distributions.get("columns") or []:
        where = f"{col.get('table')}.{col.get('column')}"
        try:
            # The field name declares the content: value_hash, or value.
            mcv = col["mcv"]
            entry = {k: v for k, v in col.items() if k != "type"}
            if hash_values:
                mcv, unhashable = _hash_mcv(col["type"], mcv)
                if unhashable:
                    notes.append(
                        f"distributions: {where}: {unhashable} value(s) left out, "
                        f"because a {col['type']} value of that form has no hash"
                    )
                    freqs = [m["frequency"] for m in mcv]
                    entry["mcv_coverage"] = min(1.0, sum(freqs)) if freqs else None
        except (KeyError, TypeError) as exc:
            # A malformed entry omits its column, never the bundle.
            notes.append(f"distributions: {where} not written: {exc}")
            continue
        columns.append({**entry, "mcv": mcv})
    if columns:
        doc = {
            "schema_version": DISTRIBUTIONS_SCHEMA_VERSION,
            "capture_id": identity,
            "source": DISTRIBUTIONS_SOURCE,
            "values_hashed": bool(hash_values),
            "columns_declared": distributions.get("columns_declared") or {},
            "columns": columns,
        }
        _write_text(
            out_dir / "distributions.json",
            json.dumps(doc, indent=2, sort_keys=True) + "\n",
        )
    return {
        "taken": bool(columns),
        "columns": len(columns),
        "column_names": [f"{c['table']}.{c['column']}" for c in columns],
        "values_hashed": bool(hash_values),
        "notes": notes,
    }


def _hash_mcv(
    type_name: str, mcv: List[Dict[str, Any]]
) -> Tuple[List[Dict[str, Any]], int]:
    hashed = []
    for m in mcv:
        try:
            value_hash = join_hash(type_name, m["value"])
        except ValueError:
            continue
        hashed.append({"value_hash": value_hash, "frequency": m["frequency"]})
    return hashed, len(mcv) - len(hashed)


def capture_id(merged: Dict[str, Any]) -> str:
    """A short name for one capture, derived from what makes it that capture.

    Two captures of the same database over the same window produce the same id,
    and any other pair produces a different one. That is what makes it useful
    for correlating files: an id that was random would only say "these came from
    one run", and could not confirm which run.

    Eight hex characters. The inputs are a database and a pair of timestamps, so
    the space is nowhere near large enough for a collision to matter.
    """
    server = merged.get("server") or {}
    coverage = merged.get("coverage") or {}
    material = "|".join(
        str(part)
        for part in (
            server.get("database"),
            server.get("database_oid"),
            coverage.get("window_start"),
            coverage.get("window_end"),
        )
    )
    return hashlib.sha256(material.encode("utf-8", "replace")).hexdigest()[:8]


def bundle_dir_name(merged: Dict[str, Any]) -> str:
    """The directory one capture is written to, carrying its id."""
    return f"workload-{capture_id(merged)}"


def render_manifest(
    merged: Dict[str, Any],
    collector_version: str,
    log: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """How the capture was taken, for a consumer that reads the bundle later.

    The shape is fixed by that consumer, and holds when the capture happened
    rather than what it found. Anything a reader can get from the files the
    planner reads is not repeated here.

    ``log`` is bundle_burst.log_reads(): how the query log's reads covered the
    window. No other file records it. Without it, the key is left out, so a
    reader cannot take its absence for a log that covered nothing.

    Timestamps come from the database server, not the host running cron, so a
    clock difference between the two cannot shift the window. The bounds of a
    log_fdw read are the exception: they come from the host that ran collect.
    """
    coverage = merged.get("coverage") or {}
    manifest = {
        "schema_version": MANIFEST_SCHEMA_VERSION,
        "capture_id": capture_id(merged),
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "discovery_version": collector_version,
        "window": {
            "start": coverage.get("window_start"),
            "end": coverage.get("window_end"),
            "tz": "UTC",
        },
        "intervals": [
            {
                "start": interval.get("start"),
                "end": interval.get("end"),
                "calls": int(interval.get("calls") or 0),
            }
            for interval in (coverage.get("intervals") or [])
        ],
        "intervals_skipped": coverage.get("intervals_skipped") or [],
        "resets_observed": merged.get("resets_observed") or 0,
        "capped": bool(merged.get("row_cap_reached")),
        "pgss": merged.get("pgss") or {"max": None, "evicted": None},
    }
    if log is not None:
        manifest["log"] = log
    return manifest


# A column whose top value moves by more than this between the first and last
# reading has changed shape during the capture, which is worth pointing at.
SKEW_DRIFT_THRESHOLD = 0.05


def render_column_stats(merged: Dict[str, Any], identity: str) -> Dict[str, Any]:
    """How each column's values are distributed, for judging a shard key.

    Row counts say how big a table is. This says whether a column can spread it:
    a key whose most common value holds 40% of the rows puts 40% of that table
    on one shard however many shards there are, and a row count cannot show it.

    The values behind the top frequencies appear only as unsalted join hashes,
    in ``top_value_hashes``. ``histogram_bounds`` is never read.
    """
    columns = merged.get("columns") or []
    drifted = [
        column
        for column in columns
        if column.get("top_share") is not None
        and (column.get("first_seen") or {}).get("top_share") is not None
        and abs(column["top_share"] - column["first_seen"]["top_share"])
        > SKEW_DRIFT_THRESHOLD
    ]
    return {
        "schema_version": COLUMN_STATS_SCHEMA_VERSION,
        "capture_id": identity,
        "source": "pg_stats",
        "most_common_frequencies_kept": MCF_KEPT,
        "columns_measured": len(columns),
        "columns_whose_skew_moved": len(drifted),
        "columns": columns,
    }


def render_table_activity(merged: Dict[str, Any], identity: str) -> Dict[str, Any]:
    """How much each table was written and read, and which indexes served it.

    Two things the query log cannot say. Statements are not parsed, so the log
    never attributes a write to a table, and write concentration is what decides
    whether a shard becomes a hotspot. And an index's scan count is evidence of
    the access path arrived at from real use rather than inferred from a
    statement: the column at the front of the busiest index is a shard-key
    candidate on its own footing.

    It also carries the bytes. A row count cannot say how big a shard will be,
    and shard count is decided in bytes, so each table and index reports its
    size, its size at the start of the window, and the difference. Sizes are
    gauges and are carried; the write counters are differenced.

    Counters are for the measured window, differenced from the snapshots, so
    they line up with the same window ``manifest.json`` describes. Index
    definitions are not repeated here, because ``schema.sql`` holds them.
    """
    coverage = merged.get("coverage") or {}

    # A counter no snapshot read, such as idx_scan on a table with no index, is
    # absent, and an absent counter is not a counter at zero.
    def counter(entry, name):
        value = (entry.get("counters") or {}).get(name)
        return None if value is None else int(value)

    # The cumulative path carries raw snapshot entries, which hold gauges under
    # the same key, so one reader serves both.
    def gauge(entry, name):
        value = (entry.get("gauges") or {}).get(name)
        return None if value is None else int(value)

    def first_seen(entry, name):
        value = (entry.get("first_seen") or {}).get(name)
        return None if value is None else int(value)

    def growth(entry, name):
        last, earlier = gauge(entry, name), first_seen(entry, name)
        return None if last is None or earlier is None else last - earlier

    tables = [
        {
            "table": name,
            "rows_inserted": counter(entry, "n_tup_ins"),
            "rows_updated": counter(entry, "n_tup_upd"),
            "rows_deleted": counter(entry, "n_tup_del"),
            "index_scans": counter(entry, "idx_scan"),
            "sequential_scans": counter(entry, "seq_scan"),
            "rows_read_sequentially": counter(entry, "seq_tup_read"),
            # Bytes, because a shard is sized in bytes and a row count cannot
            # say how big one is. total includes TOAST and every index.
            "total_size_bytes": gauge(entry, "total_size_bytes"),
            "table_size_bytes": gauge(entry, "table_size_bytes"),
            "indexes_size_bytes": gauge(entry, "indexes_size_bytes"),
            "first_seen": {
                "total_size_bytes": first_seen(entry, "total_size_bytes"),
                "table_size_bytes": first_seen(entry, "table_size_bytes"),
                "indexes_size_bytes": first_seen(entry, "indexes_size_bytes"),
            },
            "total_size_growth_bytes": growth(entry, "total_size_bytes"),
            # The busiest interval, not the window average. A shard is sized
            # for its peak.
            "peak_writes_per_second": (entry.get("peak") or {}).get(
                "peak_writes_per_second"
            ),
            "peak_interval_start": (entry.get("peak") or {}).get("peak_interval_start"),
        }
        for name, entry in sorted((merged.get("tables") or {}).items())
    ]
    indexes = [
        {
            "table": entry.get("table"),
            "index": entry.get("index"),
            # The column a lookup goes through, which is what makes this a
            # shard-key signal rather than a usage statistic.
            "leading_column": entry.get("leading_column"),
            "is_unique": bool(entry.get("is_unique")),
            "is_primary": bool(entry.get("is_primary")),
            "scans": counter(entry, "idx_scan"),
            "rows_read": counter(entry, "idx_tup_read"),
            "rows_fetched": counter(entry, "idx_tup_fetch"),
            # An index moves with its shard and routinely exceeds its table.
            "size_bytes": gauge(entry, "size_bytes"),
            "first_seen": {"size_bytes": first_seen(entry, "size_bytes")},
            "size_growth_bytes": growth(entry, "size_bytes"),
        }
        for _, entry in sorted((merged.get("indexes") or {}).items())
    ]
    return {
        "schema_version": TABLE_ACTIVITY_SCHEMA_VERSION,
        "capture_id": identity,
        "source": "pg_stat_user_tables + pg_stat_user_indexes",
        # The same window manifest.json describes, so the two can be read together.
        "window": {
            "start": coverage.get("window_start"),
            "end": coverage.get("window_end"),
            "tz": "UTC",
            "seconds": merged.get("covered_seconds"),
            "intervals": coverage.get("intervals_used"),
        },
        "tables_measured": len(tables),
        "indexes_measured": len(indexes),
        # Named for the window, not for the index. An index unused across a
        # short capture is not an unused index, and a reader should not be
        # invited to delete it.
        "indexes_not_scanned_in_window": sum(1 for i in indexes if i["scans"] == 0),
        "tables": tables,
        "indexes": indexes,
    }


def known_table_names(
    schema_analysis: Dict[str, Any],
    target_schemas: Optional[Sequence[str]] = None,
) -> Set[str]:
    """Lowercased relation names from the captured schema, bare and qualified.

    Views count. The schema analyzer keeps them in their own section, because
    ``table_analysis`` selects ``relkind IN ('r','p')``. An application that
    reads through a view names only the view, so leaving views out drops that
    traffic from the query log. An extension's own views are not the
    application's, and ``application_views`` is what draws that line.

    target_schemas must match what render_schema_sql() was given, or a query
    against a table left out of schema.sql can still count as known here.
    """
    wanted = set(target_schemas) if target_schemas else None
    names: Set[str] = set()
    for schema, name in _relations(schema_analysis):
        if wanted and schema not in wanted:
            continue
        names.add(name.lower())
        if schema:
            names.add(f"{schema.lower()}.{name.lower()}")
    return names


def _relations(schema_analysis: Dict[str, Any]) -> Iterator[Tuple[str, str]]:
    """Each table and application view as (schema, name), as the catalog
    spells them."""
    sections = (
        (schema_analysis.get("table_analysis") or [], "table_name"),
        (application_views(schema_analysis), "view_name"),
    )
    for relations, name_field in sections:
        for relation in relations:
            name = relation.get(name_field) or ""
            if name:
                yield relation.get("schema_name") or "", name


def out_of_scope_names(
    schema_analysis: Dict[str, Any],
    target_schemas: Optional[Sequence[str]] = None,
) -> Dict[str, Set[str]]:
    """The relations outside target_schemas: each name, bare and qualified,
    mapped to the schemas that hold a relation of that name.

    The stored schema covers every non-system schema, whatever target_schemas
    says. So a statement on a schema left out of scope can still be named for
    what it is, and not mistaken for a monitoring tool's query.
    """
    if not target_schemas:
        return {}
    wanted = set(target_schemas)
    names: Dict[str, Set[str]] = {}
    for schema, name in _relations(schema_analysis):
        # A system schema is never the application's, in or out of scope.
        if not schema or schema in wanted or schema in CARDINALITY_EXCLUDED_SCHEMAS:
            continue
        # Lowercased to match a statement's words, while the schema keeps its
        # spelling, because workload.schemas is case sensitive.
        names.setdefault(f"{schema.lower()}.{name.lower()}", set()).add(schema)
        names.setdefault(name.lower(), set()).add(schema)
    return names


def schemas_left_out(
    schema_analysis: Dict[str, Any],
    target_schemas: Optional[Sequence[str]] = None,
) -> Dict[str, int]:
    """Each non-system schema outside target_schemas that holds a table with
    rows, and how many such tables it holds.

    A negative estimate counts. PostgreSQL 14 and later report -1 for a table
    that was never vacuumed or analyzed, so its row count is unknown, not 0. A
    new schema that the application writes is often in that state at init.
    """
    if not target_schemas:
        return {}
    wanted = set(target_schemas)
    left_out: Dict[str, int] = {}
    for table in schema_analysis.get("table_analysis") or []:
        schema = table.get("schema_name")
        if not schema or schema in wanted or schema in CARDINALITY_EXCLUDED_SCHEMAS:
            continue
        try:
            rows = float(table.get("estimated_rows") or 0)
        except (TypeError, ValueError):
            rows = 0.0
        if rows != 0:
            left_out[schema] = left_out.get(schema, 0) + 1
    return dict(sorted(left_out.items()))


# The exclusion reason for a statement on a schema left out of scope.
OUTSIDE_SCHEMAS = "references a table outside the configured schemas"


def _words(query: str) -> Set[str]:
    return set(re.findall(r"[a-z_][a-z0-9_$]*(?:\.[a-z_][a-z0-9_$]*)?", query.lower()))


def _touches_a_known_table(query: str, known: Set[str]) -> bool:
    """Whether the statement names any table from the captured schema."""
    return bool(_words(query) & known)


def _split_by_plannability(
    statements: Sequence[Dict[str, Any]],
    known: Optional[Set[str]] = None,
    outside: Optional[Dict[str, Set[str]]] = None,
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    plannable, excluded = [], []
    outside = outside or {}
    for statement in statements:
        query = statement.get("query") or ""
        kind = (statement.get("query_kind") or "").upper()
        if not query or kind not in PLANNABLE_KINDS:
            excluded.append(statement)
            continue
        # A statement naming no captured table is not this application's
        # workload -- it is monitoring, psql, or this tool's own catalog reads.
        # The planner cannot plan a relation absent from schema.sql either.
        # The exception is a table in a schema the configuration left out:
        # that statement can be the application's, so it is counted apart.
        if known and not _touches_a_known_table(query, known):
            named = _words(query) & outside.keys()
            schemas = sorted({schema for name in named for schema in outside[name]})
            if schemas:
                statement["excluded_reason"] = OUTSIDE_SCHEMAS
                statement["excluded_schemas"] = schemas
            else:
                statement["excluded_reason"] = "references no captured table"
            excluded.append(statement)
            continue
        if statement.get("text_truncated"):
            statement["excluded_reason"] = "statement text was truncated"
            excluded.append(statement)
            continue
        plannable.append(statement)
    return plannable, excluded


def render_workload_sql(
    statements: Sequence[Dict[str, Any]],
    covered_seconds: Optional[float],
    identity: str = "",
) -> str:
    """The query log: one statement per record, with its counters as headers."""
    lines = [
        "-- Workload captured by ps-discovery.",
    ]
    if identity:
        lines.append(f"-- neki:capture {identity}")
    if covered_seconds:
        lines += [
            f"-- Observed over {covered_seconds:.0f} seconds of traffic.",
            "-- Every statement that ran during the window is included.",
            "-- A statement whose counters did not move is omitted. Nothing is ranked.",
        ]
    else:
        lines.append("-- One snapshot only: lifetime totals, not a measured window.")
        lines.append("-- Nothing is ranked.")
    lines.append("")

    for statement in sorted(statements, key=lambda s: s["id"]):
        counters = statement.get("counters") or {}
        # Absent, not 0, when the server cannot say which calls were nested.
        nested = statement.get("nested_calls")
        lines.append(f"-- neki:stmt id={statement['id']}")
        lines.append(
            "-- neki:metrics"
            f" calls={_num(counters.get('calls'))}"
            f" total_exec_time_ms={_ms(counters.get('total_exec_time'))}"
            f" rows={_num(counters.get('rows'))}"
            + ("" if nested is None else f" nested_calls={_num(nested)}")
        )
        text = (statement.get("query") or "").rstrip().rstrip(";")
        lines.append(f"{text};")
        lines.append("")
    return "\n".join(lines) + "\n"


def render_cardinality(
    schema_analysis: Dict[str, Any],
    target_schemas: Optional[Sequence[str]] = None,
    columns: Optional[Sequence[Dict[str, Any]]] = None,
    tables: Optional[Any] = None,
) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """Build the cardinality document: version field, rowCount per table,
    column statistics where collected; analyze timestamps surface only in meta."""
    stats: Dict[str, Dict[str, Any]] = {}
    never_analyzed: List[str] = []
    excluded_relkinds = 0
    table_count = 0
    wanted = set(target_schemas) if target_schemas else None

    for table in schema_analysis.get("table_analysis") or []:
        schema = table.get("schema_name")
        name = table.get("table_name")
        if not schema or not name or schema in CARDINALITY_EXCLUDED_SCHEMAS:
            continue
        if wanted is not None and schema not in wanted:
            continue
        # Default to 'r': the analyzer selects only ordinary and partitioned tables,.
        if (table.get("table_type") or CARDINALITY_RELKIND) != CARDINALITY_RELKIND:
            excluded_relkinds += 1
            continue

        raw = table.get("estimated_rows")
        try:
            if raw is not None and float(raw) < 0:
                never_analyzed.append(f"{schema}.{name}")
        except (TypeError, ValueError):
            pass

        stats.setdefault(schema, {})[name] = {"rowCount": _reltuples(raw)}
        table_count += 1

    column_count = _attach_column_stats(stats, columns)

    meta = {
        "table_count": table_count,
        "schema_count": len(stats),
        "column_count": column_count,
        "never_analyzed": sorted(never_analyzed),
        "last_analyzed": _last_analyzed(tables, stats),
        "excluded_non_ordinary_tables": excluded_relkinds,
        "format": f"cardinality_v{CARDINALITY_FILE_VERSION}",
    }
    return {"version": CARDINALITY_FILE_VERSION, "tables": stats}, meta


def _attach_column_stats(
    stats: Dict[str, Dict[str, Any]], columns: Optional[Sequence[Dict[str, Any]]]
) -> int:
    """Fold the decoded column statistics into their table's entry: only
    index/constraint columns with a decoded NDV; absent keys, never nulls."""
    by_table: Dict[str, List[Dict[str, Any]]] = {}
    for column in columns or []:
        by_table.setdefault(str(column.get("table")), []).append(column)

    count = 0
    for schema, tables in stats.items():
        for name, entry in tables.items():
            emitted: Dict[str, Any] = {}
            for column in by_table.get(f"{schema}.{name}") or []:
                if not column.get("in_index_or_constraint"):
                    continue
                ndv, null_frac = column.get("ndv"), column.get("null_frac")
                if ndv is None or null_frac is None:
                    continue
                emitted[str(column["column"])] = {
                    "NDV": float(ndv),
                    "NullFrac": float(null_frac),
                }
                count += 1
            # Absent, not null: a table with no collected columns has no key.
            if emitted:
                entry["columns"] = emitted
    return count


def _last_analyzed(
    tables: Optional[Any], stats: Dict[str, Dict[str, Any]]
) -> Dict[str, str]:
    """GREATEST(last_analyze, last_autoanalyze) per table, so a never-analyzed
    table reads as an absence rather than a claim of freshness. Only the tables
    the document holds appear."""
    rows = tables.values() if isinstance(tables, dict) else tables or []
    included = {f"{schema}.{name}" for schema, names in stats.items() for name in names}
    out = {}
    for entry in rows:
        stamps = [
            str(s)
            for s in (entry.get("last_analyze"), entry.get("last_autoanalyze"))
            if s
        ]
        name = str(entry.get("table") or "")
        if name in included and stamps:
            out[name] = max(stamps)
    return dict(sorted(out.items()))


def write_cardinality(
    out_dir: Union[str, Path],
    schema_analysis: Dict[str, Any],
    target_schemas: Optional[Sequence[str]] = None,
    columns: Optional[Sequence[Dict[str, Any]]] = None,
    tables: Optional[Any] = None,
) -> Dict[str, Any]:
    """Write both cardinality filenames with identical content."""
    doc, meta = render_cardinality(schema_analysis, target_schemas, columns, tables)
    out_dir = Path(out_dir)
    stem = Path(CARDINALITY_BASENAME).stem
    base_path = out_dir / f"{stem}.json"
    card_path = out_dir / f"{stem}-card.json"

    # Two-space indent and a trailing newline, matching the consumer's own output byte.
    payload = json.dumps(doc, indent=2, sort_keys=True) + "\n"
    for path in (base_path, card_path):
        _write_text(path, payload)

    meta["paths"] = {"base": str(base_path), "cardinality": str(card_path)}
    return meta


def _reltuples(value: Any) -> float:
    """Any negative value becomes 0, matching the consumer's normalization."""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return 0.0
    return number if number > 0 else 0.0


def _caveats(
    merged,
    excluded,
    parse,
    cardinality,
    burst_summary=None,
    outside_window=None,
    unreadable_bursts=None,
    distributions_summary=None,
    plannable=None,
    schema_read=None,
) -> List[str]:
    """Notes that change how the counts in this bundle should be read."""
    caveats: List[str] = []
    burst_summary = burst_summary or {}
    outside_window = outside_window or []
    distributions = distributions_summary or {}
    # The tier's omissions are caveats verbatim, never silently absent.
    caveats.extend(distributions.get("notes") or [])
    if distributions.get("taken") and not distributions["values_hashed"]:
        caveats.append(
            "distributions.json carries the most common values VERBATIM: "
            "handle this bundle like burst.csv."
        )

    if merged.get("basis") != "windowed":
        # Names the cause first. Leading with "since the statistics were last
        # reset" reads as though something cleared them, when the only fact is
        # that one snapshot cannot be differenced against anything.
        caveats.append(
            "Only one snapshot was collected, so this is not a measured window. "
            "The counters are lifetime totals for each statement, and no rate "
            "can be derived from them. Run 'collect' at least twice, some hours "
            "apart, for a measured window."
        )

    tables = (merged.get("tables") or {}).values()
    if tables and not any(
        (t.get("gauges") or {}).get("total_size_bytes") is not None for t in tables
    ):
        caveats.append(
            "No table size was reported, so table_activity.json holds null "
            "rather than a byte count. Read null as not measured, not as empty."
        )
    elif merged.get("basis") == "windowed" and not any(
        (t.get("first_seen") or {}).get("total_size_bytes") is not None for t in tables
    ):
        caveats.append(
            "Sizes were measured once, so no growth figure could be derived. "
            "A growth rate needs a size reading at each end of the window."
        )

    empty_stats = _empty_column_stats(merged)
    if empty_stats:
        caveats.append(empty_stats)
    failed_reads = merged.get("pg_stats_failed_reads") or 0
    if failed_reads and merged.get("pg_stats_read"):
        # Only the collect console showed these, and the bundle outlives it.
        caveats.append(
            f"{failed_reads} snapshot(s) could not read pg_stats "
            f"({label('column_stats_read_failed')}). column_stats.json holds "
            "the last reading that succeeded, taken at "
            f"{merged.get('pg_stats_read_at') or 'an unknown time'}."
        )

    pgss = merged.get("pgss") or {}
    if pgss.get("evicted"):
        # The window's own evictions. W202 at init only says they are possible.
        limit = f" (now {pgss['max']})" if pgss.get("max") else ""
        caveats.append(
            "pg_stat_statements was full during the window, so it discarded "
            "entries. It discards the least-executed statements first. A "
            "statement that ran rarely can be missing from workload.sql, or "
            "its counts can be low. Raise pg_stat_statements.max"
            f"{limit} before the next capture."
        )

    skipped = (merged.get("coverage") or {}).get("intervals_skipped") or []
    if skipped:
        caveats.append(
            f"{len(skipped)} interval(s) were skipped and are excluded from the "
            "window, so rates are over observed time only."
        )

    if merged.get("resets_observed"):
        caveats.append(
            f"Statistics were reset {merged['resets_observed']} time(s) during "
            "collection. Affected intervals were recovered from absolute "
            "counters rather than discarded."
        )

    # An empty capture and a busy one look the same in a file listing, so the
    # bundle has to say which it is. The extension records nothing when
    # pg_stat_statements.track is 'none', and init stops for that, so a capture
    # that reaches here with no calls saw a database that was genuinely idle.
    calls = (merged.get("totals") or {}).get("calls") or 0
    if not calls:
        caveats.append(
            "No queries ran on this database during the capture window, so "
            "there is no workload here to plan a sharding scheme from. Capture "
            "again over a period when the application is in use."
        )

    foreign = [
        s
        for s in excluded
        if s.get("excluded_reason") == "references no captured table"
    ]
    truncated = [
        s
        for s in excluded
        if s.get("excluded_reason") == "statement text was truncated"
    ]
    other = [s for s in excluded if not s.get("excluded_reason")]

    if truncated:
        caveats.append(
            f"{len(truncated)} statement(s) were longer than the text limit and "
            "are left out, because a statement cut mid-way cannot be read back. "
            "Raise workload.statement_text_max_chars to keep them."
        )

    if other:
        calls = sum((s["counters"].get("calls") or 0) for s in other)
        caveats.append(
            f"{len(other)} statement(s) are left out because they read and "
            f"write no data, so there is nothing to route: "
            f"{', '.join(sorted({s.get('query_kind') or '' for s in other}))}. "
            f"They ran {calls:,.0f} time(s)."
        )

    outside = [s for s in excluded if s.get("excluded_reason") == OUTSIDE_SCHEMAS]
    if outside:
        calls = sum((s["counters"].get("calls") or 0) for s in outside)
        per_schema = Counter(
            schema for s in outside for schema in s.get("excluded_schemas") or []
        )
        listed = ", ".join(f"{name} ({n})" for name, n in sorted(per_schema.items()))
        caveats.append(
            f"{len(outside)} statement(s) are left out because they name no "
            "table in the configured schemas, and they name a table in another "
            f"schema. Statements per schema: {listed}. They ran {calls:,.0f} "
            "time(s), and they can be your application's traffic. To keep "
            "them, add those schemas to workload.schemas and run 'finalize' "
            "again. The session holds these statements and the schema of their "
            "tables, but no table activity for those schemas."
        )

    if foreign:
        calls = sum((s["counters"].get("calls") or 0) for s in foreign)
        caveats.append(
            f"{len(foreign)} statement(s) are left out because they name no "
            f"table or view from your schema. They ran {calls:,.0f} time(s), "
            "and they are monitoring tools, psql, and this tool's own reads of "
            "the system catalogs rather than your application's traffic."
        )

    nested = [s for s in plannable or [] if s.get("nested_calls")]
    if nested:
        only = sum(
            1
            for s in nested
            if s["nested_calls"] >= ((s.get("counters") or {}).get("calls") or 0)
        )
        caveats.append(
            f"{len(nested)} statement(s) in workload.sql ran inside a function, "
            f"procedure or trigger: {only} only there, and {len(nested) - only} "
            "also as statements of their own. The nested_calls value on each "
            "neki:metrics line counts those calls."
        )
    if merged.get("toplevel_known") is False:
        caveats.append(
            "This server's pg_stat_statements has no toplevel column, which "
            "arrived in PostgreSQL 14. So workload.sql cannot show which "
            "statements ran inside a function, procedure or trigger, and its "
            "neki:metrics lines carry no nested_calls. With "
            "pg_stat_statements.track set to 'all', those statements look like "
            "statements your application sent."
        )

    read = schema_read_caveat(schema_read)
    if read:
        caveats.append(read)
    caveats.extend(schema_change_caveats(merged))

    if parse.get("available") is False:
        caveats.append(
            "The schema file was not re-parsed before being written, because the "
            "optional SQL parser (pglast) is not installed. Run ./setup.sh "
            "again and answer yes to workload capture, then run finalize "
            "again to check the file."
        )
    elif parse.get("failures"):
        caveats.append(
            f"{len(parse['failures'])} schema statement(s) could not be read "
            "back and were left out, so schema.sql is incomplete."
        )

    if cardinality.get("never_analyzed"):
        caveats.append(
            f"{len(cardinality['never_analyzed'])} table(s) have never been "
            "analyzed by PostgreSQL, so their row count is reported as 0 even "
            "if they hold data, and they carry no column statistics. Run "
            "ANALYZE on them and capture again for an accurate size."
        )

    if not burst_summary.get("taken"):
        caveats.append(
            "PostgreSQL records statements, not transactions, so this capture "
            "cannot show which tables your application writes together in one "
            "transaction. Two tables written together usually belong on the "
            "same shard, so tell your migration engineer about the write paths "
            "that matter most to you. Set 'capture_log: true' to close this gap."
        )
    elif burst_summary.get("degraded_bursts"):
        caveats.append(
            f"{burst_summary['degraded_bursts']} of {burst_summary['bursts']} "
            "burst(s) in burst.csv did not fully read the server's log, so "
            "part of the window they cover may show no transaction shapes. "
            "Check their warnings before treating the coverage as complete."
        )

    if burst_summary.get("taken") and burst_summary.get("sample_rates"):
        caveats.append(
            "burst.csv holds a sample of your transactions, at a "
            f"log_transaction_sample_rate of {_rates(burst_summary['sample_rates'])}. "
            "Each sampled transaction is whole, but a transaction that runs "
            "rarely may be missing from it. coverage.json gives, for each "
            "statement the log missed, how likely the sample was to miss it. "
            "That figure is a lower bound: calls that share a transaction are "
            "missed together."
        )

    if outside_window:
        caveats.append(
            f"{label('burst_outside_window')}: {len(outside_window)} query log "
            "window(s) were stored but fall outside this bundle's snapshot "
            "window, so they were left out of burst.csv rather than mixed into "
            "a window they do not describe. Export a log covering the time the "
            "snapshots span, or finalize a session that spans it."
        )

    if burst_summary.get("undated"):
        caveats.append(
            f"{burst_summary['undated']} burst(s) carry timestamps this tool "
            "could not resolve to a real instant, usually an imported log "
            "whose server did not write UTC. They were kept in burst.csv "
            "rather than dropped, but whether they fall inside this bundle's "
            "snapshot window is unverified. Log in UTC for the capture window."
        )

    for burst in unreadable_bursts or []:
        caveats.append(
            f"A stored burst at {burst.get('path')} could not be read and was "
            f"left out of burst.csv: {burst.get('error')}. It is not a window "
            "problem; the file itself is unreadable."
        )

    return caveats


def _and_list(items: Sequence[str]) -> str:
    """ "a", "a and b", or "a, b and c"."""
    if len(items) <= 2:
        return " and ".join(items)
    return ", ".join(items[:-1]) + " and " + items[-1]


def _rates(rates: Sequence[float]) -> str:
    return " and ".join(f"{rate:g}" for rate in rates)


def _empty_column_stats(merged: Dict[str, Any]) -> Optional[str]:
    """A caveat when no table in the capture has column statistics, or None.

    An empty column_stats.json looks the same whatever the cause, so the caveat
    names the cause that the capture can see. The analyze timestamps come from
    pg_stat_user_tables, which pg_monitor can read. pg_stats shows a column only
    to a role that may SELECT it, so the two sources can disagree.
    """
    tables = list((merged.get("tables") or {}).values())
    if not tables or merged.get("columns"):
        return None
    effect = (
        "column_stats.json is empty, and plantest_counts.json holds no NDV or "
        "null fraction for any column."
    )
    if merged.get("pg_stats_read") is False:
        return (
            f"{effect} No snapshot could read pg_stats "
            f"({label('column_stats_read_failed')})."
        )
    analyzed = [t for t in tables if t.get("last_analyze") or t.get("last_autoanalyze")]
    # ANALYZE records no statistics for an empty table.
    with_rows = sum(1 for t in analyzed if (t.get("estimated_rows") or 0) > 0)
    seen = f"pg_stats showed no row for any of the {len(tables)} table(s)."
    if with_rows:
        return (
            f"{effect} {seen} {with_rows} of those tables hold rows and record "
            "an ANALYZE, so PostgreSQL holds statistics for them. pg_stats "
            "hides a column from a role that may not SELECT the column, and "
            "from a role that row-level security applies to. See 'Grant the "
            "capture role each column' in the workload capture guide."
        )
    # No table both holds rows and records an ANALYZE. Name each group, so a
    # capture with some of each gets advice for both.
    causes = []
    never = len(tables) - len(analyzed)
    if never:
        causes.append(
            f"{never} table(s) record no ANALYZE, and PostgreSQL fills pg_stats "
            "only when ANALYZE runs. Run ANALYZE, then run 'collect' again "
            "before 'finalize'. pg_stats also hides a column from a role that "
            "may not SELECT the column."
        )
    if analyzed:
        causes.append(
            f"{len(analyzed)} table(s) record an ANALYZE but hold no rows, and "
            "ANALYZE records no statistics for an empty table."
        )
    return f"{effect} {seen} {' '.join(causes)}"


def schema_read_caveat(schema_read: Optional[Dict[str, Any]]) -> Optional[str]:
    """A caveat when schema.sql is the schema that init read, or None.

    A schema that finalize read again gets no caveat. It holds the columns and
    tables added during the window, and the README says when finalize read it.
    A stored copy that matches the last snapshot's fingerprint gets none
    either: the README says that the last snapshot saw the same schema.
    """
    if not schema_read or schema_read.get("read") != "init":
        return None
    if schema_read.get("unchanged_through"):
        return None
    before = schema_read.get("before")
    when = f", before the first snapshot at {before}" if before else ""
    # The reason stays in the operator's log. A connection error names the
    # host, and this README leaves the organization.
    return (
        f"schema.sql is the schema that init read{when}. finalize could not "
        "read it again, so a migration during the window is not in schema.sql. "
        "Run finalize again where it can connect to the database."
    )


# A capture with a schema that changes every hour lists the first changes only.
SCHEMA_CHANGES_LISTED = 10


def _schema_change_count(merged: Dict[str, Any]) -> Optional[int]:
    """How often the schema changed, or None when no snapshot can say."""
    if "schema_changes" not in merged:
        return None
    usable = (merged.get("coverage") or {}).get("snapshots_usable") or 0
    if (merged.get("schema_fingerprints_missing") or 0) >= usable:
        return None
    return len(merged.get("schema_changes") or [])


def schema_change_caveats(merged: Dict[str, Any]) -> List[str]:
    """Caveats for a schema that changed during the window, and for snapshots
    with no schema fingerprint."""
    if "schema_changes" not in merged:
        return []
    caveats = []
    changes = merged.get("schema_changes") or []
    if changes:
        spans = "; ".join(
            f"between {change['start']} and {change['end']}"
            for change in changes[:SCHEMA_CHANGES_LISTED]
        )
        more = len(changes) - SCHEMA_CHANGES_LISTED
        if more > 0:
            spans += f"; and {more} more"
        caveats.append(
            f"The schema changed {len(changes)} time(s) during the window: "
            f"{spans}. schema.sql holds one version of the schema. A statement "
            "that ran under another version can name a column or a table that "
            "schema.sql does not hold."
        )
    usable = (merged.get("coverage") or {}).get("snapshots_usable") or 0
    missing = merged.get("schema_fingerprints_missing") or 0
    if not missing:
        return caveats
    failed = merged.get("schema_fingerprints_failed") or 0
    causes = []
    if missing - failed:
        causes.append(f"{missing - failed} from an earlier version of this tool")
    if failed:
        causes.append(
            f"{failed} where the read failed ({label('schema_fingerprint_failed')})"
        )
    because = " and ".join(causes)
    if missing >= usable:
        caveats.append(
            f"No snapshot holds a schema fingerprint: {because}. So this bundle "
            "cannot say whether the schema changed during the window."
        )
    else:
        caveats.append(
            f"{missing} of {usable} snapshot(s) hold no schema fingerprint: "
            f"{because}. A schema change next to one of them is dated less "
            "exactly, or not seen."
        )
    return caveats


def _render_readme(summary: Dict[str, Any], out_dir: Path) -> str:
    covered = summary.get("covered_seconds")
    window = (
        f"{covered / 60:,.0f} minutes of traffic" if covered else "an unmeasured period"
    )
    caveats = summary.get("caveats") or []
    statements = summary["statements"]
    schema = summary["schema"]
    burst = summary.get("burst") or {}
    burst_taken = bool(burst.get("taken"))
    not_data = (
        statements["excluded_from_workload_sql"]
        - statements["excluded_not_this_application"]
        - statements.get("excluded_outside_schemas", 0)
    )
    scope = summary.get("schemas")
    scope_rows = "| Schemas captured | every non-system schema |\n"
    if scope:
        scope_rows = (
            f"| Schemas captured | {', '.join(f'`{s}`' for s in scope)} |\n"
            "| Left out, because they name only tables in other schemas | "
            f"{statements.get('excluded_outside_schemas', 0)} |\n"
        )

    read = schema.get("read") or {}
    same = read.get("unchanged_through")
    same_note = ""
    if same and same != read.get("at"):
        same_note = f". The last snapshot, at {same}, saw the same schema"
    schema_row = ""
    if read.get("read") == "finalize":
        schema_row = f"| Schema read | by finalize, at {read.get('at')} |\n"
    elif read.get("read") == "collect":
        schema_row = f"| Schema read | by collect, at {read.get('at')}{same_note} |\n"
    elif read.get("read") == "init":
        schema_row = (
            f"| Schema read | by init, before the first snapshot{same_note} |\n"
        )
    if schema.get("changes") is not None:
        schema_row += f"| Schema changes during the window | {schema['changes']} |\n"

    distributions = summary.get("distributions") or {}
    distributions_files = ""
    if distributions.get("taken"):
        distributions_files = (
            "| `distributions.json` | the most common values of each declared "
            "column and how often each occurs, "
            f"**{'hashed' if distributions['values_hashed'] else 'verbatim'}** |\n"
        )
    burst_files = ""
    if burst_taken:
        logged = "every statement the server logged while it ran"
        if burst.get("sample_rates"):
            logged = (
                "a sample of the server's transactions, each one whole, at a "
                f"log_transaction_sample_rate of {_rates(burst['sample_rates'])}"
            )
        burst_files = (
            f"| `burst.csv` | the query-log burst: {logged}, **with the literal "
            "values still in it** |\n"
            "| `coverage.json` | how much of the workload the burst saw, and "
            "whether it landed on ordinary traffic |\n"
        )

    stats_privacy = ""
    if summary.get("column_stats_hashed"):
        stats_privacy = f"""**`column_stats.json` holds hashes of values from your data.**
For {summary['column_stats_hashed']} column(s) with a list of common values in PostgreSQL's statistics, it holds up to {MCF_KEPT} of the most common values, each as a SHA-256 hash with no salt, and how often each occurs.
A hash hides a value that nobody can guess, such as a UUID. It does not hide a
value that is easy to guess, such as a status name or a small number: anyone
with this file can hash each candidate and compare. Treat those hashes as the
values. A column whose name suggests a secret, such as `api_key` or a name with
`token` in it, has no hashes.

"""
    dist_privacy = ""
    if distributions.get("taken"):
        listed = "".join(f"- `{name}`\n" for name in distributions["column_names"])
        if distributions["values_hashed"]:
            form = (
                "Each value is a SHA-256 hash with no salt. A hash hides a value "
                "that nobody can guess, such as a UUID. It does not hide a value "
                "that is easy to guess, such as a status name or a small number: "
                "anyone with this file can hash each candidate and compare. "
                "Treat those hashes as the values."
            )
        else:
            form = (
                "The values are VERBATIM, as PostgreSQL recorded them. Treat "
                "`distributions.json` the way you would treat a database log."
            )
        dist_privacy = f"""**`distributions.json` holds values from your data.** It holds
the most common values of each column below, and how often each value occurs,
from the statistics PostgreSQL keeps for its query planner. {form}

{listed}
"""
    value_files = [
        name
        for name, taken in (
            ("`burst.csv`", burst_taken),
            ("`column_stats.json`", summary.get("column_stats_hashed")),
            ("`distributions.json`", distributions.get("taken")),
        )
        if taken
    ]
    no_rows = "It contains no rows from your data."
    if value_files:
        no_rows = (
            f"Apart from {_and_list(value_files)}, it contains no values "
            "from your data."
        )
    if burst_taken:
        privacy = f"""## What is in here, and what is not

The queries in `workload.sql` keep their structure and lose their values. A
query your application ran as:

    SELECT * FROM orders WHERE customer_email = 'ada@example.com'

is recorded there as:

    SELECT * FROM orders WHERE customer_email = $1

**`burst.csv` is the exception, and it holds real data.** Its `query` and
`parameters` columns keep the literal text your application sent, exactly as
the server logged it. This capture recorded {burst.get('with_values', 0)}
statement(s) carrying values. Before this archive leaves your organization,
read `burst.csv` and treat it the way you would treat a database log.

{stats_privacy}{dist_privacy}No table of yours was read to produce this bundle. {no_rows} Every file
is readable only by you (mode `0600`), and this directory carries a
`.gitignore` so it cannot be committed to a repository by accident. Delete
it once the sharding scheme is planned.
"""
    else:
        privacy = f"""## What is in here, and what is not

The queries in `workload.sql` keep their structure and lose their values. A
query your application ran as:

    SELECT * FROM orders WHERE customer_email = 'ada@example.com'

is recorded as:

    SELECT * FROM orders WHERE customer_email = $1

The structure is what a sharding scheme is designed from, so the values in your
queries were removed before anything was written here.

{stats_privacy}{dist_privacy}No table of yours was read to produce this bundle. {no_rows}

Every file is readable only by you (mode `0600`), and this directory carries a
`.gitignore` so it cannot be committed to a repository by accident. Delete it
once the sharding scheme is planned.
"""

    return f"""# Workload bundle {summary['capture_id']}

Captured by ps-discovery {summary['discovery_version']} on
{summary['generated_at']}, covering {window}.

`{summary['capture_id']}` is this capture's id. It names this directory and
appears inside each file, so a file that gets separated from the rest can still
be traced back to the capture it came from.

## What was collected

| | |
| --- | --- |
| Queries kept, to plan the sharding scheme from | {statements['in_workload_sql']} |
| Statements seen in total | {statements['collected']} |
| Left out, because they read and write no data | {not_data} |
| Left out, because they are not your application's | {statements['excluded_not_this_application']} |
{scope_rows}| Tables described | {schema['tables']} |
{schema_row}| Views described | {schema['views']} |
| Tables with a row count | {summary['cardinality']['table_count']} |

Every query that ran during the window and touches one of your tables is here,
however rarely it ran. A statement found in existing PostgreSQL statistics but
that did not run during the capture window is excluded. Nothing is ranked,
dropped for being small, or sampled.

## Worth knowing about these numbers

{chr(10).join(f"- {c}" for c in caveats) if caveats else "Nothing to note."}

## Files

| File | What it is |
| --- | --- |
| `workload.sql` | the queries, each with how often it ran and how long it took |
| `schema.sql` | your tables, indexes and views, as `CREATE` statements |
| `plantest_counts.json` | how many rows each table holds, plus NDV and null fraction for the indexed and constrained columns the capture role may `SELECT` |
| `plantest_counts-card.json` | the same content, under a second name the planning tools look for |
| `manifest.json` | when this capture ran, over which intervals, and how the query log covered them |
| `column_stats.json` | how evenly the values in each column are spread, and, where PostgreSQL keeps them, the most common values as hashes |
| `table_activity.json` | how much each table was written and read, and which indexes were used |
{burst_files}{distributions_files}
## Sending it

Compress this directory into one archive and send the archive to your
PlanetScale migration engineer.

    tar -czf {out_dir.name}.tar.gz {out_dir.name}

Send the whole archive rather than individual files.

{privacy}"""


def _write_text(path: Path, text: str) -> None:
    """Write via temp file and rename, owner-only from the moment it exists."""
    tmp = path.with_name(f".{path.name}.tmp-{os.getpid()}")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
    except Exception:
        tmp.unlink(missing_ok=True)
        raise
    os.replace(tmp, path)


def _write_json(path: Path, payload: Any) -> None:
    _write_text(path, json.dumps(payload, indent=2, default=str) + "\n")


def _num(value) -> str:
    """A count, in full. ``:g`` gave 6 significant digits and switched to
    scientific notation at 1e6, so every hot statement in a multi-day capture
    was written as ``calls=3e+06``."""
    return "0" if value is None else f"{value:.0f}"


def _ms(value) -> str:
    """A duration in milliseconds, which is a float and keeps its decimals."""
    return "0" if value is None else f"{value:.3f}"
