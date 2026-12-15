"""
PostgreSQL Performance Analysis Module
Analyzes performance metrics, query statistics, and resource utilization.
"""

from typing import Any, Dict, List, Optional, Tuple

from planetscale_discovery.common.base_analyzer import DatabaseAnalyzer
from planetscale_discovery.common.sanitize import redact_sql
from planetscale_discovery.database.citus import (
    INDEX_READ_COUNTERS,
    TABLE_COUNTER_KEYS,
    CitusContext,
    apply_logical_database_size,
    citus_errors,
    ShardStatistics,
    invalid_index_flag,
    size_pretty,
)


def _redact_query_field(row: Dict[str, Any], field: str = "query") -> Dict[str, Any]:
    """Replace a raw statement-text field with its redacted shape.

    ``pg_stat_activity.query`` is never normalized by PostgreSQL, so it always
    holds the literal values of the statement currently executing. The raw field
    is dropped rather than kept alongside.
    """
    raw = row.pop(field, None)
    row[f"{field}_redacted"] = redact_sql(raw)
    return row


def _redact_statement_rows(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Redact the ``query`` field of pg_stat_statements rows.

    Usually a no-op, since the server normalizes that text. It matters for the
    cases where it does not: utility statements are stored verbatim.
    """
    return [_redact_query_field(dict(row)) for row in rows]


# pg_stat_statements 1.8 (PostgreSQL 13) renamed its timing columns. Each
# report key -> the column names that have carried it, newest first.
# workload/collect.py's COLUMN_ALIASES takes these pairs from here, so a rename
# is made in one place for both the report and the workload capture.
PGSS_TIMING_COLUMNS: Dict[str, Tuple[str, ...]] = {
    "total_exec_time": ("total_exec_time", "total_time"),
    "min_exec_time": ("min_exec_time", "min_time"),
    "max_exec_time": ("max_exec_time", "max_time"),
    "mean_exec_time": ("mean_exec_time", "mean_time"),
    "stddev_exec_time": ("stddev_exec_time", "stddev_time"),
}


def _pgss_timing_columns(present: Optional[List[str]]) -> Dict[str, str]:
    """The select item for each timing column, named by its report key.

    The names are picked from the columns the installed view has, not from the
    server version. A server upgraded to PostgreSQL 13 keeps the old names
    until ``ALTER EXTENSION pg_stat_statements UPDATE``. The SQL text holds
    only names from PGSS_TIMING_COLUMNS, never a name the server reports. When
    the view has neither name, the newer one is used, so the read fails with
    the server's own error.
    """
    available = set(present or ())
    items = {}
    for key, candidates in PGSS_TIMING_COLUMNS.items():
        column = next((c for c in candidates if c in available), key)
        items[key] = key if column == key else f"{column} AS {key}"
    return items


def _index_usage(index_stats: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Summarize index rows, listing the indexes that record no scan."""
    unused_indexes = [idx for idx in index_stats if idx["idx_scan"] == 0]
    return {
        "all_indexes": index_stats,
        "unused_indexes": unused_indexes,
        "unused_count": len(unused_indexes),
        "total_unused_size_bytes": sum(
            idx["index_size_bytes"] for idx in unused_indexes
        ),
    }


LARGEST_TABLES_LIMIT = 20


class PerformanceAnalyzer(DatabaseAnalyzer):
    """Analyzes PostgreSQL performance metrics and usage patterns."""

    def __init__(self, connection, config=None, logger=None):
        super().__init__(connection, config, logger)
        self.citus: Optional[CitusContext] = self.config.get("citus")

    def analyze(self) -> Dict[str, Any]:
        """Run complete performance analysis."""
        results = {
            "connection_analysis": self._get_connection_analysis(),
            "query_performance": self._get_query_performance(),
            "table_statistics": self._get_table_statistics(),
            "index_usage": self._get_index_usage(),
            "database_activity": self._get_database_activity(),
            "resource_utilization": self._get_resource_utilization(),
            "cache_performance": self._get_cache_performance(),
            "lock_analysis": self._get_lock_analysis(),
            "wait_events": self._get_wait_events(),
            "replication_lag": self._get_replication_lag(),
        }

        if self.citus is not None:
            with citus_errors(
                "Citus activity counters could not be combined.",
                "performance analysis",
            ):
                self._apply_citus(results, self.citus)

        return results

    def _apply_citus(self, results: Dict[str, Any], ctx: CitusContext) -> None:
        """Fill the existing fields of Citus tables and indexes with logical values.

        Reads and writes on a Citus table run on its shards, so the coordinator's
        counters for the shell stay at zero.
        """
        stats = ctx.shard_statistics(self.connection)
        indexes = {
            (info["schema_name"], info["index_name"]): info
            for info in stats.indexes.values()
        }

        for row in results["table_statistics"]:
            table = ctx.table_by_name(row["schemaname"], row["tablename"])
            if table is None:
                continue
            combined = stats.tables[table.oid]
            coordinator = {key: row.get(key) for key in TABLE_COUNTER_KEYS}
            row.update(combined["counters"])
            row["citus"] = {
                "table_type": table.table_type,
                "source": "shards",
                "shards_read": combined["shards_read"],
                "shards_without_event": combined["shards_without_event"],
                "coordinator": coordinator,
            }

        largest = results["resource_utilization"].get("largest_tables")
        database_sizes = results["resource_utilization"].get("database_sizes")

        pretty = size_pretty(
            self.connection,
            [info["index_size_bytes"] for info in stats.indexes.values()]
            + [
                value
                for combined in stats.tables.values()
                for value in (
                    combined["table_size_bytes"],
                    combined["total_size_bytes"],
                )
            ],
        )

        usage = results["index_usage"]
        if "all_indexes" in usage:
            for row in usage["all_indexes"]:
                info = indexes.get((row["schemaname"], row["indexrelname"]))
                if info is None:
                    continue
                row["citus"] = {
                    "source": "shards",
                    "shards_read": info["shards_read"],
                    **invalid_index_flag(info),
                    "coordinator": {
                        key: row.get(key)
                        for key in INDEX_READ_COUNTERS
                        + ("index_size_bytes", "index_size_human")
                    },
                }
                for key in INDEX_READ_COUNTERS:
                    row[key] = info[key]
                row["index_size_bytes"] = info["index_size_bytes"]
                row["index_size_human"] = pretty.get(info["index_size_bytes"])
            results["index_usage"] = _index_usage(usage["all_indexes"])

        if largest is not None:
            self._apply_citus_largest_tables(largest, stats, pretty, ctx)

        if database_sizes is not None:
            apply_logical_database_size(self.connection, ctx, database_sizes, "datname")
            database_sizes.sort(key=lambda e: e.get("size_bytes") or 0, reverse=True)

    def _apply_citus_largest_tables(
        self,
        largest: List[Dict[str, Any]],
        stats: ShardStatistics,
        pretty: Dict[int, str],
        ctx: CitusContext,
    ) -> None:
        """Rank Citus tables by their logical size among the largest tables.

        The query ranks by the shell's size, so a large distributed table
        would be missing from the list.
        """
        listed = set()
        for row in largest:
            table = ctx.table_by_name(row["schemaname"], row["tablename"])
            if table is None:
                continue
            listed.add(table.oid)
            combined = stats.tables[table.oid]
            row["citus"] = {
                "source": "shards",
                "coordinator": {
                    key: row.get(key)
                    for key in (
                        "total_size_bytes",
                        "total_size_human",
                        "table_size_bytes",
                        "table_size_human",
                    )
                },
            }
            row["total_size_bytes"] = combined["total_size_bytes"]
            row["total_size_human"] = pretty.get(combined["total_size_bytes"])
            row["table_size_bytes"] = combined["table_size_bytes"]
            row["table_size_human"] = pretty.get(combined["table_size_bytes"])
        for oid, table in ctx.tables.items():
            if oid in listed:
                continue
            combined = stats.tables[oid]
            largest.append(
                {
                    "schemaname": table.schema_name,
                    "tablename": table.table_name,
                    "total_size_bytes": combined["total_size_bytes"],
                    "total_size_human": pretty.get(combined["total_size_bytes"]),
                    "table_size_bytes": combined["table_size_bytes"],
                    "table_size_human": pretty.get(combined["table_size_bytes"]),
                    "citus": {"source": "shards", "coordinator": None},
                }
            )
        largest.sort(key=lambda r: r.get("total_size_bytes") or 0, reverse=True)
        del largest[LARGEST_TABLES_LIMIT:]

    def _get_connection_analysis(self) -> Dict[str, Any]:
        """Analyze current connections and connection patterns."""
        try:
            with self.connection.cursor() as cursor:
                # Current connections summary
                cursor.execute("""
                    SELECT
                        COUNT(*) as total_connections,
                        COUNT(*) FILTER (WHERE state = 'active') as active_connections,
                        COUNT(*) FILTER (WHERE state = 'idle') as idle_connections,
                        COUNT(*) FILTER (WHERE state = 'idle in transaction') as idle_in_transaction,
                        COUNT(*) FILTER (WHERE state = 'idle in transaction (aborted)') as idle_aborted,
                        COUNT(*) FILTER (WHERE backend_type = 'client backend') as client_backends,
                        COUNT(*) FILTER (WHERE backend_type != 'client backend') as system_backends
                    FROM pg_stat_activity
                """)
                connection_summary = dict(cursor.fetchone())

                # Connections by database
                cursor.execute("""
                    SELECT
                        datname,
                        COUNT(*) as connection_count,
                        COUNT(*) FILTER (WHERE state = 'active') as active_count
                    FROM pg_stat_activity
                    WHERE datname IS NOT NULL
                    GROUP BY datname
                    ORDER BY connection_count DESC
                """)
                connections_by_db = [dict(row) for row in cursor.fetchall()]

                # Connections by user
                cursor.execute("""
                    SELECT
                        usename,
                        COUNT(*) as connection_count,
                        COUNT(*) FILTER (WHERE state = 'active') as active_count
                    FROM pg_stat_activity
                    WHERE usename IS NOT NULL
                    GROUP BY usename
                    ORDER BY connection_count DESC
                """)
                connections_by_user = [dict(row) for row in cursor.fetchall()]

                # Long-running transactions
                cursor.execute("""
                    SELECT
                        pid,
                        usename,
                        datname,
                        application_name,
                        client_addr,
                        state,
                        query_start,
                        xact_start,
                        EXTRACT(EPOCH FROM (now() - xact_start))::int as transaction_duration_seconds,
                        query
                    FROM pg_stat_activity
                    WHERE state != 'idle'
                    AND xact_start IS NOT NULL
                    AND EXTRACT(EPOCH FROM (now() - xact_start)) > 300  -- 5 minutes
                    ORDER BY xact_start
                """)
                # pg_stat_activity.query is never normalized by the server, so it
                # holds literal customer values. Redact before it reaches output.
                long_transactions = [
                    _redact_query_field(dict(row)) for row in cursor.fetchall()
                ]

                # Connection limits
                cursor.execute(
                    "SELECT name, setting FROM pg_settings WHERE name IN ('max_connections', 'superuser_reserved_connections')"
                )
                connection_limits = {
                    row["name"]: row["setting"] for row in cursor.fetchall()
                }

                return {
                    "connection_summary": connection_summary,
                    "connections_by_database": connections_by_db,
                    "connections_by_user": connections_by_user,
                    "long_running_transactions": long_transactions,
                    "connection_limits": connection_limits,
                }

        except Exception as e:
            self.logger.error(f"Failed to get connection analysis: {e}")
            return {"error": str(e)}

    def _get_query_performance(self) -> Dict[str, Any]:
        """Analyze query performance using pg_stat_statements."""
        try:
            with self.connection.cursor() as cursor:
                # Check if pg_stat_statements is available. The "error" key is
                # deliberate: DatabaseDiscovery._categorize_error matches on it to
                # file a low-severity "missing_extension" analysis gap with a
                # human explanation, so this is the graceful path, not a failure.
                # The schema is read with the version. CREATE EXTENSION installs
                # into public by default, and a role whose search_path is
                # pg_catalog cannot resolve the view by a bare name, so the
                # queries below name the schema the catalog reports. The view's
                # columns are read with it, because the timing columns have two
                # sets of names.
                cursor.execute(
                    "SELECT e.extversion, n.nspname,"
                    " ARRAY(SELECT a.attname::text FROM pg_attribute a"
                    " JOIN pg_class c ON c.oid = a.attrelid"
                    " WHERE c.relnamespace = n.oid"
                    " AND c.relname = 'pg_stat_statements') AS columns"
                    " FROM pg_extension e"
                    " JOIN pg_namespace n ON n.oid = e.extnamespace"
                    " WHERE e.extname = 'pg_stat_statements'"
                )
                extension_row = cursor.fetchone()
                if not extension_row:
                    return {
                        "available": False,
                        "error": "pg_stat_statements extension not available",
                    }

                if isinstance(extension_row, dict):
                    extversion = extension_row.get("extversion")
                    schema = extension_row.get("nspname")
                    columns = extension_row.get("columns")
                else:
                    extversion, schema = extension_row[0], extension_row[1]
                    columns = extension_row[2] if len(extension_row) > 2 else None

                pgss = '"{}"."pg_stat_statements"'.format(
                    str(schema).replace('"', '""')
                )
                # Each item is aliased to its report key, so ORDER BY names the
                # key on every version.
                t = _pgss_timing_columns(columns)

                # Top queries by total time
                cursor.execute(f"""
                    SELECT
                        queryid,
                        query,
                        calls,
                        {t['total_exec_time']},
                        {t['mean_exec_time']},
                        {t['min_exec_time']},
                        {t['max_exec_time']},
                        {t['stddev_exec_time']},
                        rows,
                        100.0 * shared_blks_hit / nullif(shared_blks_hit + shared_blks_read, 0) AS hit_percent
                    FROM {pgss}
                    ORDER BY total_exec_time DESC
                    LIMIT 20
                """)
                top_queries_by_time = [dict(row) for row in cursor.fetchall()]

                # Top queries by calls
                cursor.execute(f"""
                    SELECT
                        queryid,
                        query,
                        calls,
                        {t['total_exec_time']},
                        {t['mean_exec_time']},
                        rows,
                        100.0 * shared_blks_hit / nullif(shared_blks_hit + shared_blks_read, 0) AS hit_percent
                    FROM {pgss}
                    ORDER BY calls DESC
                    LIMIT 20
                """)
                top_queries_by_calls = [dict(row) for row in cursor.fetchall()]

                # Slowest queries by mean time
                cursor.execute(f"""
                    SELECT
                        queryid,
                        query,
                        calls,
                        {t['total_exec_time']},
                        {t['mean_exec_time']},
                        {t['min_exec_time']},
                        {t['max_exec_time']},
                        {t['stddev_exec_time']}
                    FROM {pgss}
                    WHERE calls > 5  -- Only consider queries called more than 5 times
                    ORDER BY mean_exec_time DESC
                    LIMIT 20
                """)
                slowest_queries = [dict(row) for row in cursor.fetchall()]

                # Queries with highest I/O
                cursor.execute(f"""
                    SELECT
                        queryid,
                        query,
                        calls,
                        {t['total_exec_time']},
                        shared_blks_read,
                        shared_blks_written,
                        shared_blks_dirtied,
                        temp_blks_read,
                        temp_blks_written,
                        100.0 * shared_blks_hit / nullif(shared_blks_hit + shared_blks_read, 0) AS hit_percent
                    FROM {pgss}
                    WHERE shared_blks_read + shared_blks_written > 0
                    ORDER BY (shared_blks_read + shared_blks_written) DESC
                    LIMIT 20
                """)
                high_io_queries = [dict(row) for row in cursor.fetchall()]

                # pg_stat_statements normally hands back normalized text, but it
                # can store literals when entries are being deallocated, and it
                # never normalizes utility statements. Scan every text.
                return {
                    "available": True,
                    "extension_version": extversion,
                    "top_queries_by_total_time": _redact_statement_rows(
                        top_queries_by_time
                    ),
                    "top_queries_by_calls": _redact_statement_rows(
                        top_queries_by_calls
                    ),
                    "slowest_queries_by_mean_time": _redact_statement_rows(
                        slowest_queries
                    ),
                    "highest_io_queries": _redact_statement_rows(high_io_queries),
                }

        except Exception as e:
            self.logger.error(f"Failed to get query performance: {e}")
            return {"error": str(e)}

    def _get_table_statistics(self) -> List[Dict[str, Any]]:
        """Get table access and modification statistics."""
        try:
            with self.connection.cursor() as cursor:
                cursor.execute("""
                    SELECT
                        schemaname,
                        relname as tablename,
                        seq_scan,
                        seq_tup_read,
                        idx_scan,
                        idx_tup_fetch,
                        n_tup_ins,
                        n_tup_upd,
                        n_tup_del,
                        n_tup_hot_upd,
                        n_live_tup,
                        n_dead_tup,
                        n_mod_since_analyze,
                        last_vacuum,
                        last_autovacuum,
                        last_analyze,
                        last_autoanalyze,
                        vacuum_count,
                        autovacuum_count,
                        analyze_count,
                        autoanalyze_count
                    FROM pg_stat_user_tables
                    ORDER BY schemaname, relname
                """)

                return [dict(row) for row in cursor.fetchall()]

        except Exception as e:
            self.logger.error(f"Failed to get table statistics: {e}")
            return []

    def _get_index_usage(self) -> List[Dict[str, Any]]:
        """Get index usage statistics."""
        try:
            with self.connection.cursor() as cursor:
                cursor.execute("""
                    SELECT
                        schemaname,
                        relname as tablename,
                        indexrelname,
                        idx_scan,
                        idx_tup_read,
                        idx_tup_fetch,
                        pg_relation_size(indexrelid) as index_size_bytes,
                        pg_size_pretty(pg_relation_size(indexrelid)) as index_size_human
                    FROM pg_stat_user_indexes
                    ORDER BY schemaname, relname, indexrelname
                """)

                index_stats = [dict(row) for row in cursor.fetchall()]

                return _index_usage(index_stats)

        except Exception as e:
            self.logger.error(f"Failed to get index usage: {e}")
            return {"error": str(e)}

    def _get_database_activity(self) -> List[Dict[str, Any]]:
        """Get database activity statistics."""
        try:
            with self.connection.cursor() as cursor:
                cursor.execute("""
                    SELECT
                        datname,
                        numbackends,
                        xact_commit,
                        xact_rollback,
                        blks_read,
                        blks_hit,
                        tup_returned,
                        tup_fetched,
                        tup_inserted,
                        tup_updated,
                        tup_deleted,
                        conflicts,
                        temp_files,
                        temp_bytes,
                        deadlocks,
                        checksum_failures,
                        checksum_last_failure,
                        blk_read_time,
                        blk_write_time,
                        stats_reset,
                        100.0 * blks_hit / nullif(blks_hit + blks_read, 0) AS cache_hit_ratio
                    FROM pg_stat_database
                    WHERE datname IS NOT NULL
                    ORDER BY datname
                """)

                return [dict(row) for row in cursor.fetchall()]

        except Exception as e:
            self.logger.error(f"Failed to get database activity: {e}")
            return []

    def _get_resource_utilization(self) -> Dict[str, Any]:
        """Get resource utilization metrics."""
        try:
            with self.connection.cursor() as cursor:
                # Database sizes
                cursor.execute("""
                    SELECT
                        datname,
                        pg_database_size(datname) as size_bytes,
                        pg_size_pretty(pg_database_size(datname)) as size_human
                    FROM pg_database
                    WHERE datname NOT IN ('template0', 'template1')
                    ORDER BY pg_database_size(datname) DESC
                """)
                database_sizes = [dict(row) for row in cursor.fetchall()]

                # Largest tables
                cursor.execute("""
                    SELECT
                        schemaname,
                        tablename,
                        pg_total_relation_size(format('%I.%I', schemaname, tablename)) as total_size_bytes,
                        pg_size_pretty(pg_total_relation_size(format('%I.%I', schemaname, tablename))) as total_size_human,
                        pg_relation_size(format('%I.%I', schemaname, tablename)) as table_size_bytes,
                        pg_size_pretty(pg_relation_size(format('%I.%I', schemaname, tablename))) as table_size_human
                    FROM pg_tables
                    WHERE schemaname NOT IN ('information_schema', 'pg_catalog')
                    ORDER BY pg_total_relation_size(format('%I.%I', schemaname, tablename)) DESC
                    LIMIT 20
                """)
                largest_tables = [dict(row) for row in cursor.fetchall()]

                # Temporary file usage
                cursor.execute("""
                    SELECT
                        datname,
                        temp_files,
                        temp_bytes,
                        pg_size_pretty(temp_bytes) as temp_size_human
                    FROM pg_stat_database
                    WHERE temp_files > 0
                    ORDER BY temp_bytes DESC
                """)
                temp_file_usage = [dict(row) for row in cursor.fetchall()]

                return {
                    "database_sizes": database_sizes,
                    "largest_tables": largest_tables,
                    "temp_file_usage": temp_file_usage,
                }

        except Exception as e:
            self.logger.error(f"Failed to get resource utilization: {e}")
            return {"error": str(e)}

    def _get_cache_performance(self) -> Dict[str, Any]:
        """Get cache hit ratios and buffer usage."""
        try:
            with self.connection.cursor() as cursor:
                # Overall cache hit ratio
                cursor.execute("""
                    SELECT
                        SUM(blks_hit) as total_blks_hit,
                        SUM(blks_read) as total_blks_read,
                        100.0 * SUM(blks_hit) / nullif(SUM(blks_hit) + SUM(blks_read), 0) AS overall_hit_ratio
                    FROM pg_stat_database
                """)
                overall_cache = dict(cursor.fetchone())

                # Cache hit ratio by database
                cursor.execute("""
                    SELECT
                        datname,
                        blks_hit,
                        blks_read,
                        100.0 * blks_hit / nullif(blks_hit + blks_read, 0) AS hit_ratio
                    FROM pg_stat_database
                    WHERE datname IS NOT NULL
                    ORDER BY hit_ratio DESC
                """)
                cache_by_database = [dict(row) for row in cursor.fetchall()]

                # Buffer usage (if pg_buffercache is available)
                buffer_usage = None
                try:
                    cursor.execute(
                        "SELECT COUNT(*) FROM pg_extension WHERE extname = 'pg_buffercache'"
                    )
                    if cursor.fetchone()["count"] > 0:
                        cursor.execute("""
                            SELECT
                                COUNT(*) as total_buffers,
                                COUNT(*) FILTER (WHERE isdirty = true) as dirty_buffers,
                                COUNT(DISTINCT reltablespace) as tablespaces_in_cache,
                                COUNT(DISTINCT reldatabase) as databases_in_cache
                            FROM pg_buffercache
                            WHERE reldatabase IS NOT NULL
                        """)
                        buffer_usage = dict(cursor.fetchone())
                except Exception as e:
                    self.logger.info(f"pg_buffercache not available: {e}")

                return {
                    "overall_cache_performance": overall_cache,
                    "cache_by_database": cache_by_database,
                    "buffer_usage": buffer_usage,
                }

        except Exception as e:
            self.logger.error(f"Failed to get cache performance: {e}")
            return {"error": str(e)}

    def _get_lock_analysis(self) -> Dict[str, Any]:
        """Analyze current locks and lock contention."""
        try:
            with self.connection.cursor() as cursor:
                # Current locks
                cursor.execute("""
                    SELECT
                        l.mode,
                        l.locktype,
                        l.granted,
                        l.fastpath,
                        COUNT(*) as lock_count
                    FROM pg_locks l
                    GROUP BY l.mode, l.locktype, l.granted, l.fastpath
                    ORDER BY lock_count DESC
                """)
                lock_summary = [dict(row) for row in cursor.fetchall()]

                # Blocking locks
                cursor.execute("""
                    SELECT
                        blocked_locks.pid AS blocked_pid,
                        blocked_activity.usename AS blocked_user,
                        blocked_activity.query AS blocked_statement,
                        blocking_locks.pid AS blocking_pid,
                        blocking_activity.usename AS blocking_user,
                        blocking_activity.query AS blocking_statement
                    FROM pg_catalog.pg_locks blocked_locks
                    JOIN pg_catalog.pg_stat_activity blocked_activity
                         ON blocked_activity.pid = blocked_locks.pid
                    JOIN pg_catalog.pg_locks blocking_locks
                         ON blocking_locks.locktype = blocked_locks.locktype
                         AND blocking_locks.DATABASE IS NOT DISTINCT FROM blocked_locks.DATABASE
                         AND blocking_locks.relation IS NOT DISTINCT FROM blocked_locks.relation
                         AND blocking_locks.page IS NOT DISTINCT FROM blocked_locks.page
                         AND blocking_locks.tuple IS NOT DISTINCT FROM blocked_locks.tuple
                         AND blocking_locks.virtualxid IS NOT DISTINCT FROM blocked_locks.virtualxid
                         AND blocking_locks.transactionid IS NOT DISTINCT FROM blocked_locks.transactionid
                         AND blocking_locks.classid IS NOT DISTINCT FROM blocked_locks.classid
                         AND blocking_locks.objid IS NOT DISTINCT FROM blocked_locks.objid
                         AND blocking_locks.objsubid IS NOT DISTINCT FROM blocked_locks.objsubid
                         AND blocking_locks.pid != blocked_locks.pid
                    JOIN pg_catalog.pg_stat_activity blocking_activity
                         ON blocking_activity.pid = blocking_locks.pid
                    WHERE NOT blocked_locks.GRANTED
                """)
                # Both statement columns come from pg_stat_activity.query, which
                # PostgreSQL never normalizes -- they carry literal values.
                blocking_locks = []
                for row in cursor.fetchall():
                    entry = dict(row)
                    _redact_query_field(entry, "blocked_statement")
                    _redact_query_field(entry, "blocking_statement")
                    blocking_locks.append(entry)

                return {
                    "lock_summary": lock_summary,
                    "blocking_locks": blocking_locks,
                    "blocking_count": len(blocking_locks),
                }

        except Exception as e:
            self.logger.error(f"Failed to get lock analysis: {e}")
            return {"error": str(e)}

    def _get_wait_events(self) -> List[Dict[str, Any]]:
        """Get current wait events from active sessions."""
        try:
            with self.connection.cursor() as cursor:
                cursor.execute("""
                    SELECT
                        wait_event_type,
                        wait_event,
                        COUNT(*) as session_count,
                        array_agg(DISTINCT state) as states
                    FROM pg_stat_activity
                    WHERE wait_event IS NOT NULL
                    GROUP BY wait_event_type, wait_event
                    ORDER BY session_count DESC
                """)

                return [dict(row) for row in cursor.fetchall()]

        except Exception as e:
            self.logger.error(f"Failed to get wait events: {e}")
            return []

    def _get_replication_lag(self) -> Dict[str, Any]:
        """Get comprehensive replication and replica information."""
        try:
            with self.connection.cursor() as cursor:
                # Check if this is a primary or standby
                cursor.execute("SELECT pg_is_in_recovery() as is_in_recovery")
                result = cursor.fetchone()
                is_standby = (
                    result["is_in_recovery"] if isinstance(result, dict) else result[0]
                )

                replication_info = {
                    "is_standby": is_standby,
                    "server_role": "standby" if is_standby else "primary",
                }

                if not is_standby:
                    # Primary server - get replication slots and lag
                    cursor.execute("""
                        SELECT
                            slot_name,
                            plugin,
                            slot_type,
                            datoid,
                            database,
                            temporary,
                            active,
                            active_pid,
                            xmin,
                            catalog_xmin,
                            restart_lsn,
                            confirmed_flush_lsn,
                            wal_status,
                            safe_wal_size
                        FROM pg_replication_slots
                    """)
                    replication_slots = [dict(row) for row in cursor.fetchall()]
                    replication_info["replication_slots"] = replication_slots
                    replication_info["replication_slot_count"] = len(replication_slots)

                    # WAL sender processes (active replicas)
                    cursor.execute("""
                        SELECT
                            pid,
                            usename,
                            application_name,
                            client_addr,
                            client_hostname,
                            client_port,
                            backend_start,
                            backend_xmin,
                            state,
                            sent_lsn,
                            write_lsn,
                            flush_lsn,
                            replay_lsn,
                            COALESCE(EXTRACT(EPOCH FROM write_lag)::int, 0) as write_lag_seconds,
                            COALESCE(EXTRACT(EPOCH FROM flush_lag)::int, 0) as flush_lag_seconds,
                            COALESCE(EXTRACT(EPOCH FROM replay_lag)::int, 0) as replay_lag_seconds,
                            sync_priority,
                            sync_state,
                            reply_time
                        FROM pg_stat_replication
                    """)
                    wal_senders = [dict(row) for row in cursor.fetchall()]
                    replication_info["wal_senders"] = wal_senders
                    replication_info["active_replica_count"] = len(wal_senders)

                    # Get replication summary
                    streaming_replicas = [
                        w for w in wal_senders if w.get("state") == "streaming"
                    ]
                    sync_replicas = [
                        w for w in wal_senders if w.get("sync_state") == "sync"
                    ]
                    async_replicas = [
                        w for w in wal_senders if w.get("sync_state") == "async"
                    ]

                    # Calculate max lag, handling None values and empty lists
                    lag_values = [
                        w.get("replay_lag_seconds")
                        for w in wal_senders
                        if w.get("replay_lag_seconds") is not None
                    ]
                    max_lag = max(lag_values) if lag_values else 0

                    replication_info["replication_summary"] = {
                        "total_replicas": len(wal_senders),
                        "streaming_replicas": len(streaming_replicas),
                        "synchronous_replicas": len(sync_replicas),
                        "asynchronous_replicas": len(async_replicas),
                        "max_lag_seconds": max_lag,
                    }

                else:
                    # Standby server - get recovery info
                    cursor.execute("""
                        SELECT
                            pg_last_wal_receive_lsn() as last_wal_receive_lsn,
                            pg_last_wal_replay_lsn() as last_wal_replay_lsn,
                            pg_last_xact_replay_timestamp() as last_xact_replay_timestamp
                    """)
                    recovery_row = cursor.fetchone()
                    replication_info["recovery_info"] = {
                        "last_wal_receive_lsn": (
                            str(recovery_row["last_wal_receive_lsn"])
                            if recovery_row["last_wal_receive_lsn"]
                            else None
                        ),
                        "last_wal_replay_lsn": (
                            str(recovery_row["last_wal_replay_lsn"])
                            if recovery_row["last_wal_replay_lsn"]
                            else None
                        ),
                        "last_xact_replay_timestamp": (
                            str(recovery_row["last_xact_replay_timestamp"])
                            if recovery_row["last_xact_replay_timestamp"]
                            else None
                        ),
                    }

                    # Calculate lag if possible
                    if recovery_row["last_xact_replay_timestamp"]:
                        cursor.execute(
                            "SELECT COALESCE(EXTRACT(EPOCH FROM (now() - %s))::int, 0) as lag_seconds",
                            (recovery_row["last_xact_replay_timestamp"],),
                        )
                        lag_result = cursor.fetchone()
                        replication_info["recovery_info"]["lag_seconds"] = (
                            lag_result["lag_seconds"] or 0
                        )

                return replication_info

        except Exception as e:
            self.logger.error(f"Failed to get replication information: {e}")
            return {"error": str(e)}
