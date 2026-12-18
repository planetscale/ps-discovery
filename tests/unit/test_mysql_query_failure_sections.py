"""Each failed MySQL query names the section of the results it left empty.

A failed query and an empty result both leave a section empty, such as
``trigger_analysis: []``. The analysis gap's ``section`` and ``code`` tell the
two apart without parsing the SQL in the message.
"""

import re
from unittest.mock import MagicMock

import pytest

from planetscale_discovery.database.mysql_analyzers.config_analyzer import (
    MySQLConfigAnalyzer,
)
from planetscale_discovery.database.mysql_analyzers.feature_analyzer import (
    MySQLFeatureAnalyzer,
)
from planetscale_discovery.database.mysql_analyzers.performance_analyzer import (
    MySQLPerformanceAnalyzer,
)
from planetscale_discovery.database.mysql_analyzers.replication_analyzer import (
    MySQLReplicationAnalyzer,
)
from planetscale_discovery.database.mysql_analyzers.schema_analyzer import (
    MySQLSchemaAnalyzer,
)
from planetscale_discovery.database.mysql_analyzers.security_analyzer import (
    MySQLSecurityAnalyzer,
)
from planetscale_discovery.database.mysql_discovery import MySQLDiscovery


def _deny(query, args=None):
    """Refuse a statement as MySQL refuses a user without grants.

    A statement with a FROM clause fails with error 1142, which names the
    first table after FROM, as PyMySQL raises it. Any other statement fails
    with error 1227.
    """
    table = re.search(r"\bFROM\s+(?:\w+\.)?(\w+)", query, re.IGNORECASE)
    if table:
        raise Exception(
            1142,
            "SELECT command denied to user 'discovery'@'%' "
            f"for table '{table.group(1)}'",
        )
    raise Exception(
        1227,
        "Access denied; you need (at least one of) the SUPER, "
        "REPLICATION CLIENT privilege(s) for this operation",
    )


def _denied_connection():
    """A connection on which every query fails, as for a user without grants."""
    cursor = MagicMock()
    cursor.execute.side_effect = _deny
    connection = MagicMock()
    connection.cursor.return_value = cursor
    return connection


@pytest.mark.parametrize(
    "analyzer_class,method,sections",
    [
        (MySQLSchemaAnalyzer, "_get_database_list", ["database_catalog"]),
        (MySQLSchemaAnalyzer, "_get_table_analysis", ["table_analysis"]),
        (MySQLSchemaAnalyzer, "_get_column_analysis", ["column_analysis"]),
        (MySQLSchemaAnalyzer, "_get_index_analysis", ["index_analysis"]),
        (MySQLSchemaAnalyzer, "_get_view_analysis", ["view_analysis"]),
        # The routine list, then its parameters.
        (
            MySQLSchemaAnalyzer,
            "_get_routine_analysis",
            ["routine_analysis", "routine_analysis"],
        ),
        (MySQLSchemaAnalyzer, "_get_trigger_analysis", ["trigger_analysis"]),
        (MySQLSchemaAnalyzer, "_get_constraint_analysis", ["constraint_analysis"]),
        (
            MySQLSchemaAnalyzer,
            "_get_check_constraints",
            ["check_constraint_analysis"],
        ),
        (MySQLSchemaAnalyzer, "_get_partition_analysis", ["partition_analysis"]),
        (MySQLSchemaAnalyzer, "_get_db_object_counts", ["db_object_counts"]),
        (MySQLSchemaAnalyzer, "_get_db_storage_engines", ["db_storage_engines"]),
        (MySQLSchemaAnalyzer, "_get_db_index_types", ["db_index_types"]),
        (MySQLSchemaAnalyzer, "_get_db_column_types", ["db_column_types"]),
        (MySQLFeatureAnalyzer, "_get_variables", ["technologies_detected"]),
        (
            MySQLFeatureAnalyzer,
            "_has_fulltext_indexes",
            ["technologies_detected.full_text_indexing"],
        ),
        (
            MySQLFeatureAnalyzer,
            "_has_spatial_columns",
            ["technologies_detected.geospatial_types"],
        ),
        (
            MySQLFeatureAnalyzer,
            "_has_foreign_keys",
            ["technologies_detected.foreign_keys"],
        ),
        (
            MySQLFeatureAnalyzer,
            "_has_partitions",
            ["technologies_detected.partitioning"],
        ),
        (
            MySQLFeatureAnalyzer,
            "_has_innodb_compression",
            ["technologies_detected.innodb_compression"],
        ),
        (MySQLConfigAnalyzer, "_get_all_variables", ["all_variables"]),
        (MySQLPerformanceAnalyzer, "_collect_status", ["status_counters"]),
        (
            MySQLPerformanceAnalyzer,
            "_get_processlist_summary",
            ["processlist_summary"],
        ),
        (MySQLPerformanceAnalyzer, "_get_lock_analysis", ["lock_analysis.counters"]),
        (MySQLReplicationAnalyzer, "_get_replica_status", ["replica_status"]),
        (MySQLReplicationAnalyzer, "_get_binary_logs", ["binary_logs"]),
        (MySQLReplicationAnalyzer, "_get_binary_log_status", ["binary_log_status"]),
        (MySQLReplicationAnalyzer, "_get_binlog_retention", ["binlog_retention"]),
    ],
)
def test_a_failed_query_names_its_section(analyzer_class, method, sections):
    """Catches a failed query recorded without its code, or with the section
    of another query."""
    analyzer = analyzer_class(_denied_connection())

    getattr(analyzer, method)()

    assert [(e.get("section"), e.get("code")) for e in analyzer.errors] == [
        (section, "query_failed") for section in sections
    ]


def test_a_failed_column_statistics_query_names_its_section():
    analyzer = MySQLSchemaAnalyzer(_denied_connection())

    analyzer._get_column_statistics()

    assert [(e.get("section"), e.get("code")) for e in analyzer.errors] == [
        ("column_statistics", "query_failed")
    ]


_IO_COUNTER_ANSWERS = {
    "@@version AS version": (
        ["version", "version_comment"],
        [("8.0.36", "MySQL Community Server - GPL")],
    ),
    "@@performance_schema": (["enabled"], [(1,)]),
    "setup_instruments": (["instrument", "consumer"], [("YES", "YES")]),
    "table_io_waits_summary_by_index_usage": (
        [
            "schema_name",
            "table_name",
            "index_name",
            "count_fetch",
            "count_update",
            "count_delete",
        ],
        [("app", "orders", "PRIMARY", 30, 2, 1)],
    ),
}


def _connection_denying(denied_marker):
    cursor = MagicMock()

    def execute(query, args=None):
        if denied_marker in query:
            _deny(query, args)
        marker = next(m for m in _IO_COUNTER_ANSWERS if m in query)
        columns, rows = _IO_COUNTER_ANSWERS[marker]
        cursor.description = [(c,) for c in columns]
        cursor.fetchall.return_value = rows

    cursor.execute.side_effect = execute
    connection = MagicMock()
    connection.cursor.return_value = cursor
    return connection


@pytest.mark.parametrize("denied_marker", list(_IO_COUNTER_ANSWERS))
def test_a_failed_index_io_counter_read_names_index_analysis(denied_marker):
    analyzer = MySQLSchemaAnalyzer(_connection_denying(denied_marker))

    analyzer._attach_index_io_counters(
        [{"schema_name": "app", "table_name": "orders", "index_name": "PRIMARY"}]
    )

    assert [(e.get("section"), e.get("code")) for e in analyzer.errors] == [
        ("index_analysis", "query_failed")
    ]


def test_a_failed_trigger_query_is_told_apart_from_no_triggers():
    """The case from #265: both leave trigger_analysis empty, and only the
    gap's section and code say that the query failed."""
    analyzer = MySQLSchemaAnalyzer(_denied_connection())
    discovery = MySQLDiscovery({"host": "h", "user": "u", "database": "d"})

    assert analyzer._get_trigger_analysis() == []
    discovery._collect_analyzer_issues("schema", analyzer)

    gap = discovery.results["analysis_gaps"][0]
    assert gap.get("section") == "trigger_analysis"
    assert gap.get("code") == "query_failed"
    assert gap["description"].startswith(
        "Query execution failed: SELECT trigger_schema AS schema_name"
    )


def _failing_connection(error):
    """A connection on which the one query that the test runs fails."""
    cursor = MagicMock()
    cursor.execute.side_effect = error
    connection = MagicMock()
    connection.cursor.return_value = cursor
    return connection


def test_a_denied_check_constraint_read_is_a_failed_query():
    """Catches a denied read taken for a server older than 8.0.16, because
    its error names the check_constraints table as a missing table's error
    does. The section was then empty, and no gap said why."""
    analyzer = MySQLSchemaAnalyzer(_denied_connection())
    discovery = MySQLDiscovery({"host": "h", "user": "u", "database": "d"})

    assert analyzer._get_check_constraints() == []
    discovery._collect_analyzer_issues("schema", analyzer)

    gaps = discovery.results["analysis_gaps"]
    assert [(g.get("section"), g.get("code")) for g in gaps] == [
        ("check_constraint_analysis", "query_failed")
    ]
    assert gaps[0]["error_message"] == (
        "(1142, \"SELECT command denied to user 'discovery'@'%' "
        "for table 'check_constraints'\")"
    )


@pytest.mark.parametrize(
    "error",
    [
        pytest.param(
            Exception(1109, "Unknown table 'CHECK_CONSTRAINTS' in information_schema"),
            id="1109",
        ),
        pytest.param(
            Exception(
                1146, "Table 'information_schema.check_constraints' doesn't exist"
            ),
            id="1146",
        ),
        # lc_messages set to Spanish: only the error number says the table is
        # missing.
        pytest.param(
            Exception(
                1109, "Tabla desconocida 'CHECK_CONSTRAINTS' en information_schema"
            ),
            id="1109-spanish",
        ),
        pytest.param(
            Exception(
                1146, "La tabla 'information_schema.check_constraints' no existe"
            ),
            id="1146-spanish",
        ),
        # An error without the number: only the text says the table is missing.
        pytest.param(
            Exception("Unknown table 'CHECK_CONSTRAINTS' in information_schema"),
            id="unknown-table-text",
        ),
        pytest.param(
            Exception("Table 'information_schema.check_constraints' doesn't exist"),
            id="doesnt-exist-text",
        ),
    ],
)
def test_a_missing_check_constraints_table_records_no_gap(error):
    """Catches a server older than 8.0.16, which has no CHECK constraints to
    read, reported as a failed query."""
    analyzer = MySQLSchemaAnalyzer(_failing_connection(error))

    assert analyzer._get_check_constraints() == []
    assert analyzer.errors == []
    assert analyzer.warnings == []


@pytest.mark.parametrize(
    "analyzer_class,method,section",
    [
        (MySQLSecurityAnalyzer, "_get_user_summary", "user_summary"),
        (MySQLSecurityAnalyzer, "_get_auth_plugin_distribution", "auth_plugins"),
        (MySQLSecurityAnalyzer, "_get_ssl_status", "ssl_status"),
        (MySQLSecurityAnalyzer, "_get_grant_summary", "grant_summary"),
        (MySQLSecurityAnalyzer, "_get_password_policy", "password_policy"),
        (MySQLSecurityAnalyzer, "_get_current_user_grants", "current_user_grants"),
        (MySQLConfigAnalyzer, "_get_rds_configuration", "rds_config"),
    ],
)
def test_a_failed_query_reported_as_a_warning_names_its_section(
    analyzer_class, method, section
):
    """Catches a failed query that is reported as a warning without its code,
    or with the section of another query."""
    analyzer = analyzer_class(_denied_connection())

    getattr(analyzer, method)()

    assert [(w.get("section"), w.get("code")) for w in analyzer.warnings] == [
        (section, "query_failed")
    ]


@pytest.mark.parametrize(
    "analyzer_class,method",
    [
        (MySQLSecurityAnalyzer, "_get_user_summary"),
        (MySQLSecurityAnalyzer, "_get_auth_plugin_distribution"),
        (MySQLSecurityAnalyzer, "_get_ssl_status"),
        (MySQLSecurityAnalyzer, "_get_grant_summary"),
        (MySQLSecurityAnalyzer, "_get_current_user_grants"),
        (MySQLConfigAnalyzer, "_get_rds_configuration"),
        (MySQLConfigAnalyzer, "_get_version_info"),
        (MySQLPerformanceAnalyzer, "_get_status_counters"),
        (MySQLPerformanceAnalyzer, "_get_processlist_summary"),
    ],
)
def test_the_error_dict_of_a_failed_query_carries_its_code(analyzer_class, method):
    """Catches the gap that the error dict in the results produces being left
    without a code, beside a coded gap for the same failure."""
    analyzer = analyzer_class(_denied_connection())

    result = getattr(analyzer, method)()

    assert "error" in result
    assert result.get("code") == "query_failed"
