"""Tests for the workload collector, mainly its version-portable column list."""

import hashlib
import json
import re
from unittest.mock import MagicMock

import pytest

from planetscale_discovery.workload.collect import (
    COLUMN_SQL,
    COUNTER_COLUMNS,
    EXCLUDED_SCHEMAS,
    INDEX_SQL,
    TABLE_SQL,
    WorkloadCollector,
    _decode_ndv,
    build_statement_query,
)

# The columns each major actually has, trimmed to what the aliasing decides.
PG12 = [
    "userid",
    "dbid",
    "queryid",
    "query",
    "calls",
    "rows",
    "total_time",
    "min_time",
    "max_time",
    "mean_time",
    "stddev_time",
    "shared_blks_hit",
    "blk_read_time",
    "blk_write_time",
]
PG13 = [
    "userid",
    "dbid",
    "queryid",
    "query",
    "calls",
    "rows",
    "total_exec_time",
    "min_exec_time",
    "max_exec_time",
    "mean_exec_time",
    "plans",
    "total_plan_time",
    "wal_records",
    "wal_bytes",
    "shared_blks_hit",
    "blk_read_time",
]
PG17 = PG13 + ["toplevel", "stats_since", "shared_blk_read_time", "local_blks_hit"]


class TestBuildStatementQuery:
    def test_pg12_aliases_the_old_names(self):
        sql, present, missing = build_statement_query(PG12)
        assert "total_time AS total_exec_time" in sql
        assert "blk_read_time AS shared_blk_read_time" in sql
        assert "total_exec_time" in present

    def test_pg17_needs_no_aliasing(self):
        sql, present, _ = build_statement_query(PG17)
        assert "total_exec_time" in sql
        assert " AS total_exec_time" not in sql
        assert "shared_blk_read_time" in present

    def test_a_missing_column_is_selected_as_null_and_reported(self):
        """So a consumer can tell "value is zero" from "server cannot say"."""
        sql, present, missing = build_statement_query(PG12)
        assert "NULL AS wal_bytes" in sql
        assert "wal_bytes" in missing
        assert "wal_bytes" not in present

    def test_nothing_the_server_reports_reaches_the_sql(self):
        """The only SQL built by concatenation; names come from our own map."""
        from planetscale_discovery.workload.collect import COLUMN_ALIASES

        known = {c for candidates in COLUMN_ALIASES.values() for c in candidates}
        known |= set(COLUMN_ALIASES)
        sql, _, _ = build_statement_query(PG12 + ["query; DROP TABLE t --"])
        assert "DROP TABLE" not in sql
        for word in re.findall(r"[A-Za-z_][A-Za-z0-9_]*", sql.split(" FROM ")[0]):
            if word in ("SELECT", "AS", "NULL"):
                continue
            assert word in known, f"{word} is not from COLUMN_ALIASES"

    def test_the_query_is_scoped_to_the_current_database(self):
        sql, _, _ = build_statement_query(PG17)
        assert "current_database()" in sql

    def test_the_row_limit_is_applied(self):
        sql, _, _ = build_statement_query(PG17, row_limit=25)
        assert "LIMIT 25" in sql

    def test_counter_columns_exclude_identity_and_lifetime_values(self):
        """min/max/mean/stddev are lifetime values, not counters to difference."""
        for name in (
            "queryid",
            "query",
            "min_exec_time",
            "max_exec_time",
            "mean_exec_time",
            "stddev_exec_time",
        ):
            assert name not in COUNTER_COLUMNS
        assert "calls" in COUNTER_COLUMNS


class TestSchemaScope:
    def _collector(self, schemas=None):
        from unittest.mock import MagicMock

        return WorkloadCollector(MagicMock(), schemas=schemas)

    def test_no_schemas_means_every_non_system_schema(self):
        assert self._collector().schemas is None

    def test_an_empty_list_is_not_a_narrow_scope(self):
        """[] would otherwise match nothing at all."""
        assert self._collector([]).schemas is None

    def test_an_explicit_list_narrows(self):
        assert self._collector(["app"]).schemas == ["app"]

    def test_system_schemas_are_excluded_by_the_queries(self):
        for sql in (TABLE_SQL, INDEX_SQL):
            assert "%(excluded)s" in sql
        for schema in ("pg_catalog", "information_schema", "pg_toast", "__neki"):
            assert schema in EXCLUDED_SCHEMAS


class TestStatementRows:
    def _collector(self):
        from unittest.mock import MagicMock

        return WorkloadCollector(MagicMock())

    def test_literals_are_redacted_and_the_kind_recorded(self):
        row = self._collector()._statement_row(
            {"query": "SELECT * FROM t WHERE a = 'secret'", "calls": 3}
        )
        assert "secret" not in row["query"]
        assert row["query_kind"] == "SELECT"
        assert row["counters"]["calls"] == 3

    def test_masked_text_is_flagged_rather_than_redacted(self):
        """A role that cannot see the text is a different fact from no text."""
        row = self._collector()._statement_row(
            {"query": "<insufficient privilege>", "calls": 1}
        )
        assert row["text_unavailable"] is True
        assert row["query"] is None
        assert row["query_kind"] is None

    def test_a_server_with_no_toplevel_column_reports_it_as_unknown(self):
        """PostgreSQL 13 and earlier select NULL AS toplevel. bool(None) read
        every statement there as nested."""
        row = self._collector()._statement_row(
            {"query": "SELECT 1", "calls": 1, "toplevel": None}
        )
        assert row["toplevel"] is None

    def test_a_nested_row_is_recorded_as_nested(self):
        row = self._collector()._statement_row(
            {"query": "SELECT 1", "calls": 1, "toplevel": False}
        )
        assert row["toplevel"] is False

    def test_long_text_is_truncated_and_flagged(self):
        from unittest.mock import MagicMock

        collector = WorkloadCollector(MagicMock(), statement_text_max_chars=40)
        row = collector._statement_row(
            {"query": "SELECT " + ", ".join(["a"] * 50) + " FROM t", "calls": 1}
        )
        assert row["text_truncated"] is True
        assert len(row["query"]) == 40


class TestTableRows:
    def _collector(self):
        from unittest.mock import MagicMock

        return WorkloadCollector(MagicMock())

    def test_never_analyzed_is_unknown_not_zero(self):
        row = self._collector()._table_row(
            {"schemaname": "public", "relname": "t", "reltuples": -1, "idx_scan": 0}
        )
        assert row["estimated_rows"] is None
        assert row["never_analyzed"] is True

    def test_a_real_row_count_is_kept(self):
        row = self._collector()._table_row(
            {"schemaname": "public", "relname": "t", "reltuples": 500, "idx_scan": 7}
        )
        assert row["estimated_rows"] == 500
        assert row["never_analyzed"] is False
        assert row["counters"]["idx_scan"] == 7

    def test_a_null_counter_stays_none(self):
        """A NULL scan count is unknown, not zero scans."""
        row = self._collector()._table_row(
            {"schemaname": "public", "relname": "t", "reltuples": 1, "idx_scan": None}
        )
        assert row["counters"]["idx_scan"] is None

    def test_only_a_table_with_an_index_warns_on_a_null_scan_count(self):
        """idx_scan sums a table's indexes, so a table without one reads NULL."""
        collector = self._collector()
        tables = [
            {"schemaname": "public", "relname": name, "reltuples": 1, "idx_scan": None}
            for name in ("indexed", "log")
        ]
        indexes = [{"schemaname": "public", "relname": "indexed", "indexrelname": "pk"}]
        snapshot = {"warnings": [], "notes": []}
        collector._process_relations(
            snapshot, {"tables": tables, "indexes": indexes, "clock": None}
        )

        assert [w["detail"] for w in snapshot["warnings"]] == [
            "1 table(s) with an index returned no index scan count. "
            "Absent counts are not zero."
        ]


class TestInheritedRowsAreFiltered:
    """pg_stats emits a second, tree-wide row per column for an inheritance
    parent; the column-stats query keeps the table's own rows."""

    def test_the_column_query_filters_inherited_rows(self):
        assert "AND NOT s.inherited" in COLUMN_SQL


class TestDecodeNdv:
    """PostgreSQL's sign convention, decoded where n_distinct meets a row count."""

    def test_positive_is_an_absolute_count(self):
        assert _decode_ndv(50, 1000) == 50.0

    def test_negative_is_a_fraction_of_the_rows(self):
        assert _decode_ndv(-0.5, 1000) == 500.0

    def test_unique_column_decodes_to_the_row_count(self):
        assert _decode_ndv(-1, 4242) == 4242.0

    def test_ndv_is_floored_at_one(self):
        assert _decode_ndv(-0.0001, 1000) == 1.0

    def test_zero_means_unknown(self):
        assert _decode_ndv(0, 1000) is None

    def test_a_fraction_against_zero_rows_is_dropped(self):
        """Flooring a fraction against zero rows would flip an equality's
        selectivity from ~0 to ~1, so the column decodes to absent."""
        assert _decode_ndv(-0.5, 0) is None


class TestColumnRows:
    def _collector(self):
        from unittest.mock import MagicMock

        return WorkloadCollector(MagicMock())

    def test_the_decoded_ndv_and_freshness_ride_along(self):
        row = self._collector()._column_row(
            {
                "schemaname": "public",
                "tablename": "users",
                "attname": "email",
                "n_distinct": -0.9,
                "null_frac": 0.25,
                "row_count": 4000,
                "in_index_or_constraint": True,
                "last_analyze": "2026-09-10 01:00:00+00",
                "last_autoanalyze": None,
            }
        )
        assert row["ndv"] == 3600.0
        assert row["n_distinct"] == -0.9
        assert row["in_index_or_constraint"] is True
        assert row["last_analyze"] == "2026-09-10 01:00:00+00"
        assert row["last_autoanalyze"] is None


def _sha(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _stats(data_type, values, freqs, name="status"):
    """One COLUMN_SQL row, with the fields a server returns."""
    return {
        "schemaname": "public",
        "tablename": "orders",
        "attname": name,
        "n_distinct": 3.0,
        "null_frac": 0.0,
        "correlation": 0.2,
        "most_common_freqs": freqs,
        "most_common_vals": values,
        "data_type": data_type,
        "row_count": 1000,
        "last_analyze": None,
        "last_autoanalyze": "2026-12-01 10:00:00+00",
        "in_index_or_constraint": False,
    }


class TestTopValuesAreKeptOnlyAsHashes:
    """column_stats.json carries the values behind the kept frequencies as the
    join hash that distributions.json uses with hash_values, so a value still
    joins its traffic in burst.csv. The snapshot never holds a value."""

    def _hashes(self, data_type, values, freqs, name="status"):
        """The row's hashes, or what went wrong, so each failure is a value."""
        try:
            row = WorkloadCollector(MagicMock())._column_row(
                _stats(data_type, values, freqs, name)
            )
        except Exception as e:
            return f"raised {type(e).__name__}"
        return row.get("top_value_hashes", "no top_value_hashes field")

    def test_each_value_becomes_its_join_hash_in_frequency_order(self):
        """Catches a value hashed without its type's canonical form, or out of
        step with top_frequencies."""
        assert self._hashes("bigint", ["7", "30"], [0.5, 0.25]) == [
            _sha("n:7"),
            _sha("n:30"),
        ]
        assert self._hashes("text", ["open", "held"], [0.67, 0.33]) == [
            _sha("s:open"),
            _sha("s:held"),
        ]

    def test_no_value_reaches_the_row(self):
        """Catches a value kept in the snapshot, which then leaves with the
        bundle."""
        row = WorkloadCollector(MagicMock())._column_row(
            _stats("text", ["ada@example.com"], [0.9])
        )
        text = json.dumps(row)
        assert "ada@example.com" not in text
        assert "most_common_vals" not in text

    def test_only_the_kept_values_are_hashed(self):
        """Catches the count check reading the whole frequency list, when the
        query reads only the values whose frequencies are kept."""
        values = [str(i) for i in range(10)]
        assert self._hashes("integer", values, [0.05] * 12) == [
            _sha(f"n:{i}") for i in range(10)
        ]

    def test_a_column_with_no_common_values_has_an_empty_list(self):
        """Catches "no common values" reported as "values not given"."""
        assert self._hashes("integer", None, None) == []

    @pytest.mark.parametrize(
        "data_type, values, freqs",
        [
            ("timestamp with time zone", ["2026-12-02 10:00:00+00"], [1.0]),
            ("integer", ["1", "2"], [0.5, 0.3, 0.2]),
            ("numeric", ["NaN"], [1.0]),
            ("integer", None, [0.9]),
            (None, None, [0.9]),
            ("text", ["a", None], [0.5, 0.3]),
        ],
        ids=[
            "no_canonical_form",
            "mismatch",
            "unreadable",
            "no_values",
            "citus",
            "null_value",
        ],
    )
    def test_values_that_cannot_be_hashed_give_none(self, data_type, values, freqs):
        """Catches a hash of a value the planner's hasher would not give, a
        hash out of step with the frequencies, and a Citus table's combined
        row, which carries no values."""
        assert self._hashes(data_type, values, freqs) is None

    @pytest.mark.parametrize(
        "name",
        ["api_key", "password_hash", "reset_token", "session_id", "client_secret"],
    )
    def test_a_column_whose_name_suggests_a_secret_gives_none(self, name):
        """Catches the most common value of a secret column, a repeated secret,
        sent as an unsalted hash."""
        assert self._hashes("text", ["s3cr3t"], [0.9], name) is None

    def test_a_key_column_that_is_not_a_secret_keeps_its_hashes(self):
        """Catches a filter on a bare "key", which would drop tenant_key, a
        column a sharding scheme needs."""
        assert self._hashes("bigint", ["7"], [0.9], "tenant_key") == [_sha("n:7")]

    def test_the_query_reads_only_the_kept_values_and_the_type(self):
        """Catches a read of every common value, or of values with no type to
        hash them by. Only a server applies the slice, so the SQL is asserted."""
        assert (
            "(s.most_common_vals::text::text[])[1:10] AS most_common_vals" in COLUMN_SQL
        )
        assert "format_type(a.atttypid, a.atttypmod) AS data_type" in COLUMN_SQL
        assert "histogram_bounds" not in COLUMN_SQL
