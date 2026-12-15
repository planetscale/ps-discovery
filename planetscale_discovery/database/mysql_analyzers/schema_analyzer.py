"""
MySQL Schema Analysis Module
Analyzes tables, indexes, views, routines, triggers, constraints, and partitions
via information_schema queries (no mysqldump dependency).

Supports per-database iteration for environments (like PlanetScale/Vitess)
where information_schema is scoped to the current database context.
"""

from typing import Dict, Any, List

from planetscale_discovery.common.base_analyzer import (
    QUERY_FAILED,
    DatabaseAnalyzer,
)

SYSTEM_DATABASES = frozenset(
    [
        "information_schema",
        "mysql",
        "performance_schema",
        "sys",
        "_vt",
        "test",
    ]
)


def _is_vtgate(version: Any, version_comment: Any) -> bool:
    """Whether the server is Vitess's vtgate.

    vtgate gives @@version the suffix -Vitess, unless an operator sets another
    version. It answers @@version_comment with its own build string, such as
    "Version: 22.0.0 (Git revision 1a2b3c branch 'main') built on ...", which
    no MySQL server gives.
    """
    if "vitess" in str(version or "").lower():
        return True
    comment = str(version_comment or "")
    return comment.startswith("Version: ") and "(Git revision " in comment


# The MySQL errors for a table that does not exist: ER_NO_SUCH_TABLE, and
# ER_UNKNOWN_TABLE, which a missing information_schema table gives.
MISSING_TABLE_ERRORS = (1146, 1109)


def _quote_identifier(ident: str) -> str:
    """Quote a MySQL identifier, doubling any embedded backticks per MySQL rules."""
    return "`" + ident.replace("`", "``") + "`"


def _is_missing_table(error: Exception) -> bool:
    """True when the error says that a table does not exist.

    PyMySQL puts the error number first in the exception's args. The text is
    read too, for an error with another number or with none, and that match
    works only for an English message. A permission error names its table
    too ("SELECT command denied to user ... for table 'check_constraints'"),
    so the table's name in the text does not show that the table is missing.
    """
    if error.args and error.args[0] in MISSING_TABLE_ERRORS:
        return True
    text = str(error).lower()
    return "doesn't exist" in text or "unknown table" in text


def _dedupe_rows(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Drop identical duplicate rows, preserving first-seen order.

    Per-database iteration re-runs queries that are not themselves scoped to
    the current database. If information_schema turns out to be global after
    all, that produces N identical copies of every row -- a plausible-looking
    but badly inflated object count. Identical rows are indistinguishable in
    the report anyway, so collapsing them is safe.
    """
    seen = set()
    deduped: List[Dict[str, Any]] = []
    for row in rows:
        try:
            key = tuple(sorted((k, repr(v)) for k, v in row.items()))
        except Exception:
            deduped.append(row)
            continue
        if key in seen:
            continue
        seen.add(key)
        deduped.append(row)
    return deduped


class MySQLSchemaAnalyzer(DatabaseAnalyzer):
    """Analyzes MySQL schema via information_schema."""

    def __init__(self, connection, config=None, logger=None):
        super().__init__(connection, config or {}, logger)
        # mysql.database: limit discovery to this database. Empty means every
        # non-system database on the server.
        self.database = self.config.get("database") or ""

    def analyze(self) -> Dict[str, Any]:
        database_list = self._get_database_list()
        self._check_trigger_visibility()

        # Try a single cross-database query first
        tables = self._get_table_analysis()
        dbs_in_tables = set(t.get("schema_name") for t in tables)

        # A database missing from the cross-database result is either hidden
        # (information_schema is scoped, as on PlanetScale/Vitess) or simply has
        # no base tables of its own. Only the first case needs per-database
        # iteration, so prove it before falling back: iterating when
        # information_schema is global re-runs every cross-database query once
        # per database and merges duplicate rows.
        missing = [db for db in database_list if db not in dbs_in_tables]
        needs_iteration = bool(missing) and self._schemas_hidden_from_info_schema(
            missing
        )

        if needs_iteration:
            self.logger.info(
                f"Detected scoped information_schema ({len(dbs_in_tables)} of "
                f"{len(database_list)} databases visible). Iterating per-database."
            )
            return self._analyze_per_database(database_list)

        if missing:
            self.logger.info(
                f"{len(missing)} database(s) hold no base tables: "
                f"{', '.join(missing)}"
            )

        # Normal path: single-query results cover all databases
        routines = self._get_routine_analysis()
        indexes = self._get_index_analysis()
        self._attach_index_io_counters(indexes)
        results = {
            "database_catalog": database_list,
            "table_analysis": tables,
            "column_analysis": self._get_column_analysis(),
            "column_statistics": self._get_column_statistics(),
            "index_analysis": indexes,
            "view_analysis": self._get_view_analysis(),
            "routine_analysis": routines,
            "function_analysis": routines,
            "trigger_analysis": self._get_trigger_analysis(),
            "constraint_analysis": self._get_constraint_analysis(),
            "check_constraint_analysis": self._get_check_constraints(),
            "partition_analysis": self._get_partition_analysis(),
            "db_object_counts": self._get_db_object_counts(),
            "db_storage_engines": self._get_db_storage_engines(),
            "db_index_types": self._get_db_index_types(),
            "db_column_types": self._get_db_column_types(),
        }
        return results

    def _schemas_hidden_from_info_schema(self, missing: List[str]) -> bool:
        """Is information_schema hiding schemas, or are those schemas just empty?

        Returns True as soon as SHOW TABLES proves one of the missing schemas
        contains base tables that the cross-database information_schema query
        failed to report -- the signature of a scoped information_schema.
        """
        for db in missing:
            try:
                if self._has_base_tables(db):
                    self.logger.info(
                        f"`{db}` contains base tables that the cross-database "
                        "information_schema query did not report."
                    )
                    return True
            except Exception as e:
                self.add_warning(
                    f"Could not check whether `{db}` contains tables, treating it "
                    f"as empty rather than hidden: {e}"
                )
        return False

    def _has_base_tables(self, db: str) -> bool:
        """True if `db` contains at least one base table, per SHOW TABLES."""
        quoted = _quote_identifier(db)
        try:
            rows = self._show_rows(f"SHOW FULL TABLES FROM {quoted}")
            return any(
                len(row) > 1 and str(row[1]).upper() == "BASE TABLE" for row in rows
            )
        except Exception as e:
            # Not every server or proxy accepts the FULL form. Without the
            # Table_type column, views count as tables.
            self.logger.debug(f"SHOW FULL TABLES FROM {quoted} failed: {e}")
            return bool(self._show_rows(f"SHOW TABLES FROM {quoted}"))

    def _show_rows(self, query: str) -> List[Any]:
        """Run a SHOW statement and return its rows, on a dedicated cursor."""
        cursor = self.connection.cursor()
        try:
            cursor.execute(query)
            return list(cursor.fetchall())
        finally:
            cursor.close()

    def _analyze_per_database(self, database_list: List[str]) -> Dict[str, Any]:
        """Iterate USE <db> for each database and merge results.

        Captures the connection's default schema before iterating and
        restores it in a finally block so downstream analyzers
        (performance, replication, security, features) reusing this
        connection don't inherit whichever database we happened to land on
        last.
        """
        original_db = None
        try:
            cursor = self.connection.cursor()
            cursor.execute("SELECT DATABASE()")
            row = cursor.fetchone()
            original_db = row[0] if row and row[0] else None
            cursor.close()
        except Exception as e:
            self.logger.debug(f"Could not capture original schema: {e}")

        merged = {
            "database_catalog": database_list,
            "table_analysis": [],
            "column_analysis": [],
            "column_statistics": [],
            "index_analysis": [],
            "view_analysis": [],
            "routine_analysis": [],
            "function_analysis": [],
            "trigger_analysis": [],
            "constraint_analysis": [],
            "check_constraint_analysis": [],
            "partition_analysis": [],
            "db_object_counts": [],
            "db_storage_engines": [],
            "db_index_types": [],
            "db_column_types": [],
        }

        try:
            for db in database_list:
                try:
                    cursor = self.connection.cursor()
                    cursor.execute("USE " + _quote_identifier(db))
                    cursor.close()
                except Exception as e:
                    self.logger.warning(f"Cannot USE `{db}`, skipping: {e}")
                    continue

                self.logger.info(f"Analyzing database: {db}")

                merged["table_analysis"].extend(self._get_table_analysis())
                merged["column_analysis"].extend(self._get_column_analysis())
                merged["column_statistics"].extend(self._get_column_statistics())
                merged["index_analysis"].extend(self._get_index_analysis())
                merged["view_analysis"].extend(self._get_view_analysis())
                routines = self._get_routine_analysis()
                merged["routine_analysis"].extend(routines)
                merged["function_analysis"].extend(routines)
                merged["trigger_analysis"].extend(self._get_trigger_analysis())
                merged["constraint_analysis"].extend(self._get_constraint_analysis())
                merged["check_constraint_analysis"].extend(
                    self._get_check_constraints()
                )
                merged["partition_analysis"].extend(self._get_partition_analysis())
                merged["db_object_counts"].extend(self._get_db_object_counts())
                merged["db_storage_engines"].extend(self._get_db_storage_engines())
                merged["db_index_types"].extend(self._get_db_index_types())
                merged["db_column_types"].extend(self._get_db_column_types())
        finally:
            if original_db:
                try:
                    cursor = self.connection.cursor()
                    cursor.execute("USE " + _quote_identifier(original_db))
                    cursor.close()
                except Exception as e:
                    self.logger.warning(
                        f"Failed to restore original schema {original_db}: {e}"
                    )

        # Collapse duplicates in case information_schema was global after all
        for key, rows in merged.items():
            if key != "database_catalog" and isinstance(rows, list):
                merged[key] = _dedupe_rows(rows)

        # Sort tables by size descending (they come pre-sorted per-db but not globally)
        merged["table_analysis"].sort(
            key=lambda t: t.get("total_size_bytes", 0), reverse=True
        )

        # A server that scopes information_schema to one database is a proxy,
        # such as Vitess, in front of other servers. Its performance_schema is
        # not known to count the I/O of every server behind it.
        self.add_warning(
            "Index io_counters were not collected, because information_schema "
            "is scoped to one database, as it is through a proxy such as Vitess"
        )

        return merged

    def _user_databases_filter(self, col: str = "table_schema") -> str:
        """SQL fragment limiting `col` to the databases discovery covers.

        A configured database is bound as %s, so run the query with
        self._filter_params.
        """
        if self.database:
            return f"{col} = %s"
        quoted = ", ".join(f"'{db}'" for db in SYSTEM_DATABASES)
        return f"{col} NOT IN ({quoted})"

    @property
    def _filter_params(self) -> tuple:
        return (self.database,) if self.database else ()

    def _get_database_list(self) -> List[str]:
        if self.database:
            return [self.database]
        try:
            cursor = self.connection.cursor()
            cursor.execute("SHOW DATABASES")
            rows = cursor.fetchall()
            cursor.close()
            all_dbs = [row[0] for row in rows]
            return [db for db in all_dbs if db.lower() not in SYSTEM_DATABASES]
        except Exception as e:
            self.add_error(
                f"Failed to get database list: {e}",
                e,
                section="database_catalog",
                code=QUERY_FAILED,
            )
            return []

    def _get_table_analysis(self) -> List[Dict[str, Any]]:
        try:
            query = f"""
                SELECT
                    t.table_schema AS schema_name,
                    t.table_name AS table_name,
                    t.engine AS engine,
                    CAST(COALESCE(t.table_rows, 0) AS SIGNED) AS estimated_rows,
                    CAST(COALESCE(t.data_length, 0) AS SIGNED) AS data_length_bytes,
                    CAST(COALESCE(t.index_length, 0) AS SIGNED) AS index_length_bytes,
                    CAST(COALESCE(t.data_length, 0) + COALESCE(t.index_length, 0) AS SIGNED) AS total_size_bytes,
                    t.row_format AS row_format,
                    t.table_collation AS table_collation,
                    t.create_time AS create_time,
                    t.update_time AS update_time,
                    t.table_comment AS table_comment,
                    CASE WHEN pk.table_name IS NOT NULL THEN 1 ELSE 0 END AS has_primary_key,
                    CASE WHEN uq.table_name IS NOT NULL THEN 1 ELSE 0 END AS has_unique_key
                FROM information_schema.tables t
                LEFT JOIN (
                    SELECT DISTINCT table_schema, table_name
                    FROM information_schema.statistics
                    WHERE index_name = 'PRIMARY'
                ) pk ON t.table_schema = pk.table_schema AND t.table_name = pk.table_name
                LEFT JOIN (
                    SELECT DISTINCT table_schema, table_name
                    FROM information_schema.statistics
                    WHERE non_unique = 0
                ) uq ON t.table_schema = uq.table_schema AND t.table_name = uq.table_name
                WHERE t.table_type = 'BASE TABLE'
                AND {self._user_databases_filter('t.table_schema')}
                ORDER BY total_size_bytes DESC, t.table_name ASC
            """
            return self.execute_query(
                query, self._filter_params, section="table_analysis"
            )
        except Exception as e:
            self.add_error(f"Failed to get table analysis: {e}", e)
            return []

    def _get_index_analysis(self) -> List[Dict[str, Any]]:
        try:
            query = f"""
                SELECT
                    s.table_schema AS schema_name,
                    s.table_name AS table_name,
                    s.index_name AS index_name,
                    s.index_type AS index_type,
                    NOT s.non_unique AS is_unique,
                    s.index_name = 'PRIMARY' AS is_primary,
                    GROUP_CONCAT(s.column_name ORDER BY s.seq_in_index) AS columns,
                    COUNT(*) AS column_count,
                    s.nullable AS nullable,
                    MAX(s.cardinality) AS cardinality,
                    GROUP_CONCAT(s.sub_part ORDER BY s.seq_in_index) AS prefix_lengths
                FROM information_schema.statistics s
                WHERE {self._user_databases_filter('s.table_schema')}
                GROUP BY s.table_schema, s.table_name, s.index_name, s.index_type, s.non_unique, s.nullable
                ORDER BY s.table_schema, s.table_name, s.index_name
            """
            return self.execute_query(
                query, self._filter_params, section="index_analysis"
            )
        except Exception as e:
            self.add_error(f"Failed to get index analysis: {e}", e)
            return []

    def _get_column_statistics(self) -> List[Dict[str, Any]]:
        """Estimate the distinct values of each column that leads an index.

        InnoDB estimates the distinct values of each prefix of an index, and
        information_schema.statistics reports that estimate as the cardinality
        of each key part. The cardinality of the first key part is therefore
        the estimate for the leading column alone. A column that leads several
        indexes gets the largest estimate.

        Three kinds of key part are left out. A prefix key part, such as
        KEY (name(10)), counts distinct prefixes, not values. A functional key
        part names no column. A cardinality of 0 or NULL comes from an empty
        table or from an index with no statistics yet, and says nothing about
        the values.
        """
        query = f"""
            SELECT
                s.table_schema AS schema_name,
                s.table_name AS table_name,
                s.column_name AS column_name,
                MAX(s.cardinality) AS n_distinct
            FROM information_schema.statistics s
            WHERE {self._user_databases_filter('s.table_schema')}
                AND s.seq_in_index = 1
                AND s.column_name IS NOT NULL
                AND s.sub_part IS NULL
                AND s.cardinality > 0
            GROUP BY s.table_schema, s.table_name, s.column_name
            ORDER BY s.table_schema, s.table_name, s.column_name
        """
        return self.execute_query(
            query, self._filter_params, section="column_statistics"
        )

    def _attach_index_io_counters(self, indexes: List[Dict[str, Any]]) -> None:
        """Add the row operations of each index from performance_schema.

        table_io_waits_summary_by_index_usage counts, for each index, the rows
        fetched through it and the rows updated and deleted through it. The
        counts start when the server starts or when someone truncates the
        table. MySQL counts no index scans: a range read that returns 30 rows
        adds 30 fetches, so the counts are not idx_scan.

        An index gets io_counters only when performance_schema has a row for
        it. The server adds the row when it first opens the table, so an index
        of a table that no statement used since the start gets none. When the
        instrument or the consumer is off, the counts can be stale, so no
        index gets io_counters and a warning says why.

        Vitess's vtgate sends a performance_schema read to one shard, so on a
        sharded keyspace the counts are those of one shard. The settings are
        read in three queries, so that each failure has its own reason. The
        first reads only @@version and @@version_comment, which vtgate answers
        itself. The second reads @@performance_schema, and needs no grant. Only
        the third reads performance_schema, and needs SELECT on it.
        """
        server = self.execute_query_single(
            "SELECT @@version AS version, @@version_comment AS version_comment",
            section="index_analysis",
        )
        if not server:
            self.add_warning(
                "Index io_counters were not collected, because the server's "
                "version could not be read"
            )
            return
        if _is_vtgate(server.get("version"), server.get("version_comment")):
            self.add_warning(
                "Index io_counters were not collected, because the server is "
                "Vitess's vtgate, which reads performance_schema on one shard only"
            )
            return
        switch = self.execute_query_single(
            "SELECT @@performance_schema AS enabled", section="index_analysis"
        )
        if not switch:
            self.add_warning(
                "Index io_counters were not collected, because "
                "@@performance_schema could not be read"
            )
            return
        if str(switch.get("enabled")) != "1":
            self.add_warning(
                "Index io_counters were not collected, because "
                "performance_schema is off. Turning it on needs a server restart"
            )
            return
        state = self.execute_query_single(
            """
            SELECT
                (SELECT enabled FROM performance_schema.setup_instruments
                    WHERE name = 'wait/io/table/sql/handler') AS instrument,
                (SELECT enabled FROM performance_schema.setup_consumers
                    WHERE name = 'global_instrumentation') AS consumer
            """,
            section="index_analysis",
        )
        if not state:
            self.add_warning(
                "Index io_counters were not collected, because the "
                "performance_schema settings could not be read. The role needs "
                "SELECT on performance_schema"
            )
            return
        disabled = [
            name
            for name, value in (
                ("the instrument wait/io/table/sql/handler", state.get("instrument")),
                ("the consumer global_instrumentation", state.get("consumer")),
            )
            if str(value).upper() != "YES"
        ]
        if disabled:
            self.add_warning(
                "Index io_counters were not collected, because "
                f"{' and '.join(disabled)} in performance_schema is off"
            )
            return

        rows = self.execute_query(
            f"""
            SELECT
                object_schema AS schema_name,
                object_name AS table_name,
                index_name,
                count_fetch,
                count_update,
                count_delete
            FROM performance_schema.table_io_waits_summary_by_index_usage
            WHERE object_type = 'TABLE'
                AND index_name IS NOT NULL
                AND {self._user_databases_filter('object_schema')}
            """,
            self._filter_params,
            section="index_analysis",
        )
        counters = {
            (row["schema_name"], row["table_name"], row["index_name"]): {
                "rows_fetched": int(row["count_fetch"]),
                "rows_updated": int(row["count_update"]),
                "rows_deleted": int(row["count_delete"]),
            }
            for row in rows
        }
        for index in indexes:
            key = (
                index.get("schema_name"),
                index.get("table_name"),
                index.get("index_name"),
            )
            if key in counters:
                index["io_counters"] = dict(counters[key])

    def _get_view_analysis(self) -> List[Dict[str, Any]]:
        try:
            query = f"""
                SELECT
                    table_schema AS schema_name,
                    table_name AS view_name,
                    view_definition AS view_definition,
                    check_option AS check_option,
                    is_updatable AS is_updatable,
                    definer AS definer,
                    security_type AS security_type
                FROM information_schema.views
                WHERE {self._user_databases_filter()}
                ORDER BY table_schema, table_name
            """
            return self.execute_query(
                query, self._filter_params, section="view_analysis"
            )
        except Exception as e:
            self.add_error(f"Failed to get view analysis: {e}", e)
            return []

    def _get_routine_analysis(self) -> List[Dict[str, Any]]:
        """Each routine with its body and parameters.

        routine_definition is NULL when the role can see the routine but not
        its body, and parameters is None when the parameter list could not be
        read: neither means empty.
        """
        try:
            query = f"""
                SELECT
                    routine_schema AS schema_name,
                    routine_name AS routine_name,
                    routine_type AS type,
                    data_type AS return_type,
                    dtd_identifier AS returns,
                    routine_definition AS routine_definition,
                    definer AS definer,
                    security_type AS security_type,
                    is_deterministic AS is_deterministic,
                    sql_data_access AS sql_data_access,
                    created AS created,
                    last_altered AS last_altered
                FROM information_schema.routines
                WHERE {self._user_databases_filter('routine_schema')}
                ORDER BY routine_schema, routine_type, routine_name
            """
            routines = self.execute_query(
                query, self._filter_params, section="routine_analysis"
            )
        except Exception as e:
            self.add_error(f"Failed to get routine analysis: {e}", e)
            return []

        # Ordinal 0 is a function's return value, already in returns.
        try:
            rows = self.execute_query(
                f"""
                SELECT
                    specific_schema AS schema_name,
                    specific_name AS routine_name,
                    routine_type AS type,
                    ordinal_position AS ordinal_position,
                    parameter_mode AS mode,
                    parameter_name AS name,
                    dtd_identifier AS data_type
                FROM information_schema.parameters
                WHERE ordinal_position > 0
                AND {self._user_databases_filter('specific_schema')}
                ORDER BY specific_schema, specific_name, ordinal_position
                """,
                self._filter_params,
                raise_on_error=True,
            )
        except Exception as e:
            self.add_error(
                f"Failed to get routine parameters: {e}",
                e,
                section="routine_analysis",
                code=QUERY_FAILED,
            )
            for routine in routines:
                routine["parameters"] = None
            return routines

        parameters: Dict[tuple, List[Dict[str, Any]]] = {}
        for row in rows:
            key = (row.pop("schema_name"), row.pop("routine_name"), row.pop("type"))
            parameters.setdefault(key, []).append(row)
        for routine in routines:
            key = (routine["schema_name"], routine["routine_name"], routine["type"])
            routine["parameters"] = parameters.get(key, [])
        return routines

    def _check_trigger_visibility(self) -> None:
        """Warn when information_schema can hide triggers from this user.

        MySQL lists a trigger only to a user with the TRIGGER privilege on its
        table, and discovery does not ask for it, because it also allows
        creating and dropping triggers. Without it an empty trigger list means
        unknown, not none. A grant held through a role is not seen here, so
        that user gets the warning too.
        """
        me = (
            "CONCAT('''', SUBSTRING_INDEX(CURRENT_USER(), '@', 1), '''@''',"
            " SUBSTRING_INDEX(CURRENT_USER(), '@', -1), '''')"
        )
        schema_grant = (
            f"""
            UNION ALL
            SELECT 1 FROM information_schema.schema_privileges
            WHERE privilege_type = 'TRIGGER' AND grantee = {me}
            AND table_schema = %s"""
            if self.database
            else ""
        )
        try:
            rows = self.execute_query(
                f"""
                SELECT 1 FROM information_schema.user_privileges
                WHERE privilege_type = 'TRIGGER' AND grantee = {me}{schema_grant}
                """,
                self._filter_params,
                raise_on_error=True,
            )
        except Exception as e:
            self.logger.debug(f"Could not read the TRIGGER privilege: {e}")
            rows = []
        if not rows:
            self.add_warning(
                "Triggers may be missing: MySQL lists a trigger only to a user "
                "with the TRIGGER privilege on its table, and this user does not "
                "hold it on every table, so trigger_analysis and the trigger "
                "counts may be incomplete."
            )

    def _get_trigger_analysis(self) -> List[Dict[str, Any]]:
        try:
            query = f"""
                SELECT
                    trigger_schema AS schema_name,
                    trigger_name AS trigger_name,
                    event_manipulation AS event,
                    event_object_table AS table_name,
                    action_timing AS timing,
                    action_order AS action_order,
                    action_statement AS statement,
                    definer AS definer,
                    created AS created
                FROM information_schema.triggers
                WHERE {self._user_databases_filter('trigger_schema')}
                ORDER BY trigger_schema, event_object_table, action_timing, event_manipulation, action_order
            """
            return self.execute_query(
                query, self._filter_params, section="trigger_analysis"
            )
        except Exception as e:
            self.add_error(f"Failed to get trigger analysis: {e}", e)
            return []

    def _get_constraint_analysis(self) -> List[Dict[str, Any]]:
        try:
            query = f"""
                SELECT
                    tc.constraint_schema AS schema_name,
                    tc.table_name AS table_name,
                    tc.constraint_name AS constraint_name,
                    tc.constraint_type AS constraint_type,
                    kcu.column_name AS column_name,
                    kcu.referenced_table_schema AS referenced_database,
                    kcu.referenced_table_name AS referenced_table_name,
                    kcu.referenced_column_name AS referenced_column_name,
                    rc.update_rule AS on_update,
                    rc.delete_rule AS on_delete
                FROM information_schema.table_constraints tc
                JOIN information_schema.key_column_usage kcu
                    ON tc.constraint_schema = kcu.constraint_schema
                    AND tc.constraint_name = kcu.constraint_name
                    AND tc.table_name = kcu.table_name
                LEFT JOIN information_schema.referential_constraints rc
                    ON tc.constraint_schema = rc.constraint_schema
                    AND tc.constraint_name = rc.constraint_name
                WHERE {self._user_databases_filter('tc.constraint_schema')}
                ORDER BY tc.constraint_schema, tc.table_name, tc.constraint_name, kcu.ordinal_position
            """
            return self.execute_query(
                query, self._filter_params, section="constraint_analysis"
            )
        except Exception as e:
            self.add_error(f"Failed to get constraint analysis: {e}", e)
            return []

    def _get_partition_analysis(self) -> List[Dict[str, Any]]:
        try:
            query = f"""
                SELECT
                    table_schema AS schema_name,
                    table_name AS table_name,
                    partition_name AS partition_name,
                    subpartition_name AS subpartition_name,
                    partition_method AS partition_method,
                    subpartition_method AS subpartition_method,
                    partition_expression AS partition_expression,
                    subpartition_expression AS subpartition_expression,
                    partition_description AS partition_value,
                    table_rows AS estimated_rows,
                    COALESCE(data_length, 0) + COALESCE(index_length, 0) AS partition_size_bytes
                FROM information_schema.partitions
                WHERE partition_name IS NOT NULL
                AND {self._user_databases_filter()}
                ORDER BY table_schema, table_name, partition_ordinal_position
            """
            return self.execute_query(
                query, self._filter_params, section="partition_analysis"
            )
        except Exception as e:
            self.add_error(f"Failed to get partition analysis: {e}", e)
            return []

    def _get_column_analysis(self) -> List[Dict[str, Any]]:
        """Per-column detail: data types, AUTO_INCREMENT, generated columns, charset.

        generation_expression only exists on MySQL 5.7.6+ / MariaDB 10.2+. On
        older servers selecting it fails the whole statement, so retry without
        it rather than losing every column in the report.
        """
        try:
            return self._column_analysis_query(with_generation_expression=True)
        except Exception as e:
            self.logger.info(
                "information_schema.columns.generation_expression is unavailable "
                f"(requires MySQL 5.7.6+ / MariaDB 10.2+), retrying without it: {e}"
            )

        try:
            rows = self._column_analysis_query(with_generation_expression=False)
        except Exception as e:
            self.add_error(
                f"Failed to get column analysis: {e}",
                e,
                section="column_analysis",
                code=QUERY_FAILED,
            )
            return []

        # Keep the output shape stable across server versions.
        for row in rows:
            row["generation_expression"] = None
        return rows

    def _column_analysis_query(
        self, with_generation_expression: bool
    ) -> List[Dict[str, Any]]:
        generation = (
            ",\n                generation_expression AS generation_expression"
            if with_generation_expression
            else ""
        )
        query = f"""
            SELECT
                table_schema AS schema_name,
                table_name AS table_name,
                column_name AS column_name,
                ordinal_position AS ordinal_position,
                data_type AS data_type,
                column_type AS column_type,
                is_nullable AS is_nullable,
                column_default AS column_default,
                extra AS extra,
                character_set_name AS character_set_name,
                collation_name AS collation_name,
                column_comment AS column_comment{generation}
            FROM information_schema.columns
            WHERE {self._user_databases_filter()}
            ORDER BY table_schema, table_name, ordinal_position
        """
        return self.execute_query(query, self._filter_params, raise_on_error=True)

    def _get_check_constraints(self) -> List[Dict[str, Any]]:
        """CHECK constraints (MySQL 8.0.16+). Gracefully returns empty on older versions."""
        try:
            query = f"""
                SELECT
                    cc.constraint_schema AS schema_name,
                    tc.table_name AS table_name,
                    cc.constraint_name AS constraint_name,
                    cc.check_clause AS check_clause
                FROM information_schema.check_constraints cc
                JOIN information_schema.table_constraints tc
                    ON cc.constraint_schema = tc.constraint_schema
                    AND cc.constraint_name = tc.constraint_name
                    AND tc.constraint_type = 'CHECK'
                WHERE {self._user_databases_filter('cc.constraint_schema')}
                ORDER BY cc.constraint_schema, tc.table_name, cc.constraint_name
            """
            # raise_on_error so the version guard below actually sees the error
            # instead of execute_query filing it as a generic query failure.
            return self.execute_query(query, self._filter_params, raise_on_error=True)
        except Exception as e:
            # information_schema.check_constraints doesn't exist before 8.0.16.
            # Any other error, such as a denied SELECT, is a failed query.
            if _is_missing_table(e):
                self.logger.info(
                    "CHECK constraints not available (requires MySQL 8.0.16+)"
                )
                return []
            self.add_error(
                f"Failed to get check constraints: {e}",
                e,
                section="check_constraint_analysis",
                code=QUERY_FAILED,
            )
            return []

    def _get_db_object_counts(self) -> List[Dict[str, Any]]:
        """Per-database object counts (tables, views, routines, triggers)."""
        try:
            query = f"""
                SELECT
                    t.table_schema AS schema_name,
                    SUM(CASE WHEN t.table_type = 'BASE TABLE' THEN 1 ELSE 0 END) AS table_count,
                    SUM(CASE WHEN t.table_type = 'VIEW' THEN 1 ELSE 0 END) AS view_count,
                    COALESCE(MAX(r.routine_count), 0) AS routine_count,
                    COALESCE(MAX(tr.trigger_count), 0) AS trigger_count
                FROM information_schema.tables t
                LEFT JOIN (
                    SELECT routine_schema, COUNT(*) AS routine_count
                    FROM information_schema.routines
                    GROUP BY routine_schema
                ) r ON t.table_schema = r.routine_schema
                LEFT JOIN (
                    SELECT trigger_schema, COUNT(*) AS trigger_count
                    FROM information_schema.triggers
                    GROUP BY trigger_schema
                ) tr ON t.table_schema = tr.trigger_schema
                WHERE {self._user_databases_filter('t.table_schema')}
                GROUP BY t.table_schema
                ORDER BY t.table_schema
            """
            return self.execute_query(
                query, self._filter_params, section="db_object_counts"
            )
        except Exception as e:
            self.add_error(f"Failed to get db object counts: {e}", e)
            return []

    def _get_db_storage_engines(self) -> List[Dict[str, Any]]:
        """Per-database storage engine distribution."""
        try:
            query = f"""
                SELECT
                    table_schema AS schema_name,
                    engine AS engine,
                    COUNT(*) AS table_count
                FROM information_schema.tables
                WHERE table_type = 'BASE TABLE'
                AND {self._user_databases_filter()}
                GROUP BY table_schema, engine
                ORDER BY table_schema, table_count DESC
            """
            return self.execute_query(
                query, self._filter_params, section="db_storage_engines"
            )
        except Exception as e:
            self.add_error(f"Failed to get db storage engines: {e}", e)
            return []

    def _get_db_index_types(self) -> List[Dict[str, Any]]:
        """Per-database index type distribution."""
        try:
            query = f"""
                SELECT
                    s.table_schema AS schema_name,
                    s.index_type AS index_type,
                    COUNT(DISTINCT CONCAT(s.table_name, '.', s.index_name)) AS index_count
                FROM information_schema.statistics s
                WHERE {self._user_databases_filter('s.table_schema')}
                GROUP BY s.table_schema, s.index_type
                ORDER BY s.table_schema, index_count DESC
            """
            return self.execute_query(
                query, self._filter_params, section="db_index_types"
            )
        except Exception as e:
            self.add_error(f"Failed to get db index types: {e}", e)
            return []

    def _get_db_column_types(self) -> List[Dict[str, Any]]:
        """Per-database column type distribution."""
        try:
            query = f"""
                SELECT
                    table_schema AS schema_name,
                    data_type AS data_type,
                    COUNT(*) AS column_count
                FROM information_schema.columns
                WHERE {self._user_databases_filter()}
                GROUP BY table_schema, data_type
                ORDER BY table_schema, column_count DESC
            """
            return self.execute_query(
                query, self._filter_params, section="db_column_types"
            )
        except Exception as e:
            self.add_error(f"Failed to get db column types: {e}", e)
            return []
