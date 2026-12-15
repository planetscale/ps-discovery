"""Tests for BurstCollector."""

from unittest.mock import MagicMock

import pytest

from planetscale_discovery.workload.burst.collector import (
    STATUS_FAILED,
    BurstCollector,
    _event_window,
    _session_summary,
    _table_name,
    sampling,
)
from planetscale_discovery.workload.logs.pgaudit import ObjectLoggingError
from planetscale_discovery.workload.logs.timestamps import instant_utc


class FakeSql:
    def __init__(self, execute_ok=True, one_map=None, one_raises=False, all_map=None):
        self.errors = []
        self.execute_calls = []
        self.commits = 0
        self.rollbacks = 0
        self.execute_ok = execute_ok
        self.one_map = one_map or {}
        self.one_raises = one_raises
        self.all_map = all_map or {}

    def execute(self, sql, params=None):
        self.execute_calls.append(sql)
        ok = self.execute_ok(sql) if callable(self.execute_ok) else self.execute_ok
        if not ok:
            self.errors.append(f"{sql.split()[0].lower()}: boom")
        return ok

    def commit(self):
        self.commits += 1

    def commit_or_raise(self):
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1

    def one(self, sql, params=None):
        if self.one_raises:
            raise RuntimeError("one boom")
        for key, value in self.one_map.items():
            if key in sql:
                return value
        return None

    def one_or_none(self, sql, params=None):
        try:
            return self.one(sql, params)
        except Exception:
            return None

    def all(self, sql, params=None):
        for key, value in self.all_map.items():
            if key in sql:
                return value
        return []


def make_collector(**kwargs):
    return BurstCollector(MagicMock(), **kwargs)


class TestPrepare:
    def test_succeeds_through_the_full_sequence(self):
        collector = make_collector()
        collector._sql = FakeSql(
            execute_ok=True,
            one_map={
                "pg_foreign_server": None,
                "pg_extension": {"schema": "public"},
            },
        )
        assert collector._prepare() is True
        assert collector._setup_done is True
        assert collector._fdw_schema == "public"

    def test_returns_false_when_a_step_fails(self):
        collector = make_collector()
        collector._sql = FakeSql(
            execute_ok=lambda sql: "CREATE SCHEMA" not in sql,
            one_map={
                "pg_foreign_server": None,
                "pg_extension": {"schema": "public"},
            },
        )
        assert collector._prepare() is False
        assert collector._setup_done is False

    def test_returns_false_when_log_fdw_schema_is_missing(self):
        collector = make_collector()
        collector._sql = FakeSql(
            execute_ok=True,
            one_map={
                "pg_foreign_server": None,
                "pg_extension": None,
            },
        )
        assert collector._prepare() is False
        assert collector._setup_done is False


class TestTheWorkSchemaIsNeverAdopted:
    """A role that pre-creates ps_discovery_burst must not get its objects
    resolved in the capture role's session."""

    PREPARED = {"pg_foreign_server": None, "pg_extension": {"schema": "public"}}

    def test_an_existing_schema_that_cannot_be_dropped_stops_the_burst(self):
        """Catches CREATE SCHEMA IF NOT EXISTS adopting another role's schema."""
        collector = make_collector()
        collector._sql = FakeSql(
            execute_ok=lambda sql: not sql.startswith(("DROP SCHEMA", "CREATE SCHEMA")),
            one_map=self.PREPARED,
        )

        result = collector.collect()

        assert result["status"] == STATUS_FAILED
        assert collector._setup_done is False
        calls = collector._sql.execute_calls
        assert "CREATE SCHEMA ps_discovery_burst" in calls
        assert any(
            "could not create schema ps_discovery_burst" in warning
            for warning in result["warnings"]
        )

    def test_a_leftover_is_dropped_before_the_schema_is_created(self):
        """Catches the drop going missing, which makes every collect after a
        killed run refuse the capture role's own leftover."""
        collector = make_collector()
        collector._sql = FakeSql(execute_ok=True, one_map=self.PREPARED)

        assert collector._prepare() is True
        calls = collector._sql.execute_calls
        assert calls.index("DROP SCHEMA IF EXISTS ps_discovery_burst CASCADE") < (
            calls.index("CREATE SCHEMA ps_discovery_burst")
        )

    def test_the_session_search_path_never_names_the_work_schema(self):
        """Catches _prepare putting the work schema on the search path, where
        an operator planted in it outranks pg_catalog's."""
        collector = make_collector()
        collector._sql = FakeSql(execute_ok=True, one_map=self.PREPARED)

        assert collector._prepare() is True
        calls = collector._sql.execute_calls
        assert "SET search_path = pg_catalog, pg_temp" in calls
        assert "SET search_path = ps_discovery_burst" not in calls

    def _read(self, create_ok):
        collector = make_collector()
        collector._fdw_schema = "public"
        sent = []

        def execute(sql, params=None):
            sent.append(sql)
            return create_ok or "create_foreign_table" not in sql

        collector._execute = execute
        collector._column_count = lambda table: sent.append("column count") or 26
        collector._stream = lambda table, width: iter([])
        return collector, sent

    def test_the_work_schema_is_on_the_path_only_for_the_table_mapping(self):
        """Catches the work schema staying on the search path for the
        column-count query and the reads."""
        collector, sent = self._read(create_ok=True)

        list(collector._read_file("some.csv"))

        mapping = next(i for i, s in enumerate(sent) if "create_foreign" in s)
        assert sent[mapping - 1] == "SET search_path = ps_discovery_burst, pg_temp"
        assert sent[mapping + 1] == "SET search_path = pg_catalog, pg_temp"
        assert sent.index("column count") > mapping + 1

    def test_every_search_path_names_pg_temp_last(self):
        """Catches a search_path without pg_temp, which PostgreSQL searches
        first for tables, views and types, so a temporary object left on a
        pooled connection outranks the catalog and the work schema."""
        collector = make_collector()
        collector._sql = FakeSql(execute_ok=True, one_map=self.PREPARED)
        assert collector._prepare() is True
        prepared = collector._sql.execute_calls
        collector, sent = self._read(create_ok=True)
        list(collector._read_file("some.csv"))

        paths = [s for s in prepared + sent if s.startswith("SET search_path")]
        assert paths == [
            "SET search_path = pg_catalog, pg_temp",
            "SET search_path = ps_discovery_burst, pg_temp",
            "SET search_path = pg_catalog, pg_temp",
        ]

    def test_the_search_path_is_restored_when_the_mapping_fails(self):
        """Catches a failed mapping leaving the work schema on the path."""
        collector, sent = self._read(create_ok=False)

        with pytest.raises(RuntimeError):
            list(collector._read_file("some.csv"))

        assert sent[-1] == "SET search_path = pg_catalog, pg_temp"

    def test_a_failed_switch_to_the_work_schema_stops_before_mapping(self):
        """Catches the mapping running against pg_catalog when the switch to
        the work schema failed, which reports a misleading privilege error."""
        collector, sent = self._read(create_ok=True)
        collector._execute = lambda sql, params=None: (
            sent.append(sql) or sql != "SET search_path = ps_discovery_burst, pg_temp"
        )

        with pytest.raises(RuntimeError, match="could not set the work schema"):
            list(collector._read_file("some.csv"))

        assert not any("create_foreign_table" in s for s in sent)


class TestCollectDegradesOnPrepareException:
    """_prepare() calls self._sql.one(), which raises rather than returning.

    collect() must convert that into a degraded result, not let it propagate.
    """

    def test_collect_returns_a_result_dict_instead_of_raising(self):
        collector = make_collector()
        collector._sql = FakeSql(execute_ok=True, one_raises=True)
        result = collector.collect()
        assert isinstance(result, dict)
        assert result["status"] == STATUS_FAILED
        assert result["statements"] == []

    def test_no_cleanup_is_attempted_since_setup_never_completed(self):
        collector = make_collector()
        collector._sql = FakeSql(execute_ok=True, one_raises=True)
        collector.collect()
        assert collector._setup_done is False


class TestAFailedLogFileListingRollsBack:
    """The bug: the aborted transaction made _cleanup's first DROP fail too,
    so the work schema survived the run."""

    def test_the_transaction_is_rolled_back_before_cleanup(self):
        collector = make_collector()
        collector._sql = FakeSql(
            execute_ok=True,
            one_map={
                "pg_foreign_server": None,
                "pg_extension": {"schema": "public"},
            },
        )

        def boom(sql, params=None):
            raise RuntimeError("list_postgres_log_files() is not callable")

        collector._sql.all = boom
        rollbacks_before = collector._sql.rollbacks

        result = collector.collect()

        assert result["status"] == STATUS_FAILED
        assert collector._sql.rollbacks > rollbacks_before
        drops = [c for c in collector._sql.execute_calls if c.startswith("DROP SCHEMA")]
        assert drops


class TestBeforeWatermark:
    def test_at_or_before_the_watermark_is_true(self):
        collector = make_collector()
        since = instant_utc("2024-01-01 00:30:00 UTC")
        collector._since_instant = since
        collector._log_tz = None
        assert collector._before_watermark("2024-01-01 00:30:00 UTC") is True
        assert collector._before_watermark("2024-01-01 00:00:00 UTC") is True

    def test_after_the_watermark_is_false(self):
        collector = make_collector()
        collector._since_instant = instant_utc("2024-01-01 00:30:00 UTC")
        collector._log_tz = None
        assert collector._before_watermark("2024-01-01 01:00:00 UTC") is False

    def test_no_watermark_set_is_always_false(self):
        collector = make_collector()
        collector._since_instant = None
        collector._log_tz = None
        assert collector._before_watermark("2024-01-01 00:00:00 UTC") is False

    def test_unparseable_log_time_is_false(self):
        collector = make_collector()
        collector._since_instant = instant_utc("2024-01-01 00:30:00 UTC")
        collector._log_tz = None
        assert collector._before_watermark("not a timestamp") is False


class TestUpperWatermark:
    def test_a_row_after_the_upper_bound_is_excluded(self):
        collector = make_collector()
        collector._until_instant = instant_utc("2024-01-01 01:00:00 UTC")
        collector._log_tz = None
        assert collector._after_watermark("2024-01-01 01:00:01 UTC") is True

    def test_a_row_at_the_upper_bound_is_kept(self):
        collector = make_collector()
        collector._until_instant = instant_utc("2024-01-01 01:00:00 UTC")
        collector._log_tz = None
        assert collector._after_watermark("2024-01-01 01:00:00 UTC") is False

    def test_no_upper_bound_keeps_everything(self):
        collector = make_collector()
        collector._until_instant = None
        collector._log_tz = None
        assert collector._after_watermark("2099-01-01 00:00:00 UTC") is False


class TestReadFile:
    def test_drops_a_row_before_the_watermark_and_tags_kept_rows(self):
        collector = make_collector()
        collector._since_instant = instant_utc("2024-01-01 00:30:00 UTC")
        collector._log_tz = None
        collector._fdw_schema = "public"
        collector._execute = lambda sql, params=None: True
        collector._column_count = lambda table: 26

        dropped_row = {
            "log_time": "2024-01-01 00:00:00 UTC",
            "session_id": "1.1",
            "session_line_num": "1",
            "command_tag": "SELECT",
            "message": "statement: select 1",
            "detail": "",
        }
        kept_row = {
            "log_time": "2024-01-01 01:00:00 UTC",
            "session_id": "1.1",
            "session_line_num": "2",
            "command_tag": "SELECT",
            "message": "statement: select 2",
            "detail": "",
        }
        collector._stream = lambda table, width: iter([dropped_row, kept_row])

        results = list(collector._read_file("some.csv"))

        assert len(results) == 1
        assert results[0]["log_file"] == "some.csv"
        assert results[0]["sql"] == "select 2"
        assert collector._skipped_before_watermark == 1


class TestLogFdwSchemaIsQuoted:
    """The schema's owner can rename it, so a quote in its name must not end
    the identifier and let the rest run as SQL in the capture session."""

    SCHEMA = 'x"; DROP TABLE t; --'

    def test_the_log_file_listing_doubles_a_quote_in_the_schema(self):
        """Catches the schema name being pasted unescaped into the listing."""
        collector = make_collector()
        collector._fdw_schema = self.SCHEMA
        sent = []
        collector._sql.all = lambda sql, params=None: sent.append(sql) or []

        collector._log_files()

        assert sent == [
            'SELECT * FROM "x""; DROP TABLE t; --".list_postgres_log_files()'
            " ORDER BY 1"
        ]

    def test_the_foreign_table_mapping_doubles_a_quote_in_the_schema(self):
        """Catches the schema name being pasted unescaped into the mapping."""
        collector = make_collector()
        collector._fdw_schema = self.SCHEMA
        sent = []
        collector._execute = lambda sql, params=None: sent.append(sql) or True
        collector._column_count = lambda table: 26
        collector._stream = lambda table, width: iter([])

        list(collector._read_file("some.csv"))

        assert (
            'SELECT "x""; DROP TABLE t; --".create_foreign_table_for_log_file'
            "(%s, %s, %s)"
        ) in sent

    def test_the_foreign_table_mapping_doubles_a_percent_in_the_schema(self):
        """Catches a % in the schema being read by the driver as a placeholder,
        so that a name holding %% calls the function in a different schema."""
        collector = make_collector()
        collector._fdw_schema = "x%%y"
        sent = []
        collector._execute = lambda sql, params=None: sent.append(sql) or True
        collector._column_count = lambda table: 26
        collector._stream = lambda table, width: iter([])

        list(collector._read_file("some.csv"))

        assert 'SELECT "x%%%%y".create_foreign_table_for_log_file(%s, %s, %s)' in sent


def _audit_row(message):
    return {
        "log_time": "2024-01-01 00:00:00.000 UTC",
        "session_id": "5f1.3",
        "error_severity": "LOG",
        "message": message,
    }


LOG_FILES = [{"file_name": "postgresql.csv", "file_size": 12}]


def _collect_live_rows(
    rows,
    log_type="pgaudit",
    settings=None,
    since=None,
    until=None,
    files=LOG_FILES,
    **config,
):
    """Run collect() through the mocked log_fdw read, with no database."""
    connection = MagicMock()
    cursor = MagicMock()
    cursor.__iter__.return_value = iter(rows)
    connection.cursor.return_value.__enter__.return_value = cursor
    collector = BurstCollector(
        connection,
        config={"capture_log_type": log_type, **config},
        since=since,
        until=until,
    )
    collector._sql = FakeSql(
        execute_ok=True,
        one_map={
            "pg_foreign_server": None,
            "pg_extension": {"schema": "public"},
            "information_schema.columns": {"columns": 24},
            "log_transaction_sample_rate": settings,
        },
        all_map={
            "list_postgres_log_files": files,
        },
    )
    return collector.collect()


class TestStatementRowsStayOnTheStatementParser:
    """The bug: a statement capture on log_fdw parsed AUDIT lines and dropped
    statement lines."""

    def test_a_statement_row_is_kept_and_an_audit_row_is_dropped(self):
        result = _collect_live_rows(
            [
                {
                    "log_time": "2024-01-01 00:00:00.000 UTC",
                    "session_id": "5f1.3",
                    "error_severity": "LOG",
                    "message": "statement: select from_statement",
                },
                _audit_row(
                    'AUDIT: SESSION,1,1,READ,SELECT,,,"select from_audit",<not logged>'
                ),
            ],
            log_type="statement",
        )
        assert [row["sql"] for row in result["statements"]] == ["select from_statement"]
        assert "loss_summary" not in result


STATEMENT_ROW = {
    "log_time": "2024-01-01 00:00:00.000 UTC",
    "session_id": "5f1.3",
    "error_severity": "LOG",
    "message": "duration: 0.1 ms  statement: select 1",
}

SAMPLED = {
    "log_min_duration_statement": "-1",
    "log_statement": "none",
    "log_transaction_sample_rate": "0.001",
}


class TestTheLiveReadRecordsTheSampleRate:
    def test_the_server_rate_is_recorded(self):
        result = _collect_live_rows(
            [STATEMENT_ROW], log_type="statement", settings=SAMPLED
        )
        assert result["sample_rate"] == 0.001
        assert result["sample_rate_source"] == "server"
        assert result["warnings"] == []

    def test_a_threshold_beside_the_sample_is_a_warning(self):
        settings = dict(SAMPLED, log_min_duration_statement="1s")
        result = _collect_live_rows(
            [STATEMENT_ROW], log_type="statement", settings=settings
        )
        assert result["sample_rate"] == 0.001
        assert any("outside the sample" in w for w in result["warnings"])

    def test_the_configured_rate_wins_and_a_mismatch_is_a_warning(self):
        result = _collect_live_rows(
            [STATEMENT_ROW],
            log_type="statement",
            settings=SAMPLED,
            capture_log_sample_rate=0.01,
        )
        assert result["sample_rate"] == 0.01
        assert result["sample_rate_source"] == "config"
        assert any("capture_log_sample_rate is 0.01" in w for w in result["warnings"])

    def test_unreadable_settings_record_no_rate(self):
        result = _collect_live_rows([STATEMENT_ROW], log_type="statement")
        assert result["sample_rate"] is None
        assert result["sample_rate_source"] is None


class TestTheLiveReadRecordsItsBounds:
    """The statements give only a first and a last, and a quiet start or end
    looks the same as a gap, so the read keeps the bounds it filtered to."""

    def test_the_watch_bounds_are_recorded(self):
        """Catches a live read stored without the bounds it read."""
        result = _collect_live_rows(
            [STATEMENT_ROW],
            log_type="statement",
            since="2023-12-31T23:55:00Z",
            until="2024-01-01T00:05:00Z",
        )

        assert result["status"] == "ok"
        bounds = (result.get("read_start"), result.get("read_end"))
        assert bounds == ("2023-12-31T23:55:00Z", "2024-01-01T00:05:00Z")

    def test_a_read_that_found_no_log_file_records_its_bounds(self):
        """Catches the bounds kept only for a read that read a file. Without
        them, a read that read nothing has no bounds, and the manifest cannot
        report the window it left uncovered."""
        result = _collect_live_rows(
            [],
            log_type="statement",
            since="2023-12-31T23:55:00Z",
            until="2024-01-01T00:05:00Z",
            files=[],
        )

        assert result["status"] == "degraded"
        bounds = (result.get("read_start"), result.get("read_end"))
        assert bounds == ("2023-12-31T23:55:00Z", "2024-01-01T00:05:00Z")

    def test_a_read_with_no_bounds_records_none(self):
        """Catches bounds made up for a read that filtered nothing."""
        result = _collect_live_rows([STATEMENT_ROW], log_type="statement")

        assert "read_start" not in result
        assert "read_end" not in result


class TestSampling:
    def test_pgaudit_records_no_rate(self):
        assert sampling("pgaudit", None, SAMPLED) == ({}, [])

    def test_a_file_with_no_configured_rate_is_complete(self):
        assert sampling("statement", None) == (
            {"sample_rate": None, "sample_rate_source": None},
            [],
        )

    def test_a_file_with_a_configured_rate(self):
        assert sampling("statement", 0.001) == (
            {"sample_rate": 0.001, "sample_rate_source": "config"},
            [],
        )

    def test_a_configured_rate_equal_to_the_server_is_no_warning(self):
        assert sampling("statement", 0.001, SAMPLED) == (
            {"sample_rate": 0.001, "sample_rate_source": "config"},
            [],
        )

    def test_a_full_log_is_rate_one(self):
        settings = dict(SAMPLED, log_min_duration_statement="0")
        fields, warnings = sampling("statement", None, settings)
        assert fields == {"sample_rate": 1.0, "sample_rate_source": "server"}
        assert warnings == []

    def test_settings_that_log_no_whole_transactions_are_a_warning(self):
        settings = dict(SAMPLED, log_transaction_sample_rate="0")
        fields, warnings = sampling("statement", None, settings)
        assert fields["sample_rate"] is None
        assert "log no whole" in warnings[0]
        assert "set capture_log_sample_rate" in warnings[0]

    def test_a_rate_on_the_application_role_is_configured_not_seen(self):
        """current_setting() sees this session's settings, not another role's."""
        settings = dict(SAMPLED, log_transaction_sample_rate="0")
        assert sampling("statement", 0.001, settings) == (
            {"sample_rate": 0.001, "sample_rate_source": "config"},
            [],
        )


class TestPgauditRowsAreParsedOnTheLiveRead:
    """The bug: log_fdw handed AUDIT lines to to_statement, which drops them,
    so a pgAudit capture stored an empty window."""

    def test_an_audit_row_becomes_a_statement(self):
        result = _collect_live_rows(
            [_audit_row('AUDIT: SESSION,1,1,READ,SELECT,,,"select 1",<not logged>')]
        )
        assert result["statements"][0]["sql"] == "select 1"
        assert "malformed" in result["loss_summary"]

    def test_an_object_audit_row_aborts_the_window(self):
        with pytest.raises(ObjectLoggingError):
            _collect_live_rows(
                [_audit_row('AUDIT: OBJECT,1,1,READ,SELECT,,,"select 1",<not logged>')]
            )


class TestEventWindow:
    def test_min_and_max_across_statements(self):
        statements = [
            {"log_time": "2024-01-01 02:00:00 UTC"},
            {"log_time": "2024-01-01 00:00:00 UTC"},
            {"log_time": "2024-01-01 01:00:00 UTC"},
        ]
        start, end = _event_window(statements, "fallback")
        assert start == "2024-01-01T00:00:00Z"
        assert end == "2024-01-01T02:00:00Z"

    def test_falls_back_when_no_statement_has_a_parseable_timestamp(self):
        statements = [{"log_time": "garbage"}, {"log_time": None}]
        start, end = _event_window(statements, "2024-01-01T00:00:00Z")
        assert start == "2024-01-01T00:00:00Z"
        assert end == "2024-01-01T00:00:00Z"


class TestTableName:
    def test_sanitizes_special_characters(self):
        name = _table_name("/var/log/postgresql/postgresql-2024-01-01_000000.csv")
        assert name.startswith("log_")
        assert all(c.isalnum() or c == "_" for c in name)

    def test_truncates_to_48_characters_after_the_prefix(self):
        name = _table_name("a" * 200 + ".csv")
        assert len(name) == len("log_") + 48


def _stmt(session_id, line, tag, parameters=None):
    return {
        "session_id": session_id,
        "session_line_num": line,
        "command_tag": tag,
        "sql": "",
        "parameters": parameters,
    }


class TestSessionSummary:
    def test_counts_sessions_statements_transactions_and_values(self):
        statements = [
            _stmt("1.1", 1, "BEGIN"),
            _stmt("1.1", 2, "INSERT", parameters="1, 'x'"),
            _stmt("1.1", 3, "COMMIT"),
            _stmt("2.1", 1, "BEGIN"),
            _stmt("2.1", 2, "UPDATE"),
            _stmt("3.1", 1, "SELECT"),
        ]
        summary = _session_summary(statements)
        assert summary["sessions"] == 3
        assert summary["statements"] == 6
        assert summary["with_values"] == 1
        assert summary["transactions"] == 3
        assert summary["explicit_transactions"] == 2
        assert summary["closed_transactions"] == 1
        assert summary["open_transactions"] == 1
