"""MySQL workload capture: the probe, the snapshot, the merge and the bundle."""

import csv
import gzip
import io
import json
from types import SimpleNamespace

import pytest

from planetscale_discovery.config.config_manager import MySQLConfig, WorkloadConfig
from planetscale_discovery.workload.cli_workload import handle_workload
from planetscale_discovery.workload.mysql import bundle, capture, merge
from planetscale_discovery.workload.mysql import cli as mysql_cli
from planetscale_discovery.workload.store import WorkloadStore
from tests.fixtures.database_responses import MySQLFakeConnection

# ---------------------------------------------------------------------------
# Server fixtures
# ---------------------------------------------------------------------------

VARIABLES = {
    "version": "8.0.46",
    "server_uuid": "uuid-a",
    "read_only": 0,
    "performance_schema": 1,
    "max_digest_length": 1024,
    "ps_max_digest_length": 1024,
    "digests_size": 10000,
}

# What a MySQL server answers for the probe's first read.
SERVER = [{"version": "8.0.46", "version_comment": "MySQL Community Server - GPL"}]

# What vtgate answers for @@version_comment: its own build string.
VTGATE_VERSION_COMMENT = (
    "Version: 22.0.0 (Git revision 1a2b3c4 branch 'main') built on "
    "Mon Nov 16 10:00:00 UTC 2026 by vitess@buildhost using go1.24.4 linux/amd64"
)

CONSUMERS = [{"name": name, "enabled": "YES"} for name in capture.DIGEST_CONSUMERS]
INSTRUMENTS = [
    {"name": name, "enabled": "YES", "timed": "YES"} for name in capture.DML_INSTRUMENTS
]


def probe_server(
    variables=None,
    consumers=None,
    instruments=None,
    overflow=0,
    lost=0,
    setup_error=None,
    server=None,
):
    variables = {**VARIABLES, **(variables or {})}
    return MySQLFakeConnection(
        [
            ("@@version_comment", server or SERVER),
            ("@@performance_schema AS performance_schema", [variables]),
            ("setup_consumers", setup_error or (consumers or CONSUMERS)),
            ("setup_instruments", instruments or INSTRUMENTS),
            ("COUNT(*) AS digests", [{"digests": 5, "overflow": overflow}]),
            ("'Performance_schema_digest_lost'", [{"value": str(lost)}]),
        ]
    )


def test_every_plannable_statement_instrument_is_required():
    """Catches REPLACE or a multi-table form counted by no checked instrument."""
    assert capture.DML_INSTRUMENTS == (
        "statement/sql/select",
        "statement/sql/insert",
        "statement/sql/insert_select",
        "statement/sql/update",
        "statement/sql/update_multi",
        "statement/sql/delete",
        "statement/sql/delete_multi",
        "statement/sql/replace",
        "statement/sql/replace_select",
    )


DIGESTS = [
    {
        "schema_name": "shop",
        "digest": "d1",
        "digest_text": "SELECT * FROM `orders` WHERE `id` = ?",
        "calls": 10,
        "timer_wait": 5_000_000,
        "rows_sent": 10,
        "rows_examined": 20,
        "first_seen": "2026-11-26 10:00:00.000000",
    },
    {
        "schema_name": None,
        "digest": None,
        "digest_text": None,
        "calls": 3,
        "timer_wait": 0,
        "rows_sent": 0,
        "rows_examined": 0,
        "first_seen": "2026-11-26 10:00:00.000000",
    },
]


def snapshot_server(
    digests=None,
    events=None,
    head=None,
    digest_error=None,
    event_error=None,
):
    head = {
        "now": "2026-11-26 12:00:00.500000",
        "uptime": "3600",
        "digest_lost": "4",
        "server_uuid": "uuid-a",
        "version": "8.0.46",
        "max_digest_length": 1024,
        "ps_max_digest_length": 1024,
        "digests_size": 10000,
        **(head or {}),
    }
    events = (
        events
        if events is not None
        else [
            {"event_name": "statement/com/Execute", "calls": 7},
            {"event_name": "statement/sql/execute_sql", "calls": 8},
            {"event_name": "statement/sp/stmt", "calls": 9},
        ]
    )
    return MySQLFakeConnection(
        [
            ("UTC_TIMESTAMP(6)", [head]),
            (
                "events_statements_summary_by_digest",
                digest_error or (digests or DIGESTS),
            ),
            ("summary_global_by_event_name", event_error or events),
        ]
    )


# ---------------------------------------------------------------------------
# probe
# ---------------------------------------------------------------------------


class TestProbe:
    def test_a_server_with_digests_on_can_be_captured(self):
        result = capture.probe(probe_server())
        assert result["fatal"] == []
        assert result["warnings"] == []
        assert result["settings"] == {
            "max_digest_length": 1024,
            "performance_schema_max_digest_length": 1024,
            "performance_schema_digests_size": 10000,
        }

    def test_performance_schema_off_stops_init(self):
        """Catches a capture of an empty digest table read as no traffic."""
        connection = probe_server({"performance_schema": 0})
        result = capture.probe(connection)
        assert [f["code"] for f in result["fatal"]] == ["performance_schema_off"]
        assert not any("setup_consumers" in s for s in connection.statements())

    @pytest.mark.parametrize("name", capture.DIGEST_CONSUMERS)
    def test_each_digest_consumer_off_stops_init(self, name):
        consumers = [
            {"name": c, "enabled": "NO" if c == name else "YES"}
            for c in capture.DIGEST_CONSUMERS
        ]
        result = capture.probe(probe_server(consumers=consumers))
        assert [f["code"] for f in result["fatal"]] == ["statement_digests_off"]
        assert f"the consumer {name}" in result["fatal"][0]["detail"]

    @pytest.mark.parametrize("name", capture.DML_INSTRUMENTS)
    def test_each_statement_instrument_off_stops_init(self, name):
        instruments = [
            {"name": i, "enabled": "NO" if i == name else "YES", "timed": "YES"}
            for i in capture.DML_INSTRUMENTS
        ]
        result = capture.probe(probe_server(instruments=instruments))
        assert [f["code"] for f in result["fatal"]] == ["statement_digests_off"]
        assert f"the instrument {name}" in result["fatal"][0]["detail"]

    def test_a_missing_consumer_row_counts_as_off(self):
        result = capture.probe(probe_server(consumers=CONSUMERS[:2]))
        assert "statements_digest" in result["fatal"][0]["detail"]

    def test_unreadable_performance_schema_stops_init(self):
        result = capture.probe(
            probe_server(setup_error=Exception("SELECT command denied"))
        )
        assert [f["code"] for f in result["fatal"]] == ["digests_unreadable"]
        assert "SELECT command denied" in result["fatal"][0]["detail"]

    def test_an_untimed_instrument_is_a_warning(self):
        instruments = [
            {"name": i, "enabled": "YES", "timed": "NO" if n == 0 else "YES"}
            for n, i in enumerate(capture.DML_INSTRUMENTS)
        ]
        result = capture.probe(probe_server(instruments=instruments))
        assert result["fatal"] == []
        assert [w["code"] for w in result["warnings"]] == ["statement_timing_off"]
        assert "statement/sql/select" in result["warnings"][0]["detail"]

    @pytest.mark.parametrize("overflow, lost", [(5, 0), (0, 6)])
    def test_a_full_digest_table_is_a_warning(self, overflow, lost):
        """Each side: calls in the overflow row, and the lost counter."""
        result = capture.probe(probe_server(overflow=overflow, lost=lost))
        assert [w["code"] for w in result["warnings"]] == ["digest_table_full"]

    @pytest.mark.parametrize("overflow, lost, count", [(5, 0, 5), (2, 6, 6)])
    def test_a_full_digest_table_counts_the_larger_signal(self, overflow, lost, count):
        """Catches "0 statements had no row" when only the overflow row
        counted them."""
        result = capture.probe(probe_server(overflow=overflow, lost=lost))
        assert (
            f"{count} statements had no row of their own"
            in result["warnings"][0]["detail"]
        )

    @pytest.mark.parametrize(
        "server",
        [
            # An operator set a version without the suffix.
            [{"version": "8.0.40", "version_comment": VTGATE_VERSION_COMMENT}],
            [{"version": "8.0.40-Vitess", "version_comment": ""}],
        ],
        ids=["build string", "version suffix"],
    )
    def test_vtgate_stops_init(self, server):
        """Catches one shard's digests, read through vtgate, captured as the
        whole workload."""
        connection = probe_server(server=server)
        result = capture.probe(connection)
        assert [f["code"] for f in result["fatal"]] == ["vtgate"]
        assert not any("performance_schema" in s for s in connection.statements())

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
        """Catches a MySQL build string, such as Percona's Revision, read as
        vtgate."""
        server = [{"version": version, "version_comment": version_comment}]
        assert capture.probe(probe_server(server=server))["fatal"] == []

    def test_reads_the_version_alone_first(self):
        """Catches the version read beside a setting vtgate does not answer,
        which vtgate can send to a shard, and which then answers @@version."""
        connection = probe_server()
        capture.probe(connection)
        first = " ".join(connection.statements()[0].split())
        assert first.endswith(
            "SELECT @@version AS version, @@version_comment AS version_comment"
        )

    def test_the_untimed_instruments_are_listed(self):
        """Catches the list init stores for the bundle's W227 caveat left
        empty."""
        instruments = [
            {"name": i, "enabled": "YES", "timed": "NO" if n < 2 else "YES"}
            for n, i in enumerate(capture.DML_INSTRUMENTS)
        ]
        result = capture.probe(probe_server(instruments=instruments))
        assert result["untimed"] == ["statement/sql/select", "statement/sql/insert"]

    def test_read_only_is_reported(self):
        assert capture.probe(probe_server({"read_only": 1}))["server"]["read_only"]
        assert not capture.probe(probe_server())["server"]["read_only"]


# ---------------------------------------------------------------------------
# snapshot
# ---------------------------------------------------------------------------


class TestSnapshot:
    def test_never_reads_the_sample_text(self):
        """QUERY_SAMPLE_TEXT holds a statement with its literal values."""
        connection = snapshot_server()
        capture.take_snapshot(connection, 8192)
        assert connection.statements()
        assert not any(
            "query_sample_text" in s.lower() for s in connection.statements()
        )

    def test_the_digest_text_is_redacted_and_the_raw_text_dropped(self):
        digests = [
            {**DIGESTS[0], "digest_text": "SELECT * FROM `t` WHERE `a` = 'secret'"}
        ]
        snapshot = capture.take_snapshot(snapshot_server(digests=digests), 8192)
        entry = snapshot["digests"][0]
        assert entry["text_redacted"] == "SELECT * FROM `t` WHERE `a` = $1"
        assert "secret" not in json.dumps(snapshot)

    def test_the_multi_row_marker_is_kept(self):
        text = "INSERT INTO `orders` VALUES (...) /* , ... */"
        digests = [{**DIGESTS[0], "digest_text": text}]
        snapshot = capture.take_snapshot(snapshot_server(digests=digests), 8192)
        assert snapshot["digests"][0]["text_redacted"] == text

    def test_counters_are_kept_per_digest(self):
        snapshot = capture.take_snapshot(snapshot_server(), 8192)
        assert snapshot["digests"][0] == {
            "schema": "shop",
            "digest": "d1",
            "calls": 10,
            "timer_wait_ps": 5_000_000,
            "rows_sent": 10,
            "rows_examined": 20,
            "first_seen": "2026-11-26 10:00:00.000000",
            "possibly_cut": False,
            "text_redacted": "SELECT * FROM `orders` WHERE `id` = ?",
        }

    def test_the_overflow_row_is_kept_without_text(self):
        snapshot = capture.take_snapshot(snapshot_server(), 8192)
        overflow = snapshot["digests"][1]
        assert overflow["digest"] is None
        assert overflow["calls"] == 3
        assert "text_redacted" not in overflow

    @pytest.mark.parametrize(
        "length, max_digest, ps_max, cut",
        [
            (90, 100, 100, True),  # at 90% of the limit
            (89, 100, 100, False),  # below it
            (90, 100, 2000, True),  # the smaller limit applies
            (90, 2000, 100, True),
        ],
    )
    def test_a_text_near_the_limit_may_be_cut(self, length, max_digest, ps_max, cut):
        text = "SELECT " + "a" * (length - 7)
        digests = [{**DIGESTS[0], "digest_text": text}]
        head = {"max_digest_length": max_digest, "ps_max_digest_length": ps_max}
        snapshot = capture.take_snapshot(
            snapshot_server(digests=digests, head=head), 8192
        )
        assert snapshot["digests"][0]["possibly_cut"] is cut

    def test_a_text_ending_in_the_cut_marker_may_be_cut(self):
        """Catches a text MySQL marked as cut kept because it is short."""
        text = "SELECT * FROM `orders` WHERE `id` = ? AND `status` ..."
        digests = [{**DIGESTS[0], "digest_text": text}]
        snapshot = capture.take_snapshot(snapshot_server(digests=digests), 8192)
        assert snapshot["digests"][0]["possibly_cut"] is True

    def test_the_length_limit_counts_bytes(self):
        """Catches a multibyte text measured in characters, as under the limit.

        The text is 50 characters and 91 bytes: under 90% of the 100-byte limit
        in characters, over it in bytes.
        """
        text = "SELECT `" + "é" * 41 + "`"
        assert len(text) == 50 and len(text.encode("utf-8")) == 91
        digests = [{**DIGESTS[0], "digest_text": text}]
        head = {"max_digest_length": 100, "ps_max_digest_length": 100}
        snapshot = capture.take_snapshot(
            snapshot_server(digests=digests, head=head), 8192
        )
        assert snapshot["digests"][0]["possibly_cut"] is True

    def test_the_clock_and_the_uptime_are_read_in_one_statement(self):
        """Catches a stall between two reads moving the server's start time."""
        connection = snapshot_server()
        capture.take_snapshot(connection, 8192)
        [head] = [sql for sql in connection.statements() if "UTC_TIMESTAMP(6)" in sql]
        flat = " ".join(head.split())
        assert "WHERE variable_name = 'Uptime') AS uptime" in flat
        assert (
            "WHERE variable_name = 'Performance_schema_digest_lost') AS digest_lost"
            in flat
        )
        assert not any(
            "'Uptime'" in sql for sql in connection.statements() if sql != head
        )

    def test_the_session_reads_times_in_utc(self, mocker):
        """Catches first_seen read in the server's zone and compared with UTC."""
        connection = MySQLFakeConnection([])
        discovery = mocker.patch(
            "planetscale_discovery.database.mysql_discovery.MySQLDiscovery"
        )
        discovery.return_value.connect.return_value = True
        discovery.return_value.connection = connection
        capture.connect(MySQLConfig(), mocker.Mock())
        assert (
            "/* ps-discovery */ SET SESSION time_zone = '+00:00'"
            in connection.statements()
        )

    def test_a_text_over_the_tool_limit_is_cut_and_marked(self):
        snapshot = capture.take_snapshot(snapshot_server(), 10)
        entry = snapshot["digests"][0]
        assert entry["text_redacted"] == "SELECT * F"
        assert entry["possibly_cut"] is True

    def test_the_server_state_is_recorded(self):
        snapshot = capture.take_snapshot(snapshot_server(), 8192)
        assert snapshot["status"] == capture.STATUS_OK
        assert snapshot["engine"] == "mysql"
        assert snapshot["captured_at_server"] == "2026-11-26T12:00:00.500000+00:00"
        assert snapshot["server"] == {
            "server_uuid": "uuid-a",
            "version": "8.0.46",
            "uptime": 3600,
        }
        assert snapshot["digest_lost"] == 4

    def test_event_counts_are_mapped_by_name(self):
        snapshot = capture.take_snapshot(snapshot_server(), 8192)
        assert snapshot["event_counts"] == {
            "binary_protocol_executions": 7,
            "sql_executes": 8,
            "stored_program_statements": 9,
        }

    def test_a_failed_digest_read_fails_the_snapshot(self):
        snapshot = capture.take_snapshot(
            snapshot_server(digest_error=Exception("denied")), 8192
        )
        assert snapshot["status"] == capture.STATUS_FAILED
        assert [w["code"] for w in snapshot["warnings"]] == ["statement_read_failed"]

    def test_a_failed_event_read_keeps_the_snapshot(self):
        snapshot = capture.take_snapshot(
            snapshot_server(event_error=Exception("denied")), 8192
        )
        assert snapshot["status"] == capture.STATUS_OK
        assert snapshot["event_counts"] is None
        assert [w["code"] for w in snapshot["warnings"]] == ["statement_read_failed"]


# ---------------------------------------------------------------------------
# schema
# ---------------------------------------------------------------------------


class TestSchema:
    def test_each_table_gets_its_own_definition(self):
        def show(sql, params):
            name = sql.split(".")[-1].strip().strip("`")
            if name == "broken":
                raise Exception("denied")
            return [{"Table": name, "Create Table": f"CREATE TABLE `{name}` (x int)"}]

        connection = MySQLFakeConnection(
            [
                (
                    "information_schema.tables",
                    [
                        {"db": "shop", "name": "orders"},
                        {"db": "shop", "name": "broken"},
                        {"db": "crm", "name": "a`b"},
                    ],
                ),
                ("SHOW CREATE TABLE", show),
            ]
        )
        schema = capture.read_schema(connection, ["shop", "crm"])
        assert [(t["schema"], t["name"], t["create"]) for t in schema["tables"]] == [
            ("shop", "orders", "CREATE TABLE `orders` (x int)"),
            ("crm", "a`b", "CREATE TABLE `a``b` (x int)"),
        ]
        assert [(f["schema"], f["name"]) for f in schema["failed"]] == [
            ("shop", "broken")
        ]
        assert (
            "/* ps-discovery */ SHOW CREATE TABLE `crm`.`a``b`"
            in connection.statements()
        )
        assert schema["engine"] == "mysql"

    def test_reads_base_tables_of_the_given_databases(self):
        connection = MySQLFakeConnection([])
        capture.read_schema(connection, ["shop", "crm"])
        sql, params = connection.executed[0]
        assert "table_type = 'BASE TABLE'" in sql
        assert "table_schema IN (%s, %s)" in sql
        assert params == ("shop", "crm")

    def test_no_database_reads_nothing(self):
        connection = MySQLFakeConnection([])
        assert capture.read_schema(connection, [])["tables"] == []
        assert connection.executed == []

    def test_the_configured_databases_win(self):
        connection = MySQLFakeConnection([])
        assert capture.scope_databases(connection, ["shop"]) == ["shop"]
        assert connection.executed == []

    def test_otherwise_every_database_but_the_system_ones(self):
        connection = MySQLFakeConnection(
            [
                (
                    "information_schema.schemata",
                    [{"name": n} for n in ("crm", "mysql", "shop", "sys")],
                )
            ]
        )
        assert capture.scope_databases(connection, []) == ["crm", "shop"]


# ---------------------------------------------------------------------------
# merge
# ---------------------------------------------------------------------------


def digest(digest_id, calls, first_seen="2026-11-26 10:00:00", text=None, **counters):
    row = {
        "schema": "shop",
        "digest": digest_id,
        "calls": calls,
        "timer_wait_ps": counters.get("timer_wait_ps", calls * 1000),
        "rows_sent": counters.get("rows_sent", calls * 2),
        "rows_examined": counters.get("rows_examined", calls * 3),
        "first_seen": first_seen,
    }
    if digest_id is not None:
        row["text_redacted"] = text or f"SELECT `{digest_id}` FROM `orders`"
        row["possibly_cut"] = False
    return row


def snap(at, digests, uptime=1000, uuid="uuid-a", events=(0, 0, 0), lost=0, **extra):
    return {
        "engine": "mysql",
        "status": capture.STATUS_OK,
        "captured_at_server": f"2026-11-26T{at}+00:00",
        "server": {"server_uuid": uuid, "version": "8.0.46", "uptime": uptime},
        "settings": {
            "max_digest_length": 1024,
            "performance_schema_max_digest_length": 1024,
            "performance_schema_digests_size": 10000,
        },
        "digest_lost": lost,
        "event_counts": (
            None if events is None else dict(zip(capture.EVENT_COUNTS.values(), events))
        ),
        "digests": digests,
        **extra,
    }


def statement(merged, digest_id):
    found = [s for s in merged["statements"] if s["digest"] == digest_id]
    return found[0] if found else None


class TestMerge:
    def test_an_interval_counts_the_difference(self):
        earlier = snap("10:00:00", [digest("d1", 10, timer_wait_ps=100, rows_sent=7)])
        later = snap(
            "11:00:00",
            [digest("d1", 25, timer_wait_ps=400, rows_sent=9, rows_examined=99)],
            uptime=4600,
        )
        merged = merge.merge_snapshots([earlier, later])
        assert statement(merged, "d1")["intervals"] == [
            {
                "end": "2026-11-26T11:00:00+00:00",
                "calls": 15,
                "timer_wait_ps": 300,
                "rows_sent": 2,
                "rows_examined": 99 - 30,
            }
        ]
        assert merged["intervals"][0]["calls"] == 15
        assert merged["covered_seconds"] == 3600

    def test_the_baselines_untimed_instruments_reach_the_merge(self):
        """Catches the W227 list that init stores dropped before the bundle."""
        earlier = snap(
            "10:00:00", [digest("d1", 10)], untimed_instruments=["statement/sql/select"]
        )
        later = snap("11:00:00", [digest("d1", 25)], uptime=4600)
        merged = merge.merge_snapshots([earlier, later])
        assert merged["untimed_instruments"] == ["statement/sql/select"]

    def test_a_new_digest_counts_everything(self):
        later = snap("11:00:00", [digest("d2", 6)], uptime=4600)
        merged = merge.merge_snapshots([snap("10:00:00", []), later])
        assert statement(merged, "d2")["intervals"][0]["calls"] == 6

    def test_a_recreated_row_counts_its_later_reading(self):
        """Someone emptied the table: first_seen moved, so no difference."""
        earlier = snap("10:00:00", [digest("d1", 10)])
        later = snap(
            "11:00:00",
            [digest("d1", 12, first_seen="2026-11-26 10:30:00")],
            uptime=4600,
        )
        merged = merge.merge_snapshots([earlier, later])
        assert statement(merged, "d1")["intervals"][0]["calls"] == 12

    def test_a_counter_that_went_down_is_never_negative(self):
        earlier = snap("10:00:00", [digest("d1", 10)])
        later = snap("11:00:00", [digest("d1", 4)], uptime=4600)
        merged = merge.merge_snapshots([earlier, later])
        assert statement(merged, "d1")["intervals"][0]["calls"] == 4

    def test_a_restart_counts_the_later_reading(self):
        """Uptime fell, so the counts started again inside the interval."""
        # Each later count is above its earlier one, so a difference would
        # pass unnoticed without the restart.
        earlier = snap(
            "10:00:00", [digest("d1", 10)], uptime=5000, events=(5, 5, 5), lost=9
        )
        later = snap(
            "11:00:00",
            [digest("d1", 15, first_seen="2026-11-26 10:59:05")],
            uptime=60,
            events=(8, 9, 10),
            lost=11,
        )
        merged = merge.merge_snapshots([earlier, later])
        interval = merged["intervals"][0]
        assert interval["restarted"] is True
        assert statement(merged, "d1")["intervals"][0]["calls"] == 15
        assert interval["binary_protocol_executions"] == 8
        assert interval["stored_program_statements"] == 10
        assert interval["digest_lost"] == 11

    def test_a_row_older_than_the_earlier_reading_disproves_a_restart(self):
        """Catches a stalled uptime read taken for a restart.

        The earlier uptime was read 3 s after its clock, so the start time
        seems to move by 3 s. The later row was first seen before the earlier
        reading, so the table was not emptied, and the counts are differenced.
        """
        seen = "2026-11-26 09:00:00"
        earlier = snap("10:00:00", [digest("d1", 1000, seen)], uptime=3603)
        later = snap("11:00:00", [digest("d1", 1600, seen)], uptime=7200)
        merged = merge.merge_snapshots([earlier, later])
        assert merged["intervals"][0]["restarted"] is False
        assert statement(merged, "d1")["intervals"][0]["calls"] == 600

    def test_a_restart_soon_after_a_start_is_found(self):
        """Uptime 2 before and 2 after: the start time moved, not the uptime."""
        earlier = snap("10:00:00", [], uptime=2)
        later = snap("10:00:04", [], uptime=2)
        assert merge.merge_snapshots([earlier, later])["intervals"][0]["restarted"]

    def test_uptime_that_grows_with_the_clock_is_no_restart(self):
        """A whole-second uptime lags the clock by up to the tolerance."""
        earlier = snap("10:00:00.900000", [], uptime=100)
        later = snap("10:00:10", [], uptime=108)
        interval = merge.merge_snapshots([earlier, later])["intervals"][0]
        assert interval["restarted"] is False

    def test_event_counts_and_lost_digests_are_differenced(self):
        earlier = snap("10:00:00", [], events=(5, 6, 7), lost=2)
        later = snap("11:00:00", [], uptime=4600, events=(15, 26, 37), lost=5)
        interval = merge.merge_snapshots([earlier, later])["intervals"][0]
        assert interval["binary_protocol_executions"] == 10
        assert interval["sql_executes"] == 20
        assert interval["stored_program_statements"] == 30
        assert interval["digest_lost"] == 3

    @pytest.mark.parametrize("missing", ["earlier", "later"])
    def test_missing_event_counts_are_unknown_not_zero(self, missing):
        earlier = snap(
            "10:00:00", [], events=None if missing == "earlier" else (1, 1, 1)
        )
        later = snap(
            "11:00:00",
            [],
            uptime=4600,
            events=None if missing == "later" else (2, 2, 2),
        )
        interval = merge.merge_snapshots([earlier, later])["intervals"][0]
        assert interval["binary_protocol_executions"] is None

    def test_a_different_server_skips_the_interval(self):
        """After a failover, the later counts started at an unknown time."""
        earlier = snap("10:00:00", [digest("d1", 10)])
        later = snap("11:00:00", [digest("d1", 30)], uptime=9000, uuid="uuid-b")
        merged = merge.merge_snapshots([earlier, later])
        assert merged["intervals"][0]["skipped"] == merge.SKIPPED_SERVER_CHANGED
        assert merged["statements"] == []
        assert merged["covered_seconds"] == 0

    def test_the_overflow_row_is_counted_but_is_no_statement(self):
        earlier = snap("10:00:00", [digest(None, 4)])
        later = snap("11:00:00", [digest(None, 10), digest("d1", 1)], uptime=4600)
        merged = merge.merge_snapshots([earlier, later])
        assert merged["intervals"][0]["overflow_calls"] == 6
        assert merged["intervals"][0]["calls"] == 1
        assert [s["digest"] for s in merged["statements"]] == ["d1"]

    def test_a_statement_that_did_not_run_is_left_out(self):
        earlier = snap("10:00:00", [digest("d1", 10)])
        later = snap("11:00:00", [digest("d1", 10)], uptime=4600)
        assert merge.merge_snapshots([earlier, later])["statements"] == []

    def test_the_same_digest_in_two_schemas_is_two_statements(self):
        crm = {**digest("d1", 5), "schema": "crm"}
        earlier = snap("10:00:00", [digest("d1", 1), {**crm, "calls": 1}])
        later = snap("11:00:00", [digest("d1", 3), crm], uptime=4600)
        merged = merge.merge_snapshots([earlier, later])
        assert sorted(
            (s["schema"], s["intervals"][0]["calls"]) for s in merged["statements"]
        ) == [("crm", 4), ("shop", 2)]

    def test_failed_and_postgres_snapshots_are_skipped(self):
        failed = {**snap("10:30:00", []), "status": capture.STATUS_FAILED}
        postgres = {**snap("10:45:00", [digest("d9", 99)]), "engine": "postgres"}
        merged = merge.merge_snapshots(
            [snap("10:00:00", []), failed, postgres, snap("11:00:00", [], uptime=4600)]
        )
        assert merged["usable_snapshots"] == 2
        assert merged["failed_snapshots"] == 2
        assert len(merged["intervals"]) == 1

    def test_one_usable_snapshot_is_not_enough(self):
        merged = merge.merge_snapshots([snap("10:00:00", [])])
        assert merged["usable"] is False
        assert "two are the minimum" in merged["reason"]


# ---------------------------------------------------------------------------
# bundle
# ---------------------------------------------------------------------------

SCHEMA = {
    "engine": "mysql",
    "databases": ["shop", "crm"],
    "read_at": "2026-11-26T12:00:00+00:00",
    "tables": [
        {
            "schema": "shop",
            "name": "orders",
            "create": "CREATE TABLE `orders` (id int)",
        },
        {"schema": "shop", "name": "items", "create": "CREATE TABLE `items` (id int);"},
        {"schema": "crm", "name": "leads", "create": "CREATE TABLE `leads` (id int)"},
    ],
    "failed": [],
}


def merged_with(*texts, cut=(), intervals=None):
    statements = []
    for n, text in enumerate(texts):
        statements.append(
            {
                "schema": "shop" if n % 2 == 0 else None,
                "digest": f"d{n}",
                "text": text,
                "possibly_cut": text in cut,
                "intervals": [
                    {
                        "end": "2026-11-26T11:00:00.250000+00:00",
                        "calls": 10 + n,
                        "timer_wait_ps": 2_500_000 * (n + 1),
                        "rows_sent": 3,
                        "rows_examined": 4,
                    }
                ],
            }
        )
    return {
        "usable": True,
        "engine": "mysql",
        "snapshots": 2,
        "usable_snapshots": 2,
        "failed_snapshots": 0,
        "start": "2026-11-26T10:00:00+00:00",
        "end": "2026-11-26T11:00:00+00:00",
        "covered_seconds": 3600,
        "server": {"version": "8.0.46"},
        "server_uuid": "uuid-a",
        "settings": {"max_digest_length": 1024},
        "intervals": intervals
        or [
            {
                "start": "2026-11-26T10:00:00+00:00",
                "end": "2026-11-26T11:00:00+00:00",
                "seconds": 3600,
                "restarted": False,
                "skipped": None,
                "calls": 100,
                "overflow_calls": 0,
                "digest_lost": 0,
                "binary_protocol_executions": 0,
                "sql_executes": 0,
                "stored_program_statements": 0,
            }
        ],
        "statements": statements,
    }


def interval(**overrides):
    base = merged_with()["intervals"][0]
    return {**base, **overrides}


class TestStatementFilters:
    def split(self, *texts, cut=()):
        merged = merged_with(*texts, cut=cut)
        return bundle.split_statements(
            merged["statements"], bundle.captured_tables(SCHEMA)
        )

    def split_one(self, text, schema, tables=SCHEMA):
        statement = {**merged_with(text)["statements"][0], "schema": schema}
        return bundle.split_statements([statement], bundle.captured_tables(tables))

    @pytest.mark.parametrize(
        "text",
        [
            "SELECT * FROM `orders`",
            "INSERT INTO `orders` VALUES (...) /* , ... */",
            "UPDATE `orders` SET STATUS = ?",
            "DELETE FROM `orders` WHERE `id` = ?",
            "REPLACE INTO `orders` VALUES (...)",
        ],
    )
    def test_each_plannable_kind_is_kept(self, text):
        included, excluded = self.split(text)
        assert [s["text"] for s in included] == [text]

    @pytest.mark.parametrize(
        "text",
        ["SHOW CREATE TABLE `orders`", "EXECUTE `s` USING @?", "CALL `bump` (?)"],
    )
    def test_any_other_kind_is_left_out(self, text):
        included, excluded = self.split(text)
        assert included == []
        assert excluded[0]["excluded_reason"] == bundle.EXCLUDED_KIND

    def test_a_statement_naming_no_captured_table_is_left_out(self):
        included, excluded = self.split("SELECT * FROM `performance_schema` . `x`")
        assert excluded[0]["excluded_reason"] == bundle.EXCLUDED_NO_TABLE

    def test_a_table_in_another_captured_database_counts(self):
        included, _ = self.split("SELECT * FROM `crm` . `leads`")
        assert len(included) == 1

    def test_tables_are_known_by_database_and_name(self):
        assert bundle.captured_tables(SCHEMA) == {
            ("shop", "orders"),
            ("shop", "items"),
            ("crm", "leads"),
        }

    def test_a_qualified_name_in_another_database_is_left_out(self):
        """Catches `other` . `leads` kept because crm.leads was captured.

        The statement ran in crm, so `leads` alone would count there.
        """
        included, excluded = self.split_one("SELECT * FROM `other` . `leads`", "crm")
        assert included == []
        assert excluded[0]["excluded_reason"] == bundle.EXCLUDED_NO_TABLE

    def test_an_unqualified_name_counts_in_its_default_database_only(self):
        """Catches `leads` kept when the statement ran in shop, not crm."""
        kept, _ = self.split_one("SELECT * FROM `leads`", "crm")
        left, excluded = self.split_one("SELECT * FROM `leads`", "shop")
        assert len(kept) == 1
        assert left == []
        assert excluded[0]["excluded_reason"] == bundle.EXCLUDED_NO_TABLE

    def test_names_match_whatever_their_case(self):
        """Catches a table captured as Orders that no statement can match."""
        tables = {"tables": [{"schema": "Shop", "name": "Orders", "create": "CREATE"}]}
        unqualified, _ = self.split_one("SELECT * FROM `Orders`", "Shop", tables)
        qualified, _ = self.split_one("SELECT * FROM `Shop` . `Orders`", None, tables)
        assert len(unqualified) == 1
        assert len(qualified) == 1

    def test_a_query_in_parentheses_is_kept(self):
        """Catches (SELECT ...) UNION (SELECT ...), which MySQL needs for a
        LIMIT in one branch, left out as an unknown kind."""
        text = (
            "( SELECT * FROM `orders` ORDER BY `id` LIMIT ? ) UNION "
            "( SELECT * FROM `orders` ORDER BY `id` DESC LIMIT ? )"
        )
        included, _ = self.split(text)
        assert [s["text"] for s in included] == [text]

    def test_a_quoted_name_is_one_name(self):
        """Catches `order-items` split into order and items, which names no
        captured table."""
        tables = {"tables": [{"schema": "shop", "name": "order-items"}]}
        included, _ = self.split_one("SELECT * FROM `order-items`", "shop", tables)
        assert len(included) == 1

    def test_a_quoted_name_matches_only_whole(self):
        """Catches `order-items` kept because a table named items was captured."""
        tables = {"tables": [{"schema": "shop", "name": "items"}]}
        included, excluded = self.split_one(
            "SELECT * FROM `order-items`", "shop", tables
        )
        assert included == []
        assert excluded[0]["excluded_reason"] == bundle.EXCLUDED_NO_TABLE

    def test_an_unquoted_name_can_start_with_a_digit(self):
        """Catches 2024_orders, a valid unquoted MySQL name, read as orders."""
        tables = {"tables": [{"schema": "shop", "name": "2024_orders"}]}
        assert bundle.names_a_captured_table(
            "SELECT * FROM 2024_orders", "shop", bundle.captured_tables(tables)
        )
        other = {"tables": [{"schema": "shop", "name": "_orders"}]}
        assert not bundle.names_a_captured_table(
            "SELECT * FROM 2024_orders", "shop", bundle.captured_tables(other)
        )

    def test_a_possibly_cut_text_is_left_out_before_the_table_check(self):
        """A cut can remove the table's name, so the cut is the reason."""
        text = "SELECT `id` , `customer_id` , `status` , `note`"
        included, excluded = self.split(text, cut=(text,))
        assert excluded[0]["excluded_reason"] == bundle.EXCLUDED_CUT


class TestWorkloadCsv:
    def test_the_header_is_the_query_log_columns(self):
        text = bundle.render_workload_csv([])
        assert text == (
            "timestamp,schema,query,times_called,total_query_time_us,"
            "rows_sent,rows_examined\n"
        )

    def test_each_interval_is_a_row(self):
        merged = merged_with(
            "SELECT * FROM `orders` WHERE `a` IN (...)", "SELECT * FROM `items`"
        )
        rows = list(
            csv.DictReader(
                io.StringIO(bundle.render_workload_csv(merged["statements"]))
            )
        )
        assert rows == [
            {
                "timestamp": "2026-11-26T11:00:00.250000Z",
                "schema": "shop",
                "query": "SELECT * FROM `orders` WHERE `a` IN (...)",
                "times_called": "10",
                "total_query_time_us": "2.500",
                "rows_sent": "3",
                "rows_examined": "4",
            },
            {
                "timestamp": "2026-11-26T11:00:00.250000Z",
                "schema": "",
                "query": "SELECT * FROM `items`",
                "times_called": "11",
                "total_query_time_us": "5.000",
                "rows_sent": "3",
                "rows_examined": "4",
            },
        ]


class TestSchemaSql:
    def test_each_database_is_used_before_its_tables(self):
        text = bundle.render_schema_sql(SCHEMA)
        body = text.split("\n\n", 1)[1]
        assert body == (
            "USE `shop`;\n\n"
            "CREATE TABLE `orders` (id int);\n\n"
            "CREATE TABLE `items` (id int);\n\n"
            "USE `crm`;\n\n"
            "CREATE TABLE `leads` (id int);\n"
        )

    def test_the_next_auto_increment_value_is_left_out(self):
        """Catches the table's next id, a number from the rows, in schema.sql."""
        create = (
            "CREATE TABLE `orders` (\n"
            "  `id` int NOT NULL AUTO_INCREMENT,\n"
            "  PRIMARY KEY (`id`)\n"
            ") ENGINE=InnoDB AUTO_INCREMENT=3001 DEFAULT CHARSET=utf8mb4"
        )
        schema = {"tables": [{"schema": "shop", "name": "orders", "create": create}]}
        text = bundle.render_schema_sql(schema)
        assert "  `id` int NOT NULL AUTO_INCREMENT,\n" in text
        assert ") ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;\n" in text
        assert "3001" not in text


class TestCoverage:
    def test_counts_cover_the_intervals_that_were_not_skipped(self):
        merged = merged_with(
            intervals=[
                interval(
                    calls=10,
                    overflow_calls=1,
                    digest_lost=2,
                    binary_protocol_executions=3,
                    sql_executes=4,
                    stored_program_statements=5,
                    restarted=True,
                ),
                interval(
                    calls=20,
                    overflow_calls=10,
                    digest_lost=20,
                    binary_protocol_executions=30,
                    sql_executes=40,
                    stored_program_statements=50,
                ),
                interval(
                    skipped="server_changed",
                    calls=999,
                    overflow_calls=999,
                    digest_lost=None,
                    binary_protocol_executions=None,
                    sql_executes=None,
                    stored_program_statements=None,
                ),
            ]
        )
        coverage = bundle.render_coverage(merged, [])
        assert coverage == {
            "schema_version": 1,
            "engine": "mysql",
            "intervals": 3,
            "skipped_intervals": 1,
            "server_restarts": 1,
            "digest_calls": 30,
            "overflow_calls": 11,
            "digest_lost": 22,
            "intervals_without_event_counts": 0,
            "binary_protocol_executions": 33,
            "sql_executes": 44,
            "stored_program_statements": 55,
            "excluded": {},
        }

    def test_an_interval_without_event_counts_is_counted(self):
        merged = merged_with(intervals=[interval(sql_executes=None)])
        assert bundle.render_coverage(merged, [])["intervals_without_event_counts"] == 1

    def test_exclusions_are_counted_by_reason(self):
        merged = merged_with("SHOW TABLES", "CALL `p` ()", "SELECT * FROM `x`")
        _, excluded = bundle.split_statements(
            merged["statements"], bundle.captured_tables(SCHEMA)
        )
        assert bundle.render_coverage(merged, excluded)["excluded"] == {
            bundle.EXCLUDED_NO_TABLE: {"statements": 1, "calls": 12},
            bundle.EXCLUDED_KIND: {"statements": 2, "calls": 21},
        }


class TestCaveats:
    def caveat_codes(self, coverage_overrides, schema=SCHEMA):
        coverage = {
            **bundle.render_coverage(merged_with(), []),
            **coverage_overrides,
        }
        notes = bundle.caveats(merged_with(), schema, coverage)
        return [note.split(":")[0] for note in notes]

    def test_a_clean_capture_has_no_caveat(self):
        assert self.caveat_codes({}) == []

    @pytest.mark.parametrize(
        "overrides, code",
        [
            ({"overflow_calls": 3}, "W222 digest_table_full"),
            ({"digest_lost": 3}, "W222 digest_table_full"),
            ({"binary_protocol_executions": 1}, "W223 statements_without_digest"),
            ({"sql_executes": 1}, "W223 statements_without_digest"),
            ({"stored_program_statements": 1}, "W223 statements_without_digest"),
            (
                {"excluded": {bundle.EXCLUDED_CUT: {"statements": 1, "calls": 2}}},
                "W224 digest_text_cut",
            ),
            ({"server_restarts": 1}, "W225 server_restarted"),
            ({"skipped_intervals": 1}, "W226 server_changed"),
            ({"intervals_without_event_counts": 1}, "W210 statement_read_failed"),
        ],
    )
    def test_each_condition_has_its_caveat(self, overrides, code):
        assert self.caveat_codes(overrides) == [code]

    def test_untimed_instruments_have_their_caveat(self):
        """Catches W227, reported only at init, missing from the bundle."""
        merged = {
            **merged_with(),
            "untimed_instruments": ["statement/sql/insert", "statement/sql/select"],
        }
        coverage = bundle.render_coverage(merged, [])
        assert bundle.caveats(merged, SCHEMA, coverage) == [
            "W227 statement_timing_off: when init ran, the instruments "
            "statement/sql/insert, statement/sql/select counted statements but "
            "did not time them, so the total time in workload.csv of the "
            "statements they count is 0, or covers only the time after timing "
            "was turned on."
        ]

    def test_an_unreadable_table_is_named(self):
        schema = {
            **SCHEMA,
            "failed": [{"schema": "shop", "name": "secret_t", "error": "x"}],
        }
        coverage = bundle.render_coverage(merged_with(), [])
        notes = bundle.caveats(merged_with(), schema, coverage)
        assert notes == [
            "SHOW CREATE TABLE failed for 1 tables, so schema.sql leaves them "
            "out: shop.secret_t."
        ]


class TestWriteBundle:
    def test_writes_exactly_the_bundle_files(self, tmp_path):
        merged = merged_with("SELECT * FROM `orders`")
        bundle.write_bundle(tmp_path, merged, SCHEMA, "9.9.9", "finalize")
        assert sorted(p.name for p in tmp_path.iterdir()) == sorted(bundle.FILES)

    def test_the_manifest_names_no_server(self, tmp_path):
        """The server_uuid names the directory only."""
        merged = merged_with("SELECT * FROM `orders`")
        bundle.write_bundle(tmp_path, merged, SCHEMA, "9.9.9", "init")
        manifest = json.loads((tmp_path / "manifest.json").read_text())
        assert "uuid-a" not in json.dumps(manifest)
        assert manifest["schema"]["source"] == "init"
        assert manifest["collector_version"] == "9.9.9"

    def test_the_manifest_holds_the_window_settings_and_intervals(self):
        """Catches a manifest that no longer says what the capture covered."""
        merged = merged_with("SELECT * FROM `orders`")
        manifest = bundle.render_manifest(merged, SCHEMA, "9.9.9", "finalize")
        assert manifest["capture"] == {
            "start": "2026-11-26T10:00:00+00:00",
            "end": "2026-11-26T11:00:00+00:00",
            "covered_seconds": 3600,
            "snapshots": 2,
            "usable_snapshots": 2,
            "failed_snapshots": 0,
        }
        assert manifest["performance_schema"] == {"max_digest_length": 1024}
        assert manifest["intervals"] == [
            {
                "start": "2026-11-26T10:00:00+00:00",
                "end": "2026-11-26T11:00:00+00:00",
                "seconds": 3600,
                "calls": 100,
                "skipped": None,
            }
        ]

    def test_the_directory_name_is_stable_for_one_capture(self):
        a = bundle.bundle_dir_name(merged_with())
        assert a == bundle.bundle_dir_name(merged_with())
        assert a != bundle.bundle_dir_name({**merged_with(), "server_uuid": "uuid-b"})
        assert a.startswith("workload-")


# ---------------------------------------------------------------------------
# commands
# ---------------------------------------------------------------------------


def config(workload=None, database="shop"):
    workload = workload or WorkloadConfig(enabled=True)
    return SimpleNamespace(
        engine="mysql",
        mysql=MySQLConfig(database=database, workload=workload),
    )


def args(command, session, **flags):
    return SimpleNamespace(workload_command=command, session=str(session), **flags)


def live_server(read_only=0, performance_schema=1, instruments=None, server=None):
    """One fake that answers the probe, the schema read and a snapshot."""
    variables = {
        **VARIABLES,
        "read_only": read_only,
        "performance_schema": performance_schema,
    }
    head = {
        "now": "2026-11-26 12:00:00",
        "uptime": "100",
        "digest_lost": "0",
        "server_uuid": "uuid-a",
        "version": "8.0.46",
        "max_digest_length": 1024,
        "ps_max_digest_length": 1024,
        "digests_size": 10000,
    }
    return MySQLFakeConnection(
        [
            # Before the probe's marker, which the snapshot's query also holds.
            ("UTC_TIMESTAMP(6)", [head]),
            ("@@version_comment", server or SERVER),
            ("@@performance_schema AS performance_schema", [variables]),
            ("setup_consumers", CONSUMERS),
            ("setup_instruments", instruments or INSTRUMENTS),
            ("COUNT(*) AS digests", [{"digests": 5, "overflow": 0}]),
            ("'Performance_schema_digest_lost'", [{"value": "0"}]),
            ("information_schema.tables", [{"db": "shop", "name": "orders"}]),
            (
                "SHOW CREATE TABLE",
                [{"Table": "orders", "Create Table": "CREATE TABLE `orders` (id int)"}],
            ),
            ("events_statements_summary_by_digest", DIGESTS),
            ("summary_global_by_event_name", []),
        ]
    )


@pytest.fixture
def logger(mocker):
    return mocker.Mock()


class TestCommands:
    def test_a_disabled_mysql_workload_names_its_section(self, logger, tmp_path):
        code = handle_workload(
            args("init", tmp_path / "s"), config(WorkloadConfig(enabled=False)), logger
        )
        assert code == mysql_cli.EXIT_USAGE
        assert "mysql.workload.enabled" in logger.error.call_args[0][0]

    @pytest.mark.parametrize(
        "workload",
        [
            # capture_log reads the slow log; log_fdw is PostgreSQL's source.
            WorkloadConfig(
                enabled=True, capture_log=True, capture_log_source="log_fdw"
            ),
            # distributions reads histograms; the planner hashes their values.
            WorkloadConfig(
                enabled=True,
                distributions_by_column=["status"],
                distributions_hash_values=True,
            ),
        ],
    )
    def test_settings_mysql_does_not_support_are_refused(
        self, workload, logger, tmp_path, mocker
    ):
        connect = mocker.patch.object(capture, "connect")
        code = handle_workload(args("init", tmp_path / "s"), config(workload), logger)
        assert code == mysql_cli.EXIT_USAGE
        connect.assert_not_called()

    def test_init_creates_the_session(self, logger, tmp_path, mocker):
        mocker.patch.object(capture, "connect", return_value=live_server())
        mocker.patch("planetscale_discovery.workload.cli_workload._print_cron_hint")
        session = tmp_path / "s"
        assert handle_workload(args("init", session), config(), logger) == 0
        store = WorkloadStore(str(session))
        assert store.read_schema()["engine"] == "mysql"
        assert [t["name"] for t in store.read_schema()["tables"]] == ["orders"]
        [path] = store.snapshot_paths()
        with gzip.open(path, "rt") as handle:
            assert json.load(handle)["engine"] == "mysql"

    def test_init_stores_the_untimed_instruments_in_the_baseline(
        self, logger, tmp_path, mocker
    ):
        """Catches the W227 list read at init and lost before finalize."""
        instruments = [
            {"name": i, "enabled": "YES", "timed": "NO" if n == 0 else "YES"}
            for n, i in enumerate(capture.DML_INSTRUMENTS)
        ]
        mocker.patch.object(
            capture, "connect", return_value=live_server(instruments=instruments)
        )
        mocker.patch("planetscale_discovery.workload.cli_workload._print_cron_hint")
        session = tmp_path / "s"
        assert handle_workload(args("init", session), config(), logger) == 0
        [path] = WorkloadStore(str(session)).snapshot_paths()
        with gzip.open(path, "rt") as handle:
            assert json.load(handle)["untimed_instruments"] == ["statement/sql/select"]

    def test_vtgate_creates_no_session(self, logger, tmp_path, mocker):
        """Catches a capture of one shard through vtgate."""
        server = [{"version": "8.0.40-Vitess", "version_comment": ""}]
        mocker.patch.object(capture, "connect", return_value=live_server(server=server))
        session = tmp_path / "s"
        code = handle_workload(args("init", session), config(), logger)
        assert code == mysql_cli.EXIT_CAPABILITY
        assert not WorkloadStore(str(session)).exists()
        assert "E115 vtgate" in logger.error.call_args_list[0][0][0]

    def test_a_fatal_probe_creates_no_session(self, logger, tmp_path, mocker):
        mocker.patch.object(
            capture, "connect", return_value=live_server(performance_schema=0)
        )
        session = tmp_path / "s"
        code = handle_workload(args("init", session), config(), logger)
        assert code == mysql_cli.EXIT_CAPABILITY
        assert not WorkloadStore(str(session)).exists()
        assert "E112 performance_schema_off" in logger.error.call_args_list[0][0][0]

    def test_a_failed_baseline_creates_no_session(self, logger, tmp_path, mocker):
        server = live_server()
        server.handlers.insert(0, ("sum_timer_wait AS timer_wait", Exception("denied")))
        mocker.patch.object(capture, "connect", return_value=server)
        session = tmp_path / "s"
        code = handle_workload(args("init", session), config(), logger)
        assert code == mysql_cli.EXIT_CAPABILITY
        assert not WorkloadStore(str(session)).exists()

    def test_a_read_only_server_needs_allow_replica(self, logger, tmp_path, mocker):
        mocker.patch.object(capture, "connect", return_value=live_server(read_only=1))
        mocker.patch("planetscale_discovery.workload.cli_workload._print_cron_hint")
        session = tmp_path / "s"
        code = handle_workload(args("init", session), config(), logger)
        assert code == mysql_cli.EXIT_CAPABILITY
        assert not WorkloadStore(str(session)).exists()

        mocker.patch.object(capture, "connect", return_value=live_server(read_only=1))
        code = handle_workload(
            args("init", session, allow_replica=True), config(), logger
        )
        assert code == 0

    def test_cleanup_connects_to_nothing(self, logger, tmp_path, mocker):
        connect = mocker.patch.object(capture, "connect")
        code = handle_workload(
            args("init", tmp_path / "s", cleanup=True), config(), logger
        )
        assert code == 0
        connect.assert_not_called()

    def test_check_exits_5_on_a_fatal_probe(self, logger, tmp_path, mocker, capsys):
        mocker.patch.object(
            capture, "connect", return_value=live_server(performance_schema=0)
        )
        code = handle_workload(args("init", None, check=True), config(), logger)
        assert code == mysql_cli.EXIT_CAPABILITY
        assert "performance_schema_off" in capsys.readouterr().out

    def test_collect_needs_a_session(self, logger, tmp_path):
        code = handle_workload(args("collect", tmp_path / "none"), config(), logger)
        assert code == mysql_cli.EXIT_NO_SESSION

    def _session(self, tmp_path, mocker):
        mocker.patch.object(capture, "connect", return_value=live_server())
        mocker.patch("planetscale_discovery.workload.cli_workload._print_cron_hint")
        session = tmp_path / "s"
        handle_workload(args("init", session), config(), mocker.Mock())
        return session

    def test_collect_adds_a_snapshot(self, logger, tmp_path, mocker):
        session = self._session(tmp_path, mocker)
        mocker.patch.object(capture, "connect", return_value=live_server())
        assert handle_workload(args("collect", session), config(), logger) == 0
        assert len(WorkloadStore(str(session)).snapshot_paths()) == 2

    def test_a_failed_snapshot_is_stored_and_exits_1(self, logger, tmp_path, mocker):
        session = self._session(tmp_path, mocker)
        mocker.patch.object(
            capture,
            "connect",
            return_value=snapshot_server(digest_error=Exception("denied")),
        )
        assert handle_workload(args("collect", session), config(), logger) == 1
        assert len(WorkloadStore(str(session)).snapshot_paths()) == 2

    def test_collect_stops_at_the_snapshot_cap(self, logger, tmp_path, mocker):
        session = self._session(tmp_path, mocker)
        connect = mocker.patch.object(capture, "connect")
        workload = WorkloadConfig(enabled=True, max_snapshots=1)
        code = handle_workload(args("collect", session), config(workload), logger)
        assert code == mysql_cli.EXIT_CAP_REACHED
        connect.assert_not_called()

    def test_collect_stops_at_the_session_size_cap(self, logger, tmp_path, mocker):
        """Catches a multi-day cron capture growing past max_session_mb."""
        session = self._session(tmp_path, mocker)
        connect = mocker.patch.object(capture, "connect")
        mocker.patch.object(WorkloadStore, "total_bytes", return_value=2 * 1024**2)
        workload = WorkloadConfig(enabled=True, max_session_mb=2)
        code = handle_workload(args("collect", session), config(workload), logger)
        assert code == mysql_cli.EXIT_CAP_REACHED
        connect.assert_not_called()

    def test_init_keeps_an_existing_session_without_force(
        self, logger, tmp_path, mocker
    ):
        """Catches init replacing a capture in progress."""
        session = self._session(tmp_path, mocker)
        before = WorkloadStore(str(session)).snapshot_paths()
        connect = mocker.patch.object(capture, "connect")
        code = handle_workload(args("init", session), config(), logger)
        assert code == mysql_cli.EXIT_USAGE
        connect.assert_not_called()
        assert WorkloadStore(str(session)).snapshot_paths() == before

    def test_init_needs_a_session_or_check(self, logger, mocker):
        """Catches init connecting with nowhere to write."""
        connect = mocker.patch.object(capture, "connect")
        code = handle_workload(
            SimpleNamespace(workload_command="init", session=None), config(), logger
        )
        assert code == mysql_cli.EXIT_USAGE
        connect.assert_not_called()

    def test_finalize_needs_two_snapshots(self, logger, tmp_path, mocker):
        session = self._session(tmp_path, mocker)
        code = handle_workload(args("finalize", session, out=None), config(), logger)
        assert code == mysql_cli.EXIT_USAGE

    def test_finalize_without_a_connection_uses_the_init_schema(
        self, logger, tmp_path, mocker
    ):
        session = self._session(tmp_path, mocker)
        mocker.patch.object(capture, "connect", return_value=live_server())
        handle_workload(args("collect", session), config(), logger)
        mocker.patch.object(capture, "connect", side_effect=ConnectionError("down"))
        out = tmp_path / "bundle"
        code = handle_workload(
            args("finalize", session, out=str(out)), config(), logger
        )
        assert code == 0
        manifest = json.loads((out / "manifest.json").read_text())
        assert manifest["schema"]["source"] == "init"
        assert "CREATE TABLE `orders`" in (out / "schema.sql").read_text()

    def test_a_postgres_session_refuses_a_mysql_config(self, logger, tmp_path, mocker):
        mocker.patch.object(capture, "connect", return_value=live_server())
        store = WorkloadStore(str(tmp_path / "s"))
        store.create()
        store.write_schema({"table_analysis": []})
        code = handle_workload(args("collect", tmp_path / "s"), config(), logger)
        assert code == mysql_cli.EXIT_USAGE
        assert "holds a postgres capture" in logger.error.call_args[0][0]

    def test_a_mysql_session_refuses_a_postgres_config(self, logger, tmp_path):
        store = WorkloadStore(str(tmp_path / "s"))
        store.create()
        store.write_schema({"engine": "mysql"})
        postgres = SimpleNamespace(
            engine="postgres",
            database=SimpleNamespace(workload=WorkloadConfig(enabled=True)),
        )
        code = handle_workload(args("finalize", tmp_path / "s"), postgres, logger)
        assert code == mysql_cli.EXIT_USAGE
        assert "holds a mysql capture" in logger.error.call_args[0][0]

    def test_the_databases_come_from_schemas_then_the_database(self):
        assert mysql_cli.configured_databases(
            config(WorkloadConfig(enabled=True, schemas=["a", "b"])),
            WorkloadConfig(schemas=["a", "b"]),
        ) == ["a", "b"]
        assert mysql_cli.configured_databases(config(), WorkloadConfig()) == ["shop"]
        assert (
            mysql_cli.configured_databases(config(database=""), WorkloadConfig()) == []
        )


class TestConfig:
    def test_mysql_workload_is_read_from_the_mysql_section(self):
        from planetscale_discovery.config.config_manager import ConfigManager

        parsed = ConfigManager()._parse_config_dict(
            {
                "engine": "mysql",
                "mysql": {
                    "host": "db",
                    "workload": {
                        "enabled": True,
                        "schemas": ["shop"],
                        "max_snapshots": 7,
                    },
                },
            }
        )
        assert parsed.mysql.workload.enabled is True
        assert parsed.mysql.workload.schemas == ["shop"]
        assert parsed.mysql.workload.max_snapshots == 7
        assert parsed.database.workload.enabled is False

    def test_mysql_distributions_must_be_a_mapping(self):
        from planetscale_discovery.config.config_manager import ConfigManager

        with pytest.raises(ValueError, match="mysql.workload.distributions"):
            ConfigManager()._parse_config_dict(
                {"mysql": {"workload": {"distributions": ["a"]}}}
            )


class TestUnreadableSettings:
    def test_init_stops_with_5_and_no_traceback(self, logger, tmp_path, mocker):
        """MariaDB has no @@server_uuid, so the first read fails."""
        server = MySQLFakeConnection(
            [
                ("@@version_comment", SERVER),
                (
                    "@@performance_schema AS performance_schema",
                    Exception("Unknown system variable 'server_uuid'"),
                ),
            ]
        )
        mocker.patch.object(capture, "connect", return_value=server)
        session = tmp_path / "s"
        code = handle_workload(args("init", session), config(), logger)
        assert code == mysql_cli.EXIT_CAPABILITY
        assert not WorkloadStore(str(session)).exists()
        assert "MariaDB is not supported" in logger.error.call_args[0][0]

    def test_check_stops_with_5(self, logger, mocker):
        server = MySQLFakeConnection(
            [("@@performance_schema AS performance_schema", Exception("boom"))]
        )
        mocker.patch.object(capture, "connect", return_value=server)
        code = handle_workload(args("init", None, check=True), config(), logger)
        assert code == mysql_cli.EXIT_CAPABILITY
