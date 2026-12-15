"""manifest.json records how a capture was taken.

Its shape is fixed by the tool that reads it, so these tests assert the contract
rather than this repository's preferences: the exact key set, the types, and the
per-interval timing that a reader cannot reconstruct from the other files.

It deliberately holds no findings. Counts of what the capture contains are
readable from the files the planner reads, and duplicating them here would give
a consumer two sources that can disagree. The ``log`` block is the one addition
to the timing: how the query log's reads covered the window, which no other
file records.
"""

import json

from planetscale_discovery.workload.bundle import (
    MANIFEST_SCHEMA_VERSION,
    render_manifest,
    write_bundle,
)
from planetscale_discovery.workload.bundle_burst import log_reads
from planetscale_discovery.workload.merge import merge_snapshots

from .test_workload_bundle import SCHEMA, merged, stmt
from .test_workload_burst_collector import STATEMENT_ROW, _collect_live_rows

SERVER = {"database": "app", "database_oid": 1, "version_num": 170000}
TOP_LEVEL_KEYS = {
    "schema_version",
    "capture_id",
    "generated_at",
    "discovery_version",
    "window",
    "intervals",
    "intervals_skipped",
    "resets_observed",
    "capped",
    "pgss",
}
# write_bundle adds how the query log covered the window.
WRITTEN_KEYS = TOP_LEVEL_KEYS | {"log"}


def row(calls, queryid="q1"):
    return {
        "userid": 10,
        "dbid": 1,
        "queryid": queryid,
        "toplevel": True,
        "query": "SELECT $1 FROM orders",
        "query_kind": "SELECT",
        "counters": {"calls": calls, "total_exec_time": calls * 2.0, "rows": calls},
    }


def snap(at, calls, dealloc=0.0, pgss_max=5000, warnings=()):
    return {
        "status": "ok",
        "captured_at_server": at,
        "server": SERVER,
        "statements": [row(calls)],
        "tables": [],
        "indexes": [],
        "warnings": list(warnings),
        "pgss": {"max": pgss_max, "dealloc": dealloc},
    }


def three_hours():
    return merge_snapshots(
        [
            snap("2026-08-25 10:00:00+00:00", 1000),
            snap("2026-08-25 11:00:00+00:00", 1500),
            snap("2026-08-25 12:00:00+00:00", 1800),
        ]
    )


class TestTheContract:
    def test_the_key_set_is_exactly_what_the_consumer_reads(self):
        manifest = render_manifest(three_hours(), "2.0.0")
        assert set(manifest) == TOP_LEVEL_KEYS

    def test_the_schema_version_is_declared(self):
        assert render_manifest(three_hours(), "2.0.0")["schema_version"] == (
            MANIFEST_SCHEMA_VERSION
        )

    def test_it_carries_no_findings(self):
        """Caveats, cardinality and prose belong to the files, not here."""
        manifest = render_manifest(three_hours(), "2.0.0")
        for absent in ("caveats", "not_produced", "cardinality", "statements"):
            assert absent not in manifest

    def test_the_collector_version_is_recorded(self):
        assert render_manifest(three_hours(), "2.0.0")["discovery_version"] == "2.0.0"


class TestTheWindow:
    def test_it_spans_the_first_and_last_snapshot(self):
        window = render_manifest(three_hours(), "t")["window"]
        assert window["start"] == "2026-08-25 10:00:00+00:00"
        assert window["end"] == "2026-08-25 12:00:00+00:00"

    def test_the_zone_is_named(self):
        assert render_manifest(three_hours(), "t")["window"]["tz"] == "UTC"


class TestTheIntervals:
    def test_one_entry_per_measured_interval(self):
        assert len(render_manifest(three_hours(), "t")["intervals"]) == 2

    def test_each_carries_its_own_call_count(self):
        """500 then 300, which no other file in the bundle records."""
        intervals = render_manifest(three_hours(), "t")["intervals"]
        assert [i["calls"] for i in intervals] == [500, 300]

    def test_each_carries_its_own_bounds(self):
        first = render_manifest(three_hours(), "t")["intervals"][0]
        assert first["start"] == "2026-08-25 10:00:00+00:00"
        assert first["end"] == "2026-08-25 11:00:00+00:00"

    def test_a_quiet_interval_is_reported_as_zero(self):
        """A gap in the traffic, which the total alone would hide."""
        merged_result = merge_snapshots(
            [
                snap("2026-08-25 10:00:00+00:00", 1000),
                snap("2026-08-25 11:00:00+00:00", 1000),
                snap("2026-08-25 12:00:00+00:00", 1400),
            ]
        )
        assert [
            i["calls"] for i in render_manifest(merged_result, "t")["intervals"]
        ] == [
            0,
            400,
        ]

    def test_an_interval_the_clock_disordered_is_listed_separately(self):
        merged_result = merge_snapshots(
            [
                snap("2026-08-25 10:00:00+00:00", 1000),
                snap("2026-08-25 09:00:00+00:00", 1500),
                snap("2026-08-25 11:00:00+00:00", 1800),
            ]
        )
        manifest = render_manifest(merged_result, "t")
        assert len(manifest["intervals_skipped"]) == 1
        assert "start" in manifest["intervals_skipped"][0]
        assert manifest["intervals_skipped"][0]["reason"]


class TestPgssState:
    def test_the_capacity_is_reported(self):
        assert render_manifest(three_hours(), "t")["pgss"]["max"] == 5000

    def test_eviction_during_the_window_is_reported(self):
        merged_result = merge_snapshots(
            [
                snap("2026-08-25 10:00:00+00:00", 1000, dealloc=0.0),
                snap("2026-08-25 11:00:00+00:00", 1500, dealloc=12.0),
            ]
        )
        assert render_manifest(merged_result, "t")["pgss"]["evicted"] is True

    def test_eviction_before_the_window_is_not_this_capture_s_problem(self):
        """A server that evicted last month lost nothing from this result."""
        merged_result = merge_snapshots(
            [
                snap("2026-08-25 10:00:00+00:00", 1000, dealloc=99.0),
                snap("2026-08-25 11:00:00+00:00", 1500, dealloc=99.0),
            ]
        )
        assert render_manifest(merged_result, "t")["pgss"]["evicted"] is False

    def test_a_server_that_cannot_report_it_says_unknown(self):
        """pg_stat_statements_info arrived in PostgreSQL 14."""
        merged_result = merge_snapshots(
            [
                snap("2026-08-25 10:00:00+00:00", 1000, dealloc=None),
                snap("2026-08-25 11:00:00+00:00", 1500, dealloc=None),
            ]
        )
        assert render_manifest(merged_result, "t")["pgss"]["evicted"] is None


class TestCapped:
    def test_it_is_false_when_no_snapshot_hit_the_cap(self):
        assert render_manifest(three_hours(), "t")["capped"] is False

    def test_it_is_true_when_a_snapshot_hit_the_cap(self):
        merged_result = merge_snapshots(
            [
                snap("2026-08-25 10:00:00+00:00", 1000),
                snap(
                    "2026-08-25 11:00:00+00:00",
                    1500,
                    warnings=[{"code": "row_cap_reached", "detail": "20000 rows"}],
                ),
            ]
        )
        assert render_manifest(merged_result, "t")["capped"] is True


class TestItIsWrittenToTheBundle:
    def test_the_file_is_valid_json_with_the_contract_keys(self, tmp_path):
        write_bundle(tmp_path, merged([stmt("a")]), SCHEMA, "2.0.0")
        payload = json.loads((tmp_path / "manifest.json").read_text())
        assert set(payload) == WRITTEN_KEYS

    def test_it_is_owner_only(self, tmp_path):
        write_bundle(tmp_path, merged([stmt("a")]), SCHEMA, "t")
        assert oct((tmp_path / "manifest.json").stat().st_mode)[-3:] == "600"


# The window three_hours() measures, as the server spells it.
WINDOW_START = "2026-08-25 10:00:00+00:00"
WINDOW_END = "2026-08-25 12:00:00+00:00"


def window(start=WINDOW_START, end=WINDOW_END):
    return {"coverage": {"window_start": start, "window_end": end}}


def read(
    start="2026-08-25T10:00:00Z",
    end="2026-08-25T12:00:00Z",
    first="2026-08-25T10:00:05Z",
    last="2026-08-25T11:59:55Z",
    rate=1.0,
    files_read=1,
    skipped=(),
    loss=None,
    source="log_fdw",
):
    """A stored burst as a log_fdw read leaves it: read bounds from the host
    that ran collect, and its first and last statement."""
    burst = {
        "kind": "burst",
        "status": "ok",
        "source": source,
        "window_start": first,
        "window_end": last,
        "sample_rate": rate,
        "files_read": [
            {"file": f"postgresql-{n}.csv", "bytes": 4096, "kept": 12}
            for n in range(files_read)
        ],
        "files_skipped": list(skipped),
        "statements": [],
    }
    if start is not None:
        burst["read_start"], burst["read_end"] = start, end
    if loss is not None:
        burst["loss_summary"] = loss
    return burst


class TestTheLogBlock:
    """manifest.json says how the query log covered the window. It states what
    was read and each known reason the log may be short, and never claims that
    the log holds every statement."""

    def test_a_read_over_the_whole_window_has_no_known_shortfall(self):
        """Catches a shortfall reported for a read that covers the window, with
        its bounds in another spelling than the window's."""
        log = log_reads([read()], window())

        assert log["known_shortfalls"] == []
        assert log["gaps"] == []
        assert log["reads"] == [
            {
                "start": "2026-08-25T10:00:00Z",
                "end": "2026-08-25T12:00:00Z",
                "bounds": "read",
                "source": "log_fdw",
                "sample_rate": 1.0,
                "files_read": 1,
                "files_not_read": 0,
                "records_lost": None,
            }
        ]

    def test_time_between_two_reads_is_a_gap(self):
        """Catches the time between two log_fdw watches read as covered."""
        log = log_reads(
            [
                read(end="2026-08-25T10:10:00Z", last="2026-08-25T10:09:00Z"),
                read(start="2026-08-25T11:00:00Z", first="2026-08-25T11:01:00Z"),
            ],
            window(),
        )

        assert log["gaps"] == [
            {"start": "2026-08-25T10:10:00Z", "end": "2026-08-25T11:00:00Z"}
        ]
        assert log["known_shortfalls"] == ["gap"]

    def test_a_read_that_starts_late_leaves_a_gap_at_the_start(self):
        log = log_reads(
            [read(start="2026-08-25T10:30:00Z", first="2026-08-25T10:31:00Z")],
            window(),
        )

        assert log["gaps"] == [{"start": WINDOW_START, "end": "2026-08-25T10:30:00Z"}]
        assert log["known_shortfalls"] == ["gap"]

    def test_a_read_that_ends_early_leaves_a_gap_at_the_end(self):
        log = log_reads(
            [read(end="2026-08-25T11:30:00Z", last="2026-08-25T11:29:00Z")],
            window(),
        )

        assert log["gaps"] == [{"start": "2026-08-25T11:30:00Z", "end": WINDOW_END}]
        assert log["known_shortfalls"] == ["gap"]

    def test_a_read_inside_another_leaves_no_gap(self):
        """Catches the covered time moved back to the end of a shorter read,
        which makes a gap before the next read."""
        outer = read(end="2026-08-25T11:30:00Z", last="2026-08-25T11:29:00Z")
        inner = read(
            start="2026-08-25T10:30:00Z",
            end="2026-08-25T11:00:00Z",
            first="2026-08-25T10:31:00Z",
            last="2026-08-25T10:59:00Z",
        )
        after = read(start="2026-08-25T11:15:00Z", first="2026-08-25T11:16:00Z")
        log = log_reads([outer, inner, after], window())

        assert log["gaps"] == []
        assert log["known_shortfalls"] == []

    def test_reads_are_listed_and_joined_in_time_order(self):
        """Catches the reads taken in the order they were stored."""
        later = read(start="2026-08-25T11:00:00Z", first="2026-08-25T11:01:00Z")
        earlier = read(end="2026-08-25T11:00:00Z", last="2026-08-25T10:59:00Z")
        log = log_reads([later, earlier], window())

        assert [r["start"] for r in log["reads"]] == [
            "2026-08-25T10:00:00Z",
            "2026-08-25T11:00:00Z",
        ]
        assert log["gaps"] == []

    def test_a_read_that_read_no_file_covers_nothing(self):
        """Catches the watch of a read that found no log file counted as
        covered."""
        log = log_reads([read(files_read=0)], window())

        assert log["gaps"] == [{"start": WINDOW_START, "end": WINDOW_END}]
        assert log["known_shortfalls"] == ["gap"]

    def test_a_sampled_read_is_a_shortfall(self):
        log = log_reads([read(rate=0.25)], window())

        assert log["reads"][0]["sample_rate"] == 0.25
        assert log["known_shortfalls"] == ["sampled"]

    def test_a_read_with_no_rate_is_a_shortfall(self):
        """Catches a missing rate read as a complete log, as coverage.json
        reads it."""
        log = log_reads([read(rate=None)], window())

        assert log["reads"][0]["sample_rate"] is None
        assert log["known_shortfalls"] == ["rate_unknown"]

    def test_a_file_read_has_only_its_statements_as_bounds(self):
        """Catches a file's first and last statement taken as the bounds of
        what it holds, when a quiet start or end cannot be told from a gap."""
        log = log_reads([read(start=None, source="file")], window())

        assert log["reads"][0]["bounds"] == "statements"
        assert log["reads"][0]["start"] == "2026-08-25T10:00:05Z"
        assert log["reads"][0]["end"] == "2026-08-25T11:59:55Z"
        assert log["gaps"] is None
        assert log["known_shortfalls"] == ["bounds_unknown"]

    def test_a_bound_with_no_zone_is_not_compared(self):
        """Catches a timestamp with no offset compared with the window, which
        guesses its zone or fails finalize."""
        try:
            log = log_reads(
                [read(start="2026-08-25 10:00:00", end="2026-08-25 12:00:00")],
                window(),
            )
        except TypeError as error:
            log = {"error": str(error)}

        assert "error" not in log, log
        assert log["reads"][0]["bounds"] == "statements"
        assert log["known_shortfalls"] == ["bounds_unknown"]

    def test_a_file_that_could_not_be_read_is_a_shortfall(self):
        log = log_reads(
            [read(skipped=[{"file": "postgresql-9.csv", "why": "permission denied"}])],
            window(),
        )

        assert log["reads"][0]["files_not_read"] == 1
        assert log["known_shortfalls"] == ["files_not_read"]

    def test_a_file_left_out_on_purpose_is_not_a_shortfall(self):
        """Catches a file that is not a csv log, or that an earlier read took,
        counted as a file that could not be read."""
        skipped = [
            {"file": "postgresql-1.log", "why": "not a csv log"},
            {"file": "postgresql-2.csv", "why": "already read by an earlier burst"},
        ]
        log = log_reads([read(skipped=skipped)], window())

        assert log["reads"][0]["files_not_read"] == 0
        assert log["known_shortfalls"] == []

    def test_lost_pgaudit_records_are_a_shortfall(self):
        """Catches a lost count read from the wrong counter."""
        loss = {
            "dropped": {"COPY": 19},
            "errors": {"42P01": 11},
            "substatements": 13,
            "malformed": 1,
            "incomplete_chunks": 2,
            "array_bytes": 0,
            "skipped": 17,
            "unmatched": 4,
        }
        log = log_reads([read(rate=None, loss=loss)], window())

        assert log["reads"][0]["records_lost"] == 7
        assert log["known_shortfalls"] == ["rate_unknown", "records_lost"]

    def test_records_left_out_on_purpose_are_not_lost(self):
        """Catches other commands, ERROR lines, function bodies and non-audit
        lines counted as lost records."""
        loss = {
            "dropped": {"COPY": 7},
            "errors": {"42P01": 11},
            "substatements": 13,
            "malformed": 0,
            "incomplete_chunks": 0,
            "array_bytes": 0,
            "skipped": 17,
            "unmatched": 0,
        }
        log = log_reads([read(loss=loss)], window())

        assert log["reads"][0]["records_lost"] == 0
        assert log["known_shortfalls"] == []

    def test_no_read_is_a_shortfall(self):
        log = log_reads([], window())

        assert log["reads"] == []
        assert log["gaps"] == [{"start": WINDOW_START, "end": WINDOW_END}]
        assert log["known_shortfalls"] == ["gap", "no_log"]

    def test_an_unreadable_stored_read_is_a_shortfall(self):
        """Catches a stored read that finalize could not open left unnamed, or
        named as no log at all."""
        log = log_reads([{"status": "unreadable", "path": "burst-1.json.gz"}], window())

        assert log["known_shortfalls"] == ["gap", "read_unreadable"]

    def test_a_read_whose_statements_are_outside_counts_by_its_bounds(self):
        """Catches a read placed by its statements only. With the host's clock
        behind the server's, its statements can fall before the window while
        it read the window's first minutes."""
        early = read(
            start="2026-08-25T09:55:00Z",
            end="2026-08-25T10:05:00Z",
            first="2026-08-25T09:56:00Z",
            last="2026-08-25T09:58:00Z",
        )
        log = log_reads([early], window())

        assert [r["start"] for r in log["reads"]] == ["2026-08-25T09:55:00Z"]
        assert log["gaps"] == [{"start": "2026-08-25T10:05:00Z", "end": WINDOW_END}]
        assert log["known_shortfalls"] == ["gap"]

    def test_an_unreadable_read_beside_a_readable_one_is_named(self):
        """Catches a stored read that finalize could not open, left unnamed
        when another read covers the window."""
        log = log_reads(
            [read(), {"status": "unreadable", "path": "burst-2.json.gz"}], window()
        )

        assert log["gaps"] == []
        assert log["known_shortfalls"] == ["read_unreadable"]

    def test_a_loss_count_that_is_not_a_number_is_unknown(self):
        """Catches a stored count of another type, which fails finalize or is
        read as a number."""
        loss = {"malformed": {"x": 1}, "incomplete_chunks": 2, "unmatched": 4}
        try:
            log = log_reads([read(loss=loss)], window())
        except TypeError as error:
            log = {"error": str(error)}

        assert "error" not in log, log
        assert log["reads"][0]["records_lost"] is None

    def test_a_file_the_live_read_skips_on_purpose_is_not_counted(self):
        """Catches the skip reasons here and in the collector drifting apart:
        the burst comes from the collector itself."""
        burst = _collect_live_rows(
            [STATEMENT_ROW],
            log_type="statement",
            since="2023-12-31T23:55:00Z",
            until="2024-01-01T00:05:00Z",
            files=[
                {"file_name": "postgresql.log", "file_size": 5},
                {"file_name": "postgresql.csv", "file_size": 12},
            ],
        )
        log = log_reads(
            [burst],
            window("2023-12-31 23:56:00+00:00", "2024-01-01 00:04:00+00:00"),
        )

        assert [s["file"] for s in burst["files_skipped"]] == ["postgresql.log"]
        assert log["reads"][0]["files_not_read"] == 0
        assert "files_not_read" not in log["known_shortfalls"]

    def test_a_read_outside_the_window_is_not_listed(self):
        outside = read(
            start="2026-08-24T10:00:00Z",
            end="2026-08-24T12:00:00Z",
            first="2026-08-24T10:00:05Z",
            last="2026-08-24T11:59:55Z",
        )
        log = log_reads([read(), outside], window())

        assert len(log["reads"]) == 1
        assert log["known_shortfalls"] == []

    def test_a_window_of_one_instant_has_no_gaps(self):
        """One snapshot measures no window, so there is nothing to cover."""
        log = log_reads([read()], window(end=WINDOW_START))

        assert log["gaps"] is None
        assert log["known_shortfalls"] == ["no_window"]

    def test_write_bundle_describes_the_bursts_it_was_given(self, tmp_path):
        """Catches the manifest written without the capture's bursts."""
        write_bundle(tmp_path, three_hours(), SCHEMA, "t", bursts=[read()])
        payload = json.loads((tmp_path / "manifest.json").read_text())

        assert len(payload["log"]["reads"]) == 1
        assert payload["log"]["known_shortfalls"] == []

    def test_render_manifest_leaves_the_block_out_without_a_log(self):
        """Absence is unknown, never a log that covered nothing."""
        assert "log" not in render_manifest(three_hours(), "t")
