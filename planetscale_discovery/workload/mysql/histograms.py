"""The distribution tier on MySQL: the histograms of declared columns.

MySQL keeps a histogram of a column after ANALYZE TABLE ... UPDATE HISTOGRAM,
in information_schema.COLUMN_STATISTICS. The tool never runs ANALYZE, because
a histogram changes the optimizer's plans: init gives the command instead.

A histogram's buckets hold the column's values. A role that can read a
table's metadata can read every histogram on it, so the grant cannot limit
what leaves. The tool asks only for the declared columns, and keeps only
those in code.

finalize writes histograms.tsv in the shape the planner reads: one line per
column, schema.table.column, a tab, and the HISTOGRAM JSON as MySQL gives it.
There is no header line, because the planner knows the file by its first
line. The values ship verbatim: the planner hashes them when it reads them.
"""

import json
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Sequence, Tuple

from planetscale_discovery.workload.distributions import Hit, resolve_inventory
from planetscale_discovery.workload.mysql.capture import _in, rows

SOURCE = "column_statistics"
FILE = "histograms.tsv"

# The column types whose histogram the planner reads. ENUM and SET histograms
# list ordinals, BIT ones integers, TIME ones a fixed fraction, and TIMESTAMP
# ones a time in a zone the histogram does not state, so the planner refuses
# them, and a binary family has no text form. Their values would leave for
# nothing, so init refuses them.
READABLE_TYPES = frozenset(
    {
        "tinyint",
        "smallint",
        "mediumint",
        "int",
        "integer",
        "bigint",
        "year",
        "decimal",
        "numeric",
        "float",
        "double",
        "real",
        "date",
        "datetime",
        "char",
        "varchar",
        "tinytext",
        "text",
        "mediumtext",
        "longtext",
    }
)

# Base tables only, as the schema read: MySQL keeps no histogram on a view.
COLUMNS_SQL = """
    SELECT c.table_schema AS db, c.table_name AS name, c.column_name AS col,
        c.data_type AS type
    FROM information_schema.columns c
    JOIN information_schema.tables t
        ON t.table_schema = c.table_schema AND t.table_name = c.table_name
    WHERE t.table_type = 'BASE TABLE' AND c.table_schema IN ({databases})
    ORDER BY c.table_schema, c.table_name, c.ordinal_position
"""

# information_schema names an unaliased column in capitals, so each is aliased.
HISTOGRAMS_SQL = """
    SELECT schema_name AS db, table_name AS name, column_name AS col,
        histogram AS histogram
    FROM information_schema.column_statistics
    WHERE (schema_name, table_name, column_name) IN ({columns})
"""


def inventory(connection, databases: Sequence[str]) -> List[Hit]:
    """Every column of the databases in scope, with its type."""
    if not databases:
        return []
    found = rows(connection, COLUMNS_SQL.format(databases=_in(databases)), databases)
    return [(r["db"], r["name"], r["col"], str(r["type"] or "").lower()) for r in found]


def refusal(data_type: str) -> Optional[str]:
    """Why the planner cannot read a histogram of this type, or None."""
    if data_type.lower() in READABLE_TYPES:
        return None
    return (
        f"a {data_type} column's histogram does not hold the values a query "
        "binds, so the planner cannot read it"
    )


def resolve(
    connection,
    databases: Sequence[str],
    by_column: Sequence[str],
    explicit: Sequence[Any],
) -> Tuple[List[Dict[str, str]], List[str]]:
    """The declared columns, and a problem for each that cannot be captured."""
    targets, problems = resolve_inventory(
        inventory(connection, databases), by_column, explicit
    )
    problems = [p.replace("captured schemas", "databases in scope") for p in problems]
    problems += [
        f"distributions: {name(t)}: {reason}"
        for t in targets
        if (reason := refusal(t["type"]))
    ]
    # A refused column is never read: its values would leave for nothing.
    return [t for t in targets if not refusal(t["type"])], problems


def read(connection, targets: Sequence[Dict[str, str]]) -> Dict[str, Any]:
    """The histogram of each target, and the targets that have none."""
    keys = [(t["schema"], t["table"], t["column"]) for t in targets]
    found: Dict[Tuple[str, str, str], Any] = {}
    if keys:
        placeholders = ", ".join("(%s, %s, %s)" for _ in keys)
        params = [part for key in keys for part in key]
        for row in rows(
            connection, HISTOGRAMS_SQL.format(columns=placeholders), params
        ):
            found[_folded((row["db"], row["name"], row["col"]))] = row["histogram"]
    columns, missing = [], []
    # Only the declared columns are kept, whatever the server sent. MySQL
    # compares the names without case, so they are matched the same way.
    for key in keys:
        if _folded(key) not in found:
            missing.append(dict(zip(("schema", "table", "column"), key)))
            continue
        columns.append(_column(key, found[_folded(key)]))
    return {
        "engine": "mysql",
        "source": SOURCE,
        "read_at": datetime.now(timezone.utc).isoformat(),
        "columns": columns,
        "missing": missing,
    }


def _folded(key: Tuple[str, str, str]) -> Tuple[str, ...]:
    return tuple(str(part).lower() for part in key)


def _column(key: Tuple[str, str, str], histogram: Any) -> Dict[str, Any]:
    """One histogram, kept as MySQL gives it, with the fields the README names."""
    if isinstance(histogram, (bytes, bytearray)):
        histogram = histogram.decode("utf-8")
    text = histogram if isinstance(histogram, str) else json.dumps(histogram)
    parsed = json.loads(text)
    return {
        "schema": key[0],
        "table": key[1],
        "column": key[2],
        "histogram": text,
        "histogram_type": parsed.get("histogram-type"),
        "buckets": len(parsed.get("buckets") or []),
        "sampling_rate": parsed.get("sampling-rate"),
        "last_updated": parsed.get("last-updated"),
    }


def render_tsv(doc: Dict[str, Any]) -> str:
    """histograms.tsv: one line per column, and no header."""
    return "".join(
        f"{column['schema']}.{column['table']}.{column['column']}\t"
        f"{column['histogram']}\n"
        for column in doc.get("columns") or []
    )


def analyze_commands(missing: Sequence[Dict[str, str]]) -> List[str]:
    """The ANALYZE TABLE statements that create the missing histograms.

    1024 buckets, the most MySQL allows, so a column with up to 1024 values
    gets a singleton histogram: a frequency for each value.
    """
    by_table: Dict[Tuple[str, str], List[str]] = {}
    for target in missing:
        key = (target["schema"], target["table"])
        by_table.setdefault(key, []).append(target["column"])
    return [
        f"ANALYZE TABLE {_quote(db)}.{_quote(table)} UPDATE HISTOGRAM ON "
        f"{', '.join(_quote(c) for c in columns)} WITH 1024 BUCKETS;"
        for (db, table), columns in by_table.items()
    ]


def name(target: Dict[str, str]) -> str:
    return f"{target['schema']}.{target['table']}.{target['column']}"


def _quote(identifier: str) -> str:
    return "`" + identifier.replace("`", "``") + "`"
