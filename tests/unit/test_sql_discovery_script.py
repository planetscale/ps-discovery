"""The standalone SQL script, sql_discovery/planetscale_discovery.sql.

CI runs no PostgreSQL server, so these tests read the script's text and
assert the literal SQL that gives each behavior, per section of the report.
TestParse parses each statement with pglast, which the test image installs
with the all extra. Nothing here checks what psql does with a meta-command
beyond the variables it defines and reads, or which columns a live server
has: the script was run live for that.
"""

import re
from pathlib import Path
from typing import Dict, List, Tuple

import pytest

SCRIPT = (
    Path(__file__).resolve().parents[2] / "sql_discovery" / "planetscale_discovery.sql"
)

TITLE = re.compile(r"^\\qecho '--- (.+) ---'$")

TOP_QUERIES = "Top Queries by Total Time (if extension available)"


def _lines() -> List[str]:
    return [line.strip() for line in SCRIPT.read_text(encoding="utf-8").splitlines()]


def _sql(line: str) -> str:
    """The SQL on a line, without a psql command or a comment."""
    if line.startswith("\\"):
        return ""
    return line.split("--", 1)[0].strip()


def _sections() -> Dict[str, str]:
    """Each report title, mapped to the SQL that runs under it."""
    sections: Dict[str, List[str]] = {}
    title = None
    for line in _lines():
        match = TITLE.match(line)
        if match:
            title = match.group(1)
            sections[title] = []
        elif title is not None:
            sections[title].append(_sql(line))
    return {t: " ".join(" ".join(parts).split()) for t, parts in sections.items()}


Branches = Tuple[Tuple[str, bool], ...]


def _branches() -> List[Tuple[Branches, str]]:
    """Each SQL line, with the psql \\if conditions and branches it runs under.

    A branch is True under \\if and False under \\else.
    """
    stack: List[Tuple[str, bool]] = []
    lines = []
    for line in _lines():
        if line.startswith("\\if "):
            stack.append((line.split(None, 1)[1], True))
        elif line == "\\else":
            stack[-1] = (stack[-1][0], False)
        elif line == "\\endif":
            stack.pop()
        elif _sql(line):
            lines.append((tuple(stack), _sql(line)))
    return lines


def _sql_under(condition: str, branch: bool) -> str:
    return " ".join(sql for under, sql in _branches() if (condition, branch) in under)


def _statements() -> List[Tuple[str, bool]]:
    """Each SQL statement, and whether \\gset ends it rather than a semicolon."""
    statements, current = [], []
    for line in _lines():
        if line.startswith("\\"):
            if current and line == "\\gset":
                statements.append((" ".join(current), True))
                current = []
            continue
        sql = _sql(line)
        if sql:
            current.append(sql)
            if sql.endswith(";"):
                statements.append((" ".join(current), False))
                current = []
    assert not current, current
    return statements


# A psql variable read, as in \\if :name or FROM :name.x, and not a :: cast.
VARIABLE = re.compile(r"(?<![:\w]):([A-Za-z_]\w*)")


class TestSessionSettings:
    @pytest.mark.parametrize(
        "setting",
        [
            # pg_temp last: left out, PostgreSQL searches it before pg_catalog
            # for tables, views and types.
            "SET search_path = pg_catalog, pg_temp;",
            "SET default_transaction_read_only = on;",
            "SET statement_timeout = '5min';",
            "SET lock_timeout = '5s';",
        ],
        ids=["search_path", "read_only", "statement_timeout", "lock_timeout"],
    )
    def test_setting_is_made_before_the_first_query_and_stops_on_failure(self, setting):
        """Catches a setting dropped, changed, moved after a query or allowed
        to fail without stopping the script."""
        lines = _lines()
        assert "\\set ON_ERROR_STOP on" in lines
        assert "\\set ON_ERROR_STOP off" in lines
        after_stop_on = lines.index("\\set ON_ERROR_STOP on") + 1
        stop_off = lines.index("\\set ON_ERROR_STOP off")
        first_query = next(
            i for i, line in enumerate(lines) if line.upper().startswith("SELECT")
        )

        assert setting in lines[after_stop_on:stop_off]
        assert stop_off < first_query


# Each section that lists objects by schema, and the schema column it filters.
TEMP_FILTERED = [
    ("Schema Inventory", "n.nspname"),
    ("Table Summary by Schema", "n.nspname"),
    ("Table Inventory (Top 500 by size)", "n.nspname"),
    ("Column Details for User Tables (Top 500 by size)", "n.nspname"),
    ("Column Details for User Tables (Top 500 by size)", "n2.nspname"),
    ("Index Inventory", "n.nspname"),
    ("Index Usage Statistics", "schemaname"),
    ("Potentially Unused Indexes (0 scans)", "schemaname"),
    ("Constraint Summary", "n.nspname"),
    ("Foreign Key Relationships", "n.nspname"),
    ("Function/Procedure Inventory", "n.nspname"),
    ("Trigger Inventory", "n.nspname"),
    ("View Inventory", "n.nspname"),
    ("Sequence Inventory", "schemaname"),
    ("Custom Data Types (Enums)", "n.nspname"),
    ("Custom Data Types (Composite)", "n.nspname"),
    ("Tables with JSON/JSONB Columns", "n.nspname"),
    ("Tables with Array Columns", "n.nspname"),
    ("Foreign Tables", "n.nspname"),
    ("Partitioned Tables (PostgreSQL 10+)", "n.nspname"),
    ("Partition Details", "parent_ns.nspname"),
    ("Partition Details", "child_ns.nspname"),
    ("Table Access Statistics (Top 50)", "schemaname"),
    ("Row Level Security Policies", "schemaname"),
]

# Sections that name a schema and keep the temporary ones on purpose.
TEMP_KEPT = {
    "Temp Namespace Counts",  # counts them
    "Installed Extensions",  # an extension belongs to the database
    TOP_QUERIES,  # reads the schema of pg_stat_statements, lists no schema
}


class TestTemporarySchemas:
    @pytest.mark.parametrize(
        "title, column", TEMP_FILTERED, ids=[f"{t}-{c}" for t, c in TEMP_FILTERED]
    )
    def test_section_leaves_out_temporary_schemas(self, title, column):
        """Catches a section that lists another session's temporary objects:
        tables, their toast indexes, views, functions or types."""
        sql = _sections()[title]

        for pattern in ("pg_temp_%", "pg_toast_temp_%"):
            # The lookbehind keeps n.nspname from matching f_n.nspname.
            fragment = rf"(?<![\w.]){re.escape(column)} NOT LIKE '{pattern}'"
            assert re.search(fragment, sql), f"{column} NOT LIKE '{pattern}': {sql}"

    def test_every_section_that_names_a_schema_is_checked(self):
        """Catches a new section that lists objects by schema with no
        temporary schema filter and no entry above."""
        checked = {title for title, _ in TEMP_FILTERED} | TEMP_KEPT
        naming = {
            title
            for title, sql in _sections().items()
            if re.search(r"\b(nspname|schemaname)\b", sql)
        }

        assert naming - checked == set()


class TestStatementText:
    @pytest.mark.parametrize("title", sorted(_sections()))
    def test_section_reads_no_statement_text(self, title):
        """Catches pg_stat_activity.query or pg_stat_statements.query in the
        report. pg_stat_activity never normalizes the text, and
        pg_stat_statements keeps a utility statement such as CREATE ROLE ...
        PASSWORD verbatim. The script cannot call redact_sql()."""
        sql = _sections()[title]

        assert not re.search(r"\bquery\b", sql, re.IGNORECASE), sql


class TestPgStatStatements:
    def test_view_is_read_from_the_extension_schema_only_when_installed(self):
        """Catches a bare pg_stat_statements, which a view planted in a
        schema on the search path could answer, or a read of a missing one."""
        reads = [
            (under, sql)
            for under, sql in _branches()
            if re.search(r"\bFROM\s+\S*pg_stat_statements\b", sql)
        ]

        assert len(reads) == 2
        for under, sql in reads:
            assert sql == "FROM :pgss_schema.pg_stat_statements"
            assert (":pgss_present", True) in under

    def test_exec_time_columns_are_read_only_when_the_view_has_them(self):
        """Catches total_exec_time read from a view that names it total_time.
        The extension before 1.8 (PostgreSQL 12 and earlier, or a server
        upgraded without ALTER EXTENSION ... UPDATE) has only total_time and
        mean_time, so the query fails."""
        uses = [
            (under, sql)
            for under, sql in _branches()
            if re.search(r"(?<!')\b(total|mean)_exec_time\b(?!')", sql)
        ]

        assert uses
        for under, sql in uses:
            assert (":pgss_exec_time", True) in under, sql

    def test_exec_time_columns_are_read_when_the_view_has_them(self):
        """Catches the PostgreSQL 13 and later branch reading total_time or
        mean_time, which fails there and leaves the section empty."""
        sql = _sql_under(":pgss_exec_time", True)

        assert "ROUND(total_exec_time::numeric, 2) AS total_time_ms," in sql
        assert "ROUND(mean_exec_time::numeric, 2) AS mean_time_ms," in sql
        assert (
            "FROM :pgss_schema.pg_stat_statements ORDER BY total_exec_time DESC" in sql
        )
        assert not re.search(r"\b(total|mean)_time\b", sql), sql

    def test_the_detection_defines_the_variables_it_branches_on(self):
        """Catches the detection query's \\gset removed or an alias renamed:
        psql then reads :pgss_present as text, and the report says the
        extension is missing on a server that has it."""
        detections = [
            sql for sql, gset in _statements() if gset and "pgss_present" in sql
        ]
        assert len(detections) == 1, detections
        detection = detections[0]

        for name in ("pgss_present", "pgss_schema", "pgss_exec_time"):
            assert re.search(rf"\bAS {name}\b", detection), name

    def test_every_variable_read_is_defined_first(self):
        """Catches a psql variable read before, or without, the \\gset or
        \\set that defines it."""
        defined, pending = set(), []
        for line in _lines():
            if line.startswith("\\"):
                reads = VARIABLE.findall(line)
            else:
                reads = VARIABLE.findall(_sql(line))
            assert set(reads) <= defined, (line, set(reads) - defined)
            if line.startswith("\\set "):
                defined.add(line.split()[1])
            elif line == "\\gset":
                defined.update(re.findall(r"\bAS (\w+)\b", " ".join(pending)))
            if not line.startswith("\\") and _sql(line):
                pending.append(_sql(line))
                if _sql(line).endswith(";"):
                    pending = []
            elif line == "\\gset":
                pending = []

    def test_older_time_columns_are_read_when_the_view_lacks_exec_time(self):
        """Catches the query for an extension before 1.8 left out."""
        sql = _sql_under(":pgss_exec_time", False)

        assert "ROUND(total_time::numeric, 2) AS total_time_ms," in sql
        assert "ROUND(mean_time::numeric, 2) AS mean_time_ms," in sql
        assert "FROM :pgss_schema.pg_stat_statements ORDER BY total_time DESC" in sql

    def test_exec_time_flag_is_read_from_the_installed_view(self):
        """Catches the flag taken from the server version, which is wrong for
        an extension not updated after an upgrade, or from a constant."""
        sql = _sections()[TOP_QUERIES]
        detection = (
            "EXISTS (SELECT 1 FROM pg_extension e"
            " JOIN pg_class c ON c.relnamespace = e.extnamespace"
            " AND c.relname = 'pg_stat_statements'"
            " JOIN pg_attribute a ON a.attrelid = c.oid"
            " WHERE e.extname = 'pg_stat_statements'"
            " AND a.attname = 'total_exec_time'"
            " AND NOT a.attisdropped) AS pgss_exec_time"
        )

        assert detection in sql


class TestParse:
    @pytest.mark.parametrize(
        "sql", [sql for sql, _ in _statements()], ids=lambda sql: sql[:60]
    )
    def test_statement_parses(self, sql):
        """Catches a syntax error, such as a dropped comma, which fails one
        section on a live server while every text assertion passes."""
        parser = pytest.importorskip("pglast.parser")
        statement = VARIABLE.sub(
            lambda m: "public" if m.group(1) == "pgss_schema" else "x", sql
        )

        parser.parse_sql(statement)
