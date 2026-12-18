"""The query performance report reads both names of the timing columns.

pg_stat_statements 1.8 (PostgreSQL 13) renamed total_time to total_exec_time,
and the same for mean, min, max and stddev. A server upgraded to 13 keeps the
old names until ALTER EXTENSION pg_stat_statements UPDATE, so the names are
read from the view, not from the server version.
"""

import json
import re
import sqlite3

from planetscale_discovery.database.analyzers.performance_analyzer import (
    PerformanceAnalyzer,
)
from tests.fixtures.database_responses import FakeConnection

SHARED = [
    "userid",
    "dbid",
    "queryid",
    "query",
    "calls",
    "rows",
    "shared_blks_hit",
    "shared_blks_read",
    "shared_blks_dirtied",
    "shared_blks_written",
    "local_blks_hit",
    "local_blks_read",
    "local_blks_dirtied",
    "local_blks_written",
    "temp_blks_read",
    "temp_blks_written",
    "blk_read_time",
    "blk_write_time",
]

# A distinct value for each column, so a column read under the wrong key shows.
PRE_13_TIMES = {
    "total_time": 5000.0,
    "mean_time": 5.0,
    "min_time": 0.1,
    "max_time": 50.0,
    "stddev_time": 3.2,
}
FROM_13_TIMES = {
    "total_exec_time": 5000.0,
    "mean_exec_time": 5.0,
    "min_exec_time": 0.1,
    "max_exec_time": 50.0,
    "stddev_exec_time": 3.2,
}
FROM_13_PLAN = [
    "plans",
    "total_plan_time",
    "min_plan_time",
    "max_plan_time",
    "mean_plan_time",
    "stddev_plan_time",
]

EXPECTED_ALL = {
    "total_exec_time": 5000.0,
    "mean_exec_time": 5.0,
    "min_exec_time": 0.1,
    "max_exec_time": 50.0,
    "stddev_exec_time": 3.2,
}
EXPECTED_TOTAL_AND_MEAN = {"total_exec_time": 5000.0, "mean_exec_time": 5.0}
EXPECTED_TOTAL = {"total_exec_time": 5000.0}

TIMING = re.compile(r"\b(?:total|mean|min|max|stddev)_(?:exec_)?time\b")


def view(times):
    """Answers like a pg_stat_statements view with these timing columns.

    A column the view lacks fails as on the server, unless the statement
    defines it as an output name, which ORDER BY may name. The one row holds
    each selected column under its output name, with the view's value.
    """

    def answer(sql, params):
        aliases = set(re.findall(r"\bAS (\w+)", sql))
        for name in TIMING.findall(re.sub(r"\bAS \w+", "", sql)):
            if name not in times and name not in aliases:
                raise Exception(f'column "{name}" does not exist')
        start, end = sql.index("SELECT"), sql.index("FROM")
        select_list = sql[start:end]
        row = {"queryid": 7, "query": "SELECT 1", "calls": 10, "rows": 10}
        for column, alias in re.findall(r"\b(\w+)(?:\s+AS\s+(\w+))?", select_list):
            if column in times:
                row[alias or column] = times[column]
        return [row]

    return answer


def catalog(extension_schema, relations):
    """Answers the extension lookup from a catalog, as the server would.

    relations maps (schema, relation name) to the relation's columns. The
    extension lives in extension_schema. The statement runs on SQLite against
    these catalog rows, so the row holds the output names the statement gives
    and the columns its own predicates pick. A statement that projects no
    "columns" gets a row without that key.
    """
    db = sqlite3.connect(":memory:")
    db.executescript("""
        CREATE TABLE pg_namespace (oid INTEGER, nspname TEXT);
        CREATE TABLE pg_extension (extname TEXT, extversion TEXT,
                                   extnamespace INTEGER);
        CREATE TABLE pg_class (oid INTEGER, relname TEXT, relnamespace INTEGER);
        CREATE TABLE pg_attribute (attrelid INTEGER, attname TEXT);
        """)
    schemas = sorted({extension_schema} | {schema for schema, _ in relations})
    namespace = {name: 2200 + n for n, name in enumerate(schemas)}
    db.executemany(
        "INSERT INTO pg_namespace (nspname, oid) VALUES (?, ?)", namespace.items()
    )
    db.execute(
        "INSERT INTO pg_extension VALUES ('pg_stat_statements', '1.7', ?)",
        (namespace[extension_schema],),
    )
    for oid, ((schema, name), columns) in enumerate(relations.items(), 16384):
        db.execute(
            "INSERT INTO pg_class VALUES (?, ?, ?)", (oid, name, namespace[schema])
        )
        db.executemany(
            "INSERT INTO pg_attribute VALUES (?, ?)", [(oid, c) for c in columns]
        )

    def answer(sql, params):
        # The two PostgreSQL forms the lookup uses, in SQLite's terms.
        lookup = re.sub(
            r"ARRAY\(SELECT (.+?) FROM", r"(SELECT json_group_array(\1) FROM", sql
        ).replace("::text", "")
        cursor = db.execute(lookup)
        names = [d[0] for d in cursor.description]
        return [
            {
                name: json.loads(value) if str(value).startswith("[") else value
                for name, value in zip(names, values)
            }
            for values in cursor.fetchall()
        ]

    return ("pg_extension", answer)


def extension(columns):
    """The extension in public, with one view of these columns."""
    return catalog("public", {("public", "pg_stat_statements"): columns})


def run(extension_handler, times):
    connection = FakeConnection(
        [extension_handler, ("pg_stat_statements", view(times))]
    )
    return PerformanceAnalyzer(connection)._get_query_performance(), connection


def timings(result, key, names):
    return [{name: row.get(name) for name in names} for row in result.get(key, [])]


def assert_every_report_has_the_times(result):
    assert result.get("error") is None, result.get("error")
    assert timings(result, "top_queries_by_total_time", EXPECTED_ALL) == [EXPECTED_ALL]
    assert timings(result, "top_queries_by_calls", EXPECTED_TOTAL_AND_MEAN) == [
        EXPECTED_TOTAL_AND_MEAN
    ]
    assert timings(result, "slowest_queries_by_mean_time", EXPECTED_ALL) == [
        EXPECTED_ALL
    ]
    assert timings(result, "highest_io_queries", EXPECTED_TOTAL) == [EXPECTED_TOTAL]


class TestTimingColumnNames:
    def test_a_view_with_the_names_before_13_is_read(self):
        """Catches the PostgreSQL 13 names read from a view that has the old
        ones, which fails the whole query performance report."""
        result, _ = run(extension(SHARED + list(PRE_13_TIMES)), PRE_13_TIMES)

        assert_every_report_has_the_times(result)

    def test_a_view_with_the_names_from_13_is_read(self):
        """Catches the old names read from a view that has the new ones."""
        columns = SHARED + FROM_13_PLAN + list(FROM_13_TIMES)
        result, _ = run(extension(columns), FROM_13_TIMES)

        assert_every_report_has_the_times(result)

    def test_a_view_that_reports_no_timing_column_is_read_with_the_13_names(
        self,
    ):
        """Catches a NULL or an old name in place of a column the catalog
        did not report, which reports no times or fails the read."""
        result, _ = run(extension(SHARED), FROM_13_TIMES)

        assert_every_report_has_the_times(result)

    def test_a_tuple_row_carries_the_columns(self):
        """Catches the columns dropped when the cursor returns tuples."""
        row = ("1.7", "public", SHARED + list(PRE_13_TIMES))
        handler = ("pg_extension", lambda sql, params: [row])
        result, _ = run(handler, PRE_13_TIMES)

        assert_every_report_has_the_times(result)

    def test_the_columns_are_read_from_the_extension_schema(self):
        """Catches the columns read from a relation named pg_stat_statements
        in another schema, such as a table in public that holds the 13 names
        when the extension lives in extensions with the old ones."""
        handler = catalog(
            "extensions",
            {
                ("extensions", "pg_stat_statements"): SHARED + list(PRE_13_TIMES),
                ("public", "pg_stat_statements"): SHARED + list(FROM_13_TIMES),
            },
        )
        result, _ = run(handler, PRE_13_TIMES)

        assert_every_report_has_the_times(result)

    def test_the_columns_are_read_from_the_pg_stat_statements_view_only(self):
        """Catches the columns read from every relation in the extension's
        schema, such as a pg_stat_monitor view with the 13 names beside a
        pg_stat_statements 1.7 view."""
        handler = catalog(
            "public",
            {
                ("public", "pg_stat_statements"): SHARED + list(PRE_13_TIMES),
                ("public", "pg_stat_monitor"): SHARED + list(FROM_13_TIMES),
            },
        )
        result, _ = run(handler, PRE_13_TIMES)

        assert_every_report_has_the_times(result)
