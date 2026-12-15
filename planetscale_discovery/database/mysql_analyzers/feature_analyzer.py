"""
MySQL Feature/Technology Detection Module
Detects MySQL features relevant to PlanetScale migration assessment.
"""

from typing import Dict, Any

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


class MySQLFeatureAnalyzer(DatabaseAnalyzer):
    """Detects MySQL technologies and features for migration assessment."""

    def __init__(self, connection, config=None, logger=None):
        super().__init__(connection, config or {}, logger)
        # mysql.database: limit the schema checks to this database. Empty means
        # every non-system database on the server.
        self.database = self.config.get("database") or ""

    def analyze(self) -> Dict[str, Any]:
        variables = self._get_variables()
        results = {
            "technologies_detected": self._detect_technologies(variables),
        }
        return results

    def _get_variables(self) -> Dict[str, str]:
        try:
            cursor = self.connection.cursor()
            cursor.execute("SHOW GLOBAL VARIABLES")
            rows = cursor.fetchall()
            cursor.close()
            return {row[0]: row[1] for row in rows}
        except Exception as e:
            self.add_error(
                f"Failed to get variables for feature detection: {e}",
                e,
                section="technologies_detected",
                code=QUERY_FAILED,
            )
            return {}

    def _detect_technologies(self, variables: Dict[str, str]) -> Dict[str, Any]:
        techs = {
            "full_text_indexing": self._has_fulltext_indexes(),
            "geospatial_types": self._has_spatial_columns(),
            "foreign_keys": self._has_foreign_keys(),
            "partitioning": self._has_partitions(),
            "innodb_compression": self._has_innodb_compression(),
            "ssl": self._detect_ssl(variables),
            "explicit_lock_tables": self._detect_lock_tables(),
            "xa_transactions": self._detect_xa(),
            "prepared_statements": self._detect_prepared_stmts(variables),
            "galera_cluster": self._detect_galera(variables),
        }
        return techs

    def _has_fulltext_indexes(self) -> bool:
        try:
            filter_clause = self._user_schema_filter("s.table_schema")
            query = f"""
                SELECT COUNT(*) AS cnt
                FROM information_schema.statistics s
                WHERE s.index_type = 'FULLTEXT'
                AND {filter_clause}
            """
            result = self.execute_query_single(
                query,
                self._filter_params,
                section="technologies_detected.full_text_indexing",
            )
            return int(result.get("cnt", 0)) > 0
        except Exception:
            return False

    def _has_spatial_columns(self) -> bool:
        try:
            filter_clause = self._user_schema_filter("table_schema")
            query = f"""
                SELECT COUNT(*) AS cnt
                FROM information_schema.columns
                WHERE data_type IN (
                    'geometry', 'point', 'linestring', 'polygon',
                    'multipoint', 'multilinestring', 'multipolygon', 'geometrycollection'
                )
                AND {filter_clause}
            """
            result = self.execute_query_single(
                query,
                self._filter_params,
                section="technologies_detected.geospatial_types",
            )
            return int(result.get("cnt", 0)) > 0
        except Exception:
            return False

    def _has_foreign_keys(self) -> bool:
        try:
            filter_clause = self._user_schema_filter("constraint_schema")
            query = f"""
                SELECT COUNT(*) AS cnt
                FROM information_schema.referential_constraints
                WHERE {filter_clause}
            """
            result = self.execute_query_single(
                query,
                self._filter_params,
                section="technologies_detected.foreign_keys",
            )
            return int(result.get("cnt", 0)) > 0
        except Exception:
            return False

    def _has_partitions(self) -> bool:
        try:
            filter_clause = self._user_schema_filter("table_schema")
            query = f"""
                SELECT COUNT(*) AS cnt
                FROM information_schema.partitions
                WHERE partition_name IS NOT NULL
                AND {filter_clause}
            """
            result = self.execute_query_single(
                query,
                self._filter_params,
                section="technologies_detected.partitioning",
            )
            return int(result.get("cnt", 0)) > 0
        except Exception:
            return False

    def _has_innodb_compression(self) -> bool:
        try:
            filter_clause = self._user_schema_filter("table_schema")
            query = f"""
                SELECT COUNT(*) AS cnt
                FROM information_schema.tables
                WHERE row_format = 'Compressed'
                AND engine = 'InnoDB'
                AND {filter_clause}
            """
            result = self.execute_query_single(
                query,
                self._filter_params,
                section="technologies_detected.innodb_compression",
            )
            return int(result.get("cnt", 0)) > 0
        except Exception:
            return False

    def _detect_ssl(self, variables: Dict[str, str]) -> bool:
        have_ssl = variables.get("have_ssl", "").upper()
        return have_ssl == "YES"

    def _detect_lock_tables(self) -> bool:
        """Detect LOCK TABLES usage from status counters."""
        try:
            cursor = self.connection.cursor()
            cursor.execute("SHOW GLOBAL STATUS LIKE 'Com_lock_tables'")
            row = cursor.fetchone()
            cursor.close()
            if row:
                return int(row[1]) > 0
        except Exception:
            pass
        return False

    def _detect_xa(self) -> bool:
        """Detect XA transaction usage from the Com_xa_* command counters."""
        try:
            cursor = self.connection.cursor()
            cursor.execute("SHOW GLOBAL STATUS LIKE 'Com_xa_%'")
            rows = cursor.fetchall()
            cursor.close()
            for row in rows:
                value = row[1]
                if str(value).isdigit() and int(value) > 0:
                    return True
        except Exception:
            pass
        return False

    def _detect_prepared_stmts(self, variables: Dict[str, str]) -> bool:
        try:
            cursor = self.connection.cursor()
            cursor.execute("SHOW GLOBAL STATUS LIKE 'Prepared_stmt_count'")
            row = cursor.fetchone()
            cursor.close()
            if row:
                return int(row[1]) > 0
        except Exception:
            pass
        return False

    def _detect_galera(self, variables: Dict[str, str]) -> bool:
        """Detect an active Galera cluster: wsrep_on=ON with a real wsrep_provider loaded."""
        if (variables.get("wsrep_on") or "").upper() != "ON":
            return False
        provider = (variables.get("wsrep_provider") or "").strip().lower()
        return provider not in ("", "none")

    def _user_schema_filter(self, col: str) -> str:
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
