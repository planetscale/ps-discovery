"""
Unit tests for MySQL Schema Analyzer - new sections
(column_analysis, check_constraint_analysis, index cardinality)
"""

import pytest
from contextlib import ExitStack
from unittest.mock import MagicMock, patch

from tests.fixtures.database_responses import FakeConnection, FakeCursor
from planetscale_discovery.database.mysql_analyzers.schema_analyzer import (
    MySQLSchemaAnalyzer,
)


class TestMySQLSchemaAnalyzer:
    """Test cases for MySQLSchemaAnalyzer new analysis sections."""

    @pytest.fixture
    def mock_connection(self):
        """Create a mock MySQL connection with cursor."""
        connection = MagicMock()
        cursor = MagicMock()
        connection.cursor.return_value = cursor
        return connection, cursor

    @pytest.fixture
    def analyzer(self, mock_connection):
        connection, _ = mock_connection
        return MySQLSchemaAnalyzer(connection)

    # ---------------------------------------------------------------
    # analyze() - structure includes new keys
    # ---------------------------------------------------------------

    def test_analyze_includes_new_keys(self, analyzer):
        """analyze() result should contain column_analysis and check_constraint_analysis."""
        with (
            patch.object(analyzer, "_get_database_list", return_value=["testdb"]),
            patch.object(
                analyzer,
                "_get_table_analysis",
                return_value=[{"schema_name": "testdb"}],
            ),
            patch.object(analyzer, "_get_column_analysis", return_value=[]),
            patch.object(analyzer, "_get_index_analysis", return_value=[]),
            patch.object(analyzer, "_get_view_analysis", return_value=[]),
            patch.object(analyzer, "_get_routine_analysis", return_value=[]),
            patch.object(analyzer, "_get_trigger_analysis", return_value=[]),
            patch.object(analyzer, "_get_constraint_analysis", return_value=[]),
            patch.object(analyzer, "_get_check_constraints", return_value=[]),
            patch.object(analyzer, "_get_partition_analysis", return_value=[]),
            patch.object(analyzer, "_get_db_object_counts", return_value=[]),
            patch.object(analyzer, "_get_db_storage_engines", return_value=[]),
            patch.object(analyzer, "_get_db_index_types", return_value=[]),
            patch.object(analyzer, "_get_db_column_types", return_value=[]),
        ):
            result = analyzer.analyze()

        assert "column_analysis" in result
        assert "check_constraint_analysis" in result

    def test_analyze_per_database_includes_new_keys(self, analyzer):
        """Per-database iteration path should also include new keys."""
        with (
            patch.object(analyzer, "_get_database_list", return_value=["db1", "db2"]),
            # Only db1 in tables, and db2 provably holds tables -> iteration
            patch.object(
                analyzer, "_get_table_analysis", return_value=[{"schema_name": "db1"}]
            ),
            patch.object(analyzer, "_has_base_tables", return_value=True),
            patch.object(analyzer, "_get_column_analysis", return_value=[]),
            patch.object(analyzer, "_get_index_analysis", return_value=[]),
            patch.object(analyzer, "_get_view_analysis", return_value=[]),
            patch.object(analyzer, "_get_routine_analysis", return_value=[]),
            patch.object(analyzer, "_get_trigger_analysis", return_value=[]),
            patch.object(analyzer, "_get_constraint_analysis", return_value=[]),
            patch.object(analyzer, "_get_check_constraints", return_value=[]),
            patch.object(analyzer, "_get_partition_analysis", return_value=[]),
            patch.object(analyzer, "_get_db_object_counts", return_value=[]),
            patch.object(analyzer, "_get_db_storage_engines", return_value=[]),
            patch.object(analyzer, "_get_db_index_types", return_value=[]),
            patch.object(analyzer, "_get_db_column_types", return_value=[]),
        ):
            result = analyzer.analyze()

        assert "column_analysis" in result
        assert "check_constraint_analysis" in result

    # ---------------------------------------------------------------
    # _get_column_analysis
    # ---------------------------------------------------------------

    def test_column_analysis_returns_rows(self, analyzer, mock_connection):
        """_get_column_analysis should return column detail from execute_query."""
        expected = [
            {
                "schema_name": "mydb",
                "table_name": "users",
                "column_name": "id",
                "ordinal_position": 1,
                "data_type": "bigint",
                "column_type": "bigint unsigned",
                "is_nullable": "NO",
                "column_default": None,
                "extra": "auto_increment",
                "character_set_name": None,
                "collation_name": None,
                "column_comment": "",
                "generation_expression": None,
            }
        ]
        with patch.object(analyzer, "execute_query", return_value=expected):
            result = analyzer._get_column_analysis()

        assert len(result) == 1
        assert result[0]["column_name"] == "id"
        assert result[0]["extra"] == "auto_increment"
        assert result[0]["column_type"] == "bigint unsigned"

    def test_column_analysis_detects_generated_columns(self, analyzer):
        """Generated/virtual columns should have generation_expression populated."""
        rows = [
            {
                "schema_name": "mydb",
                "table_name": "orders",
                "column_name": "total_cost",
                "ordinal_position": 5,
                "data_type": "decimal",
                "column_type": "decimal(10,2)",
                "is_nullable": "YES",
                "column_default": None,
                "extra": "VIRTUAL GENERATED",
                "character_set_name": None,
                "collation_name": None,
                "column_comment": "",
                "generation_expression": "`qty` * `unit_price`",
            }
        ]
        with patch.object(analyzer, "execute_query", return_value=rows):
            result = analyzer._get_column_analysis()

        assert result[0]["generation_expression"] == "`qty` * `unit_price`"
        assert "GENERATED" in result[0]["extra"]

    def test_column_analysis_retries_without_generation_expression(self, analyzer):
        """generation_expression is 5.7.6+; on 5.6 the retry must keep the columns."""
        base_row = {
            "schema_name": "mydb",
            "table_name": "users",
            "column_name": "id",
            "ordinal_position": 1,
            "data_type": "bigint",
            "column_type": "bigint(20) unsigned",
            "is_nullable": "NO",
            "column_default": None,
            "extra": "auto_increment",
            "character_set_name": None,
            "collation_name": None,
            "column_comment": "",
        }
        queries = []

        def fake_execute_query(query, params=None, raise_on_error=False):
            queries.append(query)
            if "generation_expression" in query:
                raise Exception(
                    "Unknown column 'generation_expression' in 'field list'"
                )
            return [dict(base_row)]

        with patch.object(analyzer, "execute_query", side_effect=fake_execute_query):
            result = analyzer._get_column_analysis()

        assert len(queries) == 2
        assert "generation_expression" not in queries[1]
        assert result[0]["column_name"] == "id"
        # Key still present so the output shape doesn't depend on server version
        assert result[0]["generation_expression"] is None
        # An expected version difference is not an analysis gap
        assert analyzer.errors == []

    def test_column_analysis_error_returns_empty(self, analyzer):
        """_get_column_analysis should return [] on error and record the gap."""
        with patch.object(
            analyzer, "execute_query", side_effect=Exception("access denied")
        ):
            result = analyzer._get_column_analysis()

        assert result == []
        assert len(analyzer.errors) == 1

    # ---------------------------------------------------------------
    # _get_check_constraints
    # ---------------------------------------------------------------

    def test_check_constraints_returns_rows(self, analyzer):
        """_get_check_constraints should return CHECK constraint definitions."""
        expected = [
            {
                "schema_name": "mydb",
                "table_name": "products",
                "constraint_name": "chk_price_positive",
                "check_clause": "`price` > 0",
            }
        ]
        with patch.object(analyzer, "execute_query", return_value=expected):
            result = analyzer._get_check_constraints()

        assert len(result) == 1
        assert result[0]["check_clause"] == "`price` > 0"

    def test_check_constraints_probes_with_raise_on_error(self, analyzer):
        """The version guard below only sees the error if the query raises."""
        with patch.object(analyzer, "execute_query", return_value=[]) as execute_query:
            analyzer._get_check_constraints()

        assert execute_query.call_args.kwargs["raise_on_error"] is True

    def test_check_constraints_graceful_on_old_mysql(self, analyzer):
        """Should return [] without error on MySQL < 8.0.16 where table doesn't exist."""
        with patch.object(
            analyzer,
            "execute_query",
            side_effect=Exception("Table 'check_constraints' doesn't exist"),
        ):
            result = analyzer._get_check_constraints()

        assert result == []
        # Should NOT record an error for expected missing table
        assert len(analyzer.errors) == 0

    def test_check_constraints_unexpected_error_records_gap(self, analyzer):
        """Unexpected errors should be recorded as analysis gaps."""
        with patch.object(
            analyzer,
            "execute_query",
            side_effect=Exception("connection lost"),
        ):
            result = analyzer._get_check_constraints()

        assert result == []
        assert len(analyzer.errors) == 1

    def test_db_object_counts_aggregates_joined_counts(self, analyzer):
        with patch.object(analyzer, "execute_query", return_value=[]) as execute_query:
            analyzer._get_db_object_counts()

        query = execute_query.call_args.args[0]
        assert "MAX(r.routine_count)" in query
        assert "MAX(tr.trigger_count)" in query

    def test_db_object_counts_error_records_gap(self, analyzer):
        with patch.object(
            analyzer, "execute_query", side_effect=Exception("connection lost")
        ):
            result = analyzer._get_db_object_counts()

        assert result == []
        assert len(analyzer.errors) == 1

    # ---------------------------------------------------------------
    # _get_routine_analysis - bodies and parameters
    # ---------------------------------------------------------------

    @staticmethod
    def _routine(name, kind):
        return {"schema_name": "app", "routine_name": name, "type": kind}

    @staticmethod
    def _parameter(name, kind, position, mode, param):
        return {
            "schema_name": "app",
            "routine_name": name,
            "type": kind,
            "ordinal_position": position,
            "mode": mode,
            "name": param,
            "data_type": "int",
        }

    def test_routine_parameters_attach_to_their_own_routine(self, analyzer):
        """A function and a procedure may share a name; each keeps its own list."""
        routines = [
            self._routine("move", "FUNCTION"),
            self._routine("move", "PROCEDURE"),
            self._routine("noargs", "PROCEDURE"),
        ]
        parameters = [
            self._parameter("move", "PROCEDURE", 1, "IN", "src"),
            self._parameter("move", "PROCEDURE", 2, "OUT", "moved"),
        ]
        queries = []

        def fake_execute_query(query, params=None, raise_on_error=False, section=None):
            queries.append(" ".join(query.split()))
            return routines if "information_schema.routines" in query else parameters

        with patch.object(analyzer, "execute_query", side_effect=fake_execute_query):
            result = analyzer._get_routine_analysis()

        assert [r["parameters"] for r in result] == [
            [],
            [
                {
                    "ordinal_position": 1,
                    "mode": "IN",
                    "name": "src",
                    "data_type": "int",
                },
                {
                    "ordinal_position": 2,
                    "mode": "OUT",
                    "name": "moved",
                    "data_type": "int",
                },
            ],
            [],
        ]
        # Ordinal 0 is a function's return value, reported as returns.
        assert "WHERE ordinal_position > 0" in queries[1]

    def test_unreadable_routine_parameters_are_none_not_empty(self, analyzer):
        """An empty list says the routine takes no arguments."""

        def fake_execute_query(query, params=None, raise_on_error=False, section=None):
            if "information_schema.parameters" in query:
                raise Exception("access denied")
            return [self._routine("tax", "FUNCTION")]

        with patch.object(analyzer, "execute_query", side_effect=fake_execute_query):
            result = analyzer._get_routine_analysis()

        assert result[0]["parameters"] is None
        assert [e["message"] for e in analyzer.errors] == [
            "Failed to get routine parameters: access denied"
        ]

    # ---------------------------------------------------------------
    # _check_trigger_visibility
    # ---------------------------------------------------------------

    @pytest.mark.parametrize(
        "grants,warned",
        [([{"1": 1}], False), ([], True), (Exception("denied"), True)],
    )
    def test_trigger_warning_unless_the_user_holds_trigger(
        self, analyzer, grants, warned
    ):
        """Without TRIGGER, MySQL hides every trigger, so none means unknown."""
        side_effect = grants if isinstance(grants, Exception) else None
        with patch.object(
            analyzer, "execute_query", return_value=grants, side_effect=side_effect
        ):
            analyzer._check_trigger_visibility()

        assert bool(analyzer.warnings) is warned

    def test_trigger_grant_on_the_configured_database_counts(self):
        """A grant on the one database discovery reads shows all its triggers."""
        configured = MySQLSchemaAnalyzer(MagicMock(), {"database": "app"})
        with patch.object(configured, "execute_query", return_value=[]) as query:
            configured._check_trigger_visibility()

        sql, params = query.call_args.args
        assert "information_schema.schema_privileges" in sql
        assert "AND table_schema = %s" in sql
        assert params == ("app",)

    # ---------------------------------------------------------------
    # _get_index_analysis - cardinality and prefix_lengths
    # ---------------------------------------------------------------

    def test_index_analysis_includes_cardinality(self, analyzer):
        """Index analysis should include cardinality and prefix_lengths."""
        expected = [
            {
                "schema_name": "mydb",
                "table_name": "users",
                "index_name": "PRIMARY",
                "index_type": "BTREE",
                "is_unique": 1,
                "is_primary": 1,
                "columns": "id",
                "column_count": 1,
                "nullable": "",
                "cardinality": 150000,
                "prefix_lengths": None,
            },
            {
                "schema_name": "mydb",
                "table_name": "users",
                "index_name": "idx_email",
                "index_type": "BTREE",
                "is_unique": 1,
                "is_primary": 0,
                "columns": "email",
                "column_count": 1,
                "nullable": "YES",
                "cardinality": 149500,
                "prefix_lengths": "30",
            },
        ]
        with patch.object(analyzer, "execute_query", return_value=expected):
            result = analyzer._get_index_analysis()

        assert result[0]["cardinality"] == 150000
        assert result[0]["prefix_lengths"] is None
        assert result[1]["prefix_lengths"] == "30"


class TestQuoteIdentifier:
    """Safe identifier quoting for USE <db> and friends."""

    def test_plain_identifier_is_backtick_wrapped(self):
        from planetscale_discovery.database.mysql_analyzers.schema_analyzer import (
            _quote_identifier,
        )

        assert _quote_identifier("my_db") == "`my_db`"

    def test_embedded_backticks_are_doubled(self):
        """MySQL escapes a backtick inside a quoted identifier by doubling it."""
        from planetscale_discovery.database.mysql_analyzers.schema_analyzer import (
            _quote_identifier,
        )

        # A hypothetical db named `weird``name` becomes ``weird````name``
        assert _quote_identifier("weird`name") == "`weird``name`"

    def test_quoting_neutralises_injection_shape(self):
        """A db name trying to close the quote can't break out of the identifier."""
        from planetscale_discovery.database.mysql_analyzers.schema_analyzer import (
            _quote_identifier,
        )

        injected = "foo`; DROP TABLE x; --"
        quoted = _quote_identifier(injected)
        assert quoted == "`foo``; DROP TABLE x; --`"
        # The semicolon and DROP end up inside the identifier, not as separate SQL.
        assert quoted.startswith("`") and quoted.endswith("`")


class TestPerDatabaseSchemaRestore:
    """Verify _analyze_per_database restores the connection's default schema."""

    def _make_analyzer(self, original_db, executed):
        """Build an analyzer whose cursor records every executed statement
        and reports `original_db` as the current default schema."""
        connection = MagicMock()

        def make_cursor():
            cursor = MagicMock()

            def execute(sql, *_args, **_kwargs):
                executed.append(sql)

            cursor.execute.side_effect = execute
            cursor.fetchone.return_value = (original_db,) if original_db else (None,)
            return cursor

        connection.cursor.side_effect = make_cursor
        return MySQLSchemaAnalyzer(connection)

    def test_original_schema_restored_after_iteration(self):
        executed = []
        analyzer = self._make_analyzer("app_prod", executed)

        with (
            patch.object(analyzer, "_get_table_analysis", return_value=[]),
            patch.object(analyzer, "_get_column_analysis", return_value=[]),
            patch.object(analyzer, "_get_index_analysis", return_value=[]),
            patch.object(analyzer, "_get_view_analysis", return_value=[]),
            patch.object(analyzer, "_get_routine_analysis", return_value=[]),
            patch.object(analyzer, "_get_trigger_analysis", return_value=[]),
            patch.object(analyzer, "_get_constraint_analysis", return_value=[]),
            patch.object(analyzer, "_get_check_constraints", return_value=[]),
            patch.object(analyzer, "_get_partition_analysis", return_value=[]),
            patch.object(analyzer, "_get_db_object_counts", return_value=[]),
            patch.object(analyzer, "_get_db_storage_engines", return_value=[]),
            patch.object(analyzer, "_get_db_index_types", return_value=[]),
            patch.object(analyzer, "_get_db_column_types", return_value=[]),
        ):
            analyzer._analyze_per_database(["db_one", "db_two"])

        # Last USE should restore the original default schema, not leave us on db_two.
        use_statements = [s for s in executed if s.startswith("USE ")]
        assert use_statements[-1] == "USE `app_prod`"
        assert "USE `db_one`" in use_statements
        assert "USE `db_two`" in use_statements

    def test_no_restore_attempt_when_original_unknown(self):
        executed = []
        analyzer = self._make_analyzer(None, executed)

        with (
            patch.object(analyzer, "_get_table_analysis", return_value=[]),
            patch.object(analyzer, "_get_column_analysis", return_value=[]),
            patch.object(analyzer, "_get_index_analysis", return_value=[]),
            patch.object(analyzer, "_get_view_analysis", return_value=[]),
            patch.object(analyzer, "_get_routine_analysis", return_value=[]),
            patch.object(analyzer, "_get_trigger_analysis", return_value=[]),
            patch.object(analyzer, "_get_constraint_analysis", return_value=[]),
            patch.object(analyzer, "_get_check_constraints", return_value=[]),
            patch.object(analyzer, "_get_partition_analysis", return_value=[]),
            patch.object(analyzer, "_get_db_object_counts", return_value=[]),
            patch.object(analyzer, "_get_db_storage_engines", return_value=[]),
            patch.object(analyzer, "_get_db_index_types", return_value=[]),
            patch.object(analyzer, "_get_db_column_types", return_value=[]),
        ):
            analyzer._analyze_per_database(["db_one"])

        use_statements = [s for s in executed if s.startswith("USE ")]
        # We USE db_one to analyze it but should not attempt a restore.
        assert use_statements == ["USE `db_one`"]

    def test_original_schema_restored_even_if_iteration_raises(self):
        executed = []
        analyzer = self._make_analyzer("app_prod", executed)

        with (
            patch.object(
                analyzer,
                "_get_table_analysis",
                side_effect=RuntimeError("boom"),
            ),
        ):
            with pytest.raises(RuntimeError):
                analyzer._analyze_per_database(["db_one"])

        use_statements = [s for s in executed if s.startswith("USE ")]
        assert use_statements[-1] == "USE `app_prod`"


# Every collector _analyze_per_database and analyze() call apart from
# _get_table_analysis, which each test drives directly.
OTHER_COLLECTORS = [
    "_check_trigger_visibility",
    "_get_column_analysis",
    "_get_index_analysis",
    "_get_view_analysis",
    "_get_routine_analysis",
    "_get_trigger_analysis",
    "_get_constraint_analysis",
    "_get_check_constraints",
    "_get_partition_analysis",
    "_get_db_object_counts",
    "_get_db_storage_engines",
    "_get_db_index_types",
    "_get_db_column_types",
]


class TestScopedInformationSchemaDetection:
    """A schema with no base tables must not look like a scoped information_schema.

    Global information_schema plus per-database iteration means every
    cross-database query runs once per database, so the merged result reports
    every object once per database.
    """

    @pytest.fixture
    def analyzer(self):
        return MySQLSchemaAnalyzer(MagicMock())

    def _patch_other_collectors(self, analyzer, stack):
        for name in OTHER_COLLECTORS:
            stack.enter_context(patch.object(analyzer, name, return_value=[]))
        # Its own warnings belong to TestIndexIOCounters, not to these tests.
        stack.enter_context(patch.object(analyzer, "_attach_index_io_counters"))

    def test_empty_schema_does_not_trigger_iteration(self, analyzer):
        """5 of 6 schemas hold tables; the 6th is empty. Counts must not multiply."""
        databases = ["app", "billing", "events", "reporting", "sessions", "datadog"]
        tables = [{"schema_name": db, "table_name": "t1"} for db in databases[:5]]

        with ExitStack() as stack:
            self._patch_other_collectors(analyzer, stack)
            stack.enter_context(
                patch.object(analyzer, "_get_database_list", return_value=databases)
            )
            stack.enter_context(
                patch.object(analyzer, "_get_table_analysis", return_value=tables)
            )
            # SHOW TABLES agrees that `datadog` really is empty
            probe = stack.enter_context(
                patch.object(analyzer, "_has_base_tables", return_value=False)
            )
            per_db = stack.enter_context(
                patch.object(analyzer, "_analyze_per_database")
            )
            result = analyzer.analyze()

        per_db.assert_not_called()
        probe.assert_called_once_with("datadog")
        assert len(result["table_analysis"]) == 5

    def test_hidden_schema_does_trigger_iteration(self, analyzer):
        """A missing schema that demonstrably holds tables means scoped I_S."""
        databases = ["ks_one", "ks_two"]

        with ExitStack() as stack:
            self._patch_other_collectors(analyzer, stack)
            stack.enter_context(
                patch.object(analyzer, "_get_database_list", return_value=databases)
            )
            stack.enter_context(
                patch.object(
                    analyzer,
                    "_get_table_analysis",
                    return_value=[{"schema_name": "ks_one", "table_name": "t1"}],
                )
            )
            stack.enter_context(
                patch.object(analyzer, "_has_base_tables", return_value=True)
            )
            per_db = stack.enter_context(
                patch.object(
                    analyzer, "_analyze_per_database", return_value={"iterated": True}
                )
            )
            result = analyzer.analyze()

        per_db.assert_called_once_with(databases)
        assert result == {"iterated": True}

    def test_unprobeable_schema_is_treated_as_empty_with_a_warning(self, analyzer):
        """If we can't tell, don't iterate -- but say so instead of staying silent."""
        databases = ["app", "restricted"]

        with ExitStack() as stack:
            self._patch_other_collectors(analyzer, stack)
            stack.enter_context(
                patch.object(analyzer, "_get_database_list", return_value=databases)
            )
            stack.enter_context(
                patch.object(
                    analyzer,
                    "_get_table_analysis",
                    return_value=[{"schema_name": "app", "table_name": "t1"}],
                )
            )
            stack.enter_context(
                patch.object(
                    analyzer,
                    "_has_base_tables",
                    side_effect=Exception("SELECT command denied"),
                )
            )
            per_db = stack.enter_context(
                patch.object(analyzer, "_analyze_per_database")
            )
            analyzer.analyze()

        per_db.assert_not_called()
        assert len(analyzer.warnings) == 1
        assert "restricted" in analyzer.warnings[0]["message"]

    def test_has_base_tables_reads_table_type(self, analyzer):
        """SHOW FULL TABLES rows are BASE TABLE / VIEW; only the former counts."""
        with patch.object(
            analyzer,
            "_show_rows",
            return_value=[("v_users", "VIEW"), ("users", "BASE TABLE")],
        ):
            assert analyzer._has_base_tables("app") is True

        with patch.object(analyzer, "_show_rows", return_value=[("v_users", "VIEW")]):
            assert analyzer._has_base_tables("app") is False

    def test_has_base_tables_falls_back_to_short_show_tables(self, analyzer):
        """Servers that reject SHOW FULL TABLES still get probed."""
        with patch.object(
            analyzer,
            "_show_rows",
            side_effect=[Exception("syntax error"), [("users",)]],
        ):
            assert analyzer._has_base_tables("app") is True

    def test_per_database_merge_dedupes_identical_rows(self, analyzer):
        """Safety net: identical rows from unscoped queries collapse to one."""
        row = {"schema_name": "app", "table_name": "users", "total_size_bytes": 10}

        with ExitStack() as stack:
            self._patch_other_collectors(analyzer, stack)
            stack.enter_context(
                patch.object(analyzer, "_get_table_analysis", return_value=[row])
            )
            merged = analyzer._analyze_per_database(["app", "billing"])

        assert merged["table_analysis"] == [row]


class MySQLFakeCursor(FakeCursor):
    """A FakeCursor that returns rows as PyMySQL does: tuples plus description."""

    description = None

    def execute(self, sql, params=None):
        super().execute(sql, params)
        self.description = [(name,) for name in self.rows[0]] if self.rows else None
        self.rows = [tuple(row.values()) for row in self.rows]


class MySQLFakeConnection(FakeConnection):
    def cursor(self, *args, **kwargs):
        return MySQLFakeCursor(self)


PS_STATE_ON = [
    {
        "enabled": 1,
        "version": "8.0.46",
        "version_comment": "MySQL Community Server - GPL",
        "instrument": "YES",
        "consumer": "YES",
    }
]

# What vtgate answers for @@version_comment: its own build string.
VTGATE_VERSION_COMMENT = (
    "Version: 22.0.0 (Git revision 1a2b3c4 branch 'main') built on "
    "Mon Nov 16 10:00:00 UTC 2026 by vitess@buildhost using go1.24.4 linux/amd64"
)


def select_list(sql):
    """The SELECT list of a query with no subquery, one entry per column."""
    columns = sql.split("SELECT", 1)[1].split("FROM", 1)[0]
    return [" ".join(column.split()) for column in columns.split(",")]


# The same index name in two tables, and the same table in two schemas, each
# with its own counts, so a counter given to the wrong index shows.
PS_INDEX_ROWS = [
    {
        "schema_name": "shop",
        "table_name": "orders",
        "index_name": "PRIMARY",
        "count_fetch": 3,
        "count_update": 1,
        "count_delete": 2,
    },
    {
        "schema_name": "shop",
        "table_name": "orders",
        "index_name": "cust_created",
        "count_fetch": 30,
        "count_update": 4,
        "count_delete": 5,
    },
    {
        "schema_name": "shop",
        "table_name": "customers",
        "index_name": "PRIMARY",
        "count_fetch": 700,
        "count_update": 70,
        "count_delete": 7,
    },
    {
        "schema_name": "archive",
        "table_name": "orders",
        "index_name": "PRIMARY",
        "count_fetch": 9000,
        "count_update": 900,
        "count_delete": 90,
    },
]


def ps_index_rows(sql, params):
    """Answer as the server does: with a database configured, only its rows."""
    if params:
        return [dict(row) for row in PS_INDEX_ROWS if row["schema_name"] == params[0]]
    return [dict(row) for row in PS_INDEX_ROWS]


def index_row(schema, table, index):
    return {
        "schema_name": schema,
        "table_name": table,
        "index_name": index,
        "columns": "id",
        "cardinality": 3000,
    }


def _fields(state, names):
    """The rows one settings query returns: the named fields of state, or
    the exception the query raises."""
    if isinstance(state, Exception):
        return state
    return [{name: row.get(name) for name in names} for row in state]


def ps_analyzer(
    state=PS_STATE_ON, rows=ps_index_rows, config=None, server=None, switch=None
):
    """state answers the performance_schema read. server and switch, when
    given, answer the version read and the @@performance_schema read in its
    place, as an exception or as rows."""
    connection = MySQLFakeConnection(
        [
            (
                "@@version_comment",
                server or _fields(state, ("version", "version_comment")),
            ),
            ("@@performance_schema", switch or _fields(state, ("enabled",))),
            ("setup_instruments", _fields(state, ("instrument", "consumer"))),
            ("table_io_waits_summary_by_index_usage", rows),
        ]
    )
    return MySQLSchemaAnalyzer(connection, config), connection


def read_index_rows(connection):
    """Whether the index summary was read."""
    return any(
        "table_io_waits_summary_by_index_usage" in sql for sql, _ in connection.executed
    )


class TestColumnStatistics:
    """column_statistics: distinct values of each column that leads an index."""

    def run(self, config=None):
        connection = MySQLFakeConnection([("AS n_distinct", [])])
        MySQLSchemaAnalyzer(connection, config)._get_column_statistics()
        assert len(connection.executed) == 1
        return connection.executed[0]

    def test_reads_only_the_leading_key_part(self):
        """Catches a later key part, the cardinality of a longer prefix, counted."""
        sql, _ = self.run()
        assert "s.seq_in_index = 1" in sql

    def test_leaves_out_a_prefix_key_part(self):
        """Catches KEY (note(5)), which counts distinct prefixes, reported."""
        sql, _ = self.run()
        assert "s.sub_part IS NULL" in sql

    def test_leaves_out_a_functional_key_part(self):
        """Catches a functional key part, which names no column, reported."""
        sql, _ = self.run()
        assert "s.column_name IS NOT NULL" in sql

    def test_leaves_out_an_empty_or_unanalyzed_index(self):
        """Catches a cardinality of 0, which would erase the planner's estimate."""
        sql, _ = self.run()
        assert "s.cardinality > 0" in sql

    def test_takes_the_largest_estimate_per_column(self):
        """Catches one row per index instead of one per column."""
        sql, _ = self.run()
        assert "MAX(s.cardinality) AS n_distinct" in sql
        group_by = " ".join(sql.split("GROUP BY ")[1].split("ORDER BY")[0].split())
        assert group_by == "s.table_schema, s.table_name, s.column_name"

    def test_selects_the_names_the_report_uses(self):
        """Catches a renamed column, which changes the report's keys.

        The fixture answers with its own names, so only this assertion sees
        a rename.
        """
        sql, _ = self.run()
        assert select_list(sql) == [
            "s.table_schema AS schema_name",
            "s.table_name AS table_name",
            "s.column_name AS column_name",
            "MAX(s.cardinality) AS n_distinct",
        ]

    def test_limits_to_the_configured_database(self):
        sql, params = self.run({"database": "shop"})
        assert "s.table_schema = %s" in sql
        assert params == ("shop",)

    def test_leaves_out_system_databases(self):
        sql, params = self.run()
        assert "s.table_schema NOT IN (" in sql
        assert "'performance_schema'" in sql
        assert not params

    def test_analyze_reports_column_statistics(self):
        rows = [{"schema_name": "shop", "table_name": "orders", "column_name": "a"}]
        analyzer = MySQLSchemaAnalyzer(MagicMock())
        with ExitStack() as stack:
            for name in OTHER_COLLECTORS:
                stack.enter_context(patch.object(analyzer, name, return_value=[]))
            stack.enter_context(
                patch.object(analyzer, "_get_database_list", return_value=["shop"])
            )
            stack.enter_context(
                patch.object(
                    analyzer,
                    "_get_table_analysis",
                    return_value=[{"schema_name": "shop"}],
                )
            )
            stack.enter_context(
                patch.object(analyzer, "_get_column_statistics", return_value=rows)
            )
            stack.enter_context(patch.object(analyzer, "_attach_index_io_counters"))
            result = analyzer.analyze()

        assert result["column_statistics"] == rows

    def test_per_database_path_reports_column_statistics(self):
        analyzer = MySQLSchemaAnalyzer(MagicMock())
        per_db = {
            "app": [{"schema_name": "app", "column_name": "a", "n_distinct": 5}],
            "billing": [
                {"schema_name": "billing", "column_name": "b", "n_distinct": 9}
            ],
        }
        current = []

        def use(db):
            current.append(db)
            return per_db[db]

        with ExitStack() as stack:
            for name in OTHER_COLLECTORS:
                stack.enter_context(patch.object(analyzer, name, return_value=[]))
            stack.enter_context(
                patch.object(analyzer, "_get_table_analysis", return_value=[])
            )
            # Each USE moves to the next database, as the real loop does.
            stack.enter_context(
                patch.object(
                    analyzer,
                    "_get_column_statistics",
                    side_effect=lambda: use(["app", "billing"][len(current)]),
                )
            )
            merged = analyzer._analyze_per_database(["app", "billing"])

        assert merged["column_statistics"] == per_db["app"] + per_db["billing"]


class TestIndexIOCounters:
    """io_counters: each index's row operations from performance_schema."""

    def test_each_index_gets_its_own_counters(self):
        """Catches counters keyed without the schema, the table or the index."""
        analyzer, _ = ps_analyzer()
        indexes = [
            index_row("shop", "orders", "PRIMARY"),
            index_row("shop", "orders", "cust_created"),
            index_row("shop", "customers", "PRIMARY"),
            index_row("archive", "orders", "PRIMARY"),
        ]

        analyzer._attach_index_io_counters(indexes)

        assert [i["io_counters"] for i in indexes] == [
            {"rows_fetched": 3, "rows_updated": 1, "rows_deleted": 2},
            {"rows_fetched": 30, "rows_updated": 4, "rows_deleted": 5},
            {"rows_fetched": 700, "rows_updated": 70, "rows_deleted": 7},
            {"rows_fetched": 9000, "rows_updated": 900, "rows_deleted": 90},
        ]

    def test_index_without_a_row_gets_no_counters(self):
        """Catches an index of a table not opened since the start shown as 0."""
        analyzer, _ = ps_analyzer()
        indexes = [index_row("shop", "untouched", "PRIMARY")]

        analyzer._attach_index_io_counters(indexes)

        assert "io_counters" not in indexes[0]

    def test_reads_index_rows_of_user_tables_only(self):
        analyzer, connection = ps_analyzer()
        analyzer._attach_index_io_counters([])

        sql, params = connection.executed[-1]
        assert "table_io_waits_summary_by_index_usage" in sql
        # The NULL row holds inserts and reads that used no index.
        assert "index_name IS NOT NULL" in sql
        assert "object_type = 'TABLE'" in sql
        assert "object_schema NOT IN (" in sql
        assert not params

    def test_selects_the_names_the_counters_are_read_by(self):
        """Catches a renamed column, which fails the schema module with KeyError.

        The fixture answers with its own names, so only this assertion sees
        a rename.
        """
        analyzer, connection = ps_analyzer()
        analyzer._attach_index_io_counters([])

        sql, _ = connection.executed[-1]
        assert select_list(sql) == [
            "object_schema AS schema_name",
            "object_name AS table_name",
            "index_name",
            "count_fetch",
            "count_update",
            "count_delete",
        ]

    def test_names_each_setting_it_reads(self):
        """Catches a renamed setting, which reads as off or as not vtgate."""
        analyzer, connection = ps_analyzer()
        analyzer._attach_index_io_counters([])

        version, switch, setup = (
            " ".join(sql.split()) for sql, _ in connection.executed[:3]
        )
        assert version == (
            "SELECT @@version AS version, @@version_comment AS version_comment"
        )
        assert switch == "SELECT @@performance_schema AS enabled"
        assert "WHERE name = 'wait/io/table/sql/handler') AS instrument" in setup
        assert "WHERE name = 'global_instrumentation') AS consumer" in setup

    def test_reads_the_version_before_performance_schema(self):
        """Catches vtgate's version read in a query that names a
        performance_schema table, which vtgate may send to a shard, or which
        fails without the grant before vtgate is found."""
        analyzer, connection = ps_analyzer()
        analyzer._attach_index_io_counters([])

        first = connection.executed[0][0]
        assert "@@version_comment" in first
        assert "performance_schema" not in first

    def test_limits_to_the_configured_database(self):
        analyzer, connection = ps_analyzer(config={"database": "shop"})
        indexes = [
            index_row("shop", "orders", "PRIMARY"),
            index_row("archive", "orders", "PRIMARY"),
        ]

        analyzer._attach_index_io_counters(indexes)

        sql, params = connection.executed[-1]
        assert "object_schema = %s" in sql
        assert params == ("shop",)
        assert indexes[0]["io_counters"]["rows_fetched"] == 3
        assert "io_counters" not in indexes[1]

    def test_performance_schema_off_gives_a_warning_and_no_counters(self):
        """Catches the empty summary of a disabled performance_schema read as data."""
        analyzer, connection = ps_analyzer(
            state=[
                {**PS_STATE_ON[0], "enabled": 0, "instrument": None, "consumer": None}
            ]
        )
        indexes = [index_row("shop", "orders", "PRIMARY")]

        analyzer._attach_index_io_counters(indexes)

        assert "io_counters" not in indexes[0]
        assert not read_index_rows(connection)
        assert [w["message"] for w in analyzer.warnings] == [
            "Index io_counters were not collected, because performance_schema "
            "is off. Turning it on needs a server restart"
        ]

    def test_instrument_off_gives_a_warning_and_no_counters(self):
        """Catches counts frozen by a disabled instrument reported as current."""
        analyzer, connection = ps_analyzer(
            state=[{**PS_STATE_ON[0], "instrument": "NO"}]
        )
        indexes = [index_row("shop", "orders", "PRIMARY")]

        analyzer._attach_index_io_counters(indexes)

        assert "io_counters" not in indexes[0]
        assert not read_index_rows(connection)
        assert [w["message"] for w in analyzer.warnings] == [
            "Index io_counters were not collected, because the instrument "
            "wait/io/table/sql/handler in performance_schema is off"
        ]

    def test_consumer_off_gives_a_warning_and_no_counters(self):
        """Catches counts frozen by a disabled consumer reported as current."""
        analyzer, connection = ps_analyzer(state=[{**PS_STATE_ON[0], "consumer": "NO"}])
        indexes = [index_row("shop", "orders", "PRIMARY")]

        analyzer._attach_index_io_counters(indexes)

        assert "io_counters" not in indexes[0]
        assert not read_index_rows(connection)
        assert [w["message"] for w in analyzer.warnings] == [
            "Index io_counters were not collected, because the consumer "
            "global_instrumentation in performance_schema is off"
        ]

    @pytest.mark.parametrize(
        "setting, name",
        [
            ("instrument", "the instrument wait/io/table/sql/handler"),
            ("consumer", "the consumer global_instrumentation"),
        ],
    )
    def test_a_setting_with_no_row_counts_as_off(self, setting, name):
        """Catches only NO read as off: with no row, nothing is counted."""
        state = {**PS_STATE_ON[0], setting: None}
        analyzer, connection = ps_analyzer(state=[state])
        indexes = [index_row("shop", "orders", "PRIMARY")]

        analyzer._attach_index_io_counters(indexes)

        assert "io_counters" not in indexes[0]
        assert not read_index_rows(connection)
        assert [w["message"] for w in analyzer.warnings] == [
            f"Index io_counters were not collected, because {name} in "
            "performance_schema is off"
        ]

    def test_unreadable_state_records_an_error_and_a_warning(self):
        """Catches io_counters missing from the report with no reason given."""
        analyzer, connection = ps_analyzer(
            state=Exception("SELECT command denied to user"),
            server=PS_STATE_ON,
            switch=[{"enabled": 1}],
        )
        indexes = [index_row("shop", "orders", "PRIMARY")]

        analyzer._attach_index_io_counters(indexes)

        assert "io_counters" not in indexes[0]
        assert not read_index_rows(connection)
        assert "SELECT command denied" in analyzer.errors[0]["exception"]
        # Not a disabled performance_schema: the warning says it was not read.
        assert [w["message"] for w in analyzer.warnings] == [
            "Index io_counters were not collected, because the "
            "performance_schema settings could not be read. The role needs "
            "SELECT on performance_schema"
        ]

    @pytest.mark.parametrize(
        "version, version_comment",
        [
            # An operator set a version without the suffix.
            ("8.0.40", VTGATE_VERSION_COMMENT),
            # A build whose version comment is not the Vitess build string.
            ("8.0.40-Vitess", ""),
        ],
        ids=["build string", "version suffix"],
    )
    def test_vtgate_gives_a_warning_and_no_counters(self, version, version_comment):
        """Catches one shard's counts, read through vtgate, reported as current."""
        state = {
            **PS_STATE_ON[0],
            "version": version,
            "version_comment": version_comment,
        }
        analyzer, connection = ps_analyzer(state=[state])
        indexes = [index_row("shop", "orders", "PRIMARY")]

        analyzer._attach_index_io_counters(indexes)

        assert "io_counters" not in indexes[0]
        assert len(connection.executed) == 1
        assert [w["message"] for w in analyzer.warnings] == [
            "Index io_counters were not collected, because the server is "
            "Vitess's vtgate, which reads performance_schema on one shard only"
        ]

    def test_vtgate_is_found_without_the_performance_schema_grant(self):
        """Catches vtgate reported as a missing grant: the version is read
        before any performance_schema table."""
        analyzer, connection = ps_analyzer(
            state=Exception("SELECT command denied to user"),
            server=[{"version": "8.0.40-Vitess", "version_comment": ""}],
        )
        indexes = [index_row("shop", "orders", "PRIMARY")]

        analyzer._attach_index_io_counters(indexes)

        assert "io_counters" not in indexes[0]
        assert [w["message"] for w in analyzer.warnings] == [
            "Index io_counters were not collected, because the server is "
            "Vitess's vtgate, which reads performance_schema on one shard only"
        ]

    def test_performance_schema_off_is_found_without_the_grant(self):
        """Catches performance_schema = OFF reported as a missing grant:
        @@performance_schema needs no grant, so it is read on its own."""
        analyzer, connection = ps_analyzer(
            state=Exception("SELECT command denied to user"),
            server=PS_STATE_ON,
            switch=[{"enabled": 0}],
        )
        indexes = [index_row("shop", "orders", "PRIMARY")]

        analyzer._attach_index_io_counters(indexes)

        assert "io_counters" not in indexes[0]
        assert [w["message"] for w in analyzer.warnings] == [
            "Index io_counters were not collected, because performance_schema "
            "is off. Turning it on needs a server restart"
        ]

    def test_unreadable_version_gives_a_warning_and_no_counters(self):
        """Catches a failed version read taken as not vtgate, which reads
        one shard's counts on vtgate."""
        analyzer, connection = ps_analyzer(server=Exception("Lost connection"))
        indexes = [index_row("shop", "orders", "PRIMARY")]

        analyzer._attach_index_io_counters(indexes)

        assert "io_counters" not in indexes[0]
        assert len(connection.executed) == 1
        assert [w["message"] for w in analyzer.warnings] == [
            "Index io_counters were not collected, because the server's "
            "version could not be read"
        ]

    def test_unreadable_switch_gives_a_warning_and_no_counters(self):
        """Catches a failed @@performance_schema read taken as on."""
        analyzer, connection = ps_analyzer(switch=Exception("Lost connection"))
        indexes = [index_row("shop", "orders", "PRIMARY")]

        analyzer._attach_index_io_counters(indexes)

        assert "io_counters" not in indexes[0]
        assert not read_index_rows(connection)
        assert [w["message"] for w in analyzer.warnings] == [
            "Index io_counters were not collected, because "
            "@@performance_schema could not be read"
        ]

    @pytest.mark.parametrize(
        "version, version_comment",
        [
            ("8.4.13", "MySQL Community Server - GPL"),
            ("8.0.36-28", "Percona Server (GPL), Release 28, Revision 47601f19"),
            ("8.0.39", "Source distribution"),
        ],
        ids=["mysql", "percona", "source build"],
    )
    def test_a_mysql_server_is_not_taken_for_vtgate(self, version, version_comment):
        """Catches a MySQL build string, such as Percona's Revision, read as vtgate."""
        state = {
            **PS_STATE_ON[0],
            "version": version,
            "version_comment": version_comment,
        }
        analyzer, _ = ps_analyzer(state=[state])
        indexes = [index_row("shop", "orders", "PRIMARY")]

        analyzer._attach_index_io_counters(indexes)

        assert indexes[0]["io_counters"]["rows_fetched"] == 3
        assert analyzer.warnings == []

    def test_analyze_attaches_counters_to_index_analysis(self):
        analyzer, _ = ps_analyzer()
        with ExitStack() as stack:
            for name in OTHER_COLLECTORS:
                if name != "_get_index_analysis":
                    stack.enter_context(patch.object(analyzer, name, return_value=[]))
            stack.enter_context(
                patch.object(analyzer, "_get_database_list", return_value=["shop"])
            )
            stack.enter_context(
                patch.object(
                    analyzer,
                    "_get_table_analysis",
                    return_value=[{"schema_name": "shop"}],
                )
            )
            stack.enter_context(
                patch.object(
                    analyzer,
                    "_get_index_analysis",
                    return_value=[index_row("shop", "orders", "cust_created")],
                )
            )
            result = analyzer.analyze()

        assert result["index_analysis"][0]["io_counters"] == {
            "rows_fetched": 30,
            "rows_updated": 4,
            "rows_deleted": 5,
        }

    def test_per_database_path_collects_no_counters_and_warns(self):
        """Catches a proxy's performance_schema read as the counts of every server."""
        analyzer, connection = ps_analyzer()
        with ExitStack() as stack:
            for name in OTHER_COLLECTORS:
                if name != "_get_index_analysis":
                    stack.enter_context(patch.object(analyzer, name, return_value=[]))
            stack.enter_context(
                patch.object(analyzer, "_get_table_analysis", return_value=[])
            )
            stack.enter_context(
                patch.object(
                    analyzer,
                    "_get_index_analysis",
                    return_value=[index_row("shop", "orders", "cust_created")],
                )
            )
            merged = analyzer._analyze_per_database(["shop"])

        assert "io_counters" not in merged["index_analysis"][0]
        assert not any(
            "@@performance_schema" in sql or "table_io_waits" in sql
            for sql in connection.statements()
        )
        assert [w["message"] for w in analyzer.warnings] == [
            "Index io_counters were not collected, because information_schema "
            "is scoped to one database, as it is through a proxy such as Vitess"
        ]
