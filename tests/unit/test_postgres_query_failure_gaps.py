"""A failed PostgreSQL read records an analysis gap, once.

A failed read and an empty result both leave a section empty, such as
``view_analysis: []``. Before, a failed read was only logged, so the report
said "none" where it should say "not read". Now a section read that fails
records an error, and a read that fails for some items records one warning.
A section that returns ``{"error": ...}`` already reaches a gap through the
results, so it records nothing more.
"""

import re

import pytest

from planetscale_discovery.database.analyzers.config_analyzer import ConfigAnalyzer
from planetscale_discovery.database.analyzers.data_size_analyzer import (
    DataSizeAnalyzer,
)
from planetscale_discovery.database.analyzers.feature_analyzer import FeatureAnalyzer
from planetscale_discovery.database.analyzers.performance_analyzer import (
    PerformanceAnalyzer,
)
from planetscale_discovery.database.analyzers.schema_analyzer import SchemaAnalyzer
from planetscale_discovery.database.analyzers.security_analyzer import (
    SecurityAnalyzer,
)
from planetscale_discovery.database.discovery import PostgreSQLDiscovery
from tests.fixtures.database_responses import FakeConnection

VERSION = ("SHOW server_version_num", [{"server_version_num": "160004"}])


def _deny(sql, params):
    """Refuse a read as PostgreSQL refuses a role without the privilege.

    The error names the first relation after FROM, as the server does.
    """
    relation = re.search(r"\bFROM\s+([\w.]+)", sql, re.IGNORECASE)
    name = relation.group(1) if relation else "unknown"
    raise Exception(f"permission denied for table {name}")


def _denied_connection():
    """Every read fails. SHOW needs no privilege, so the version is known."""
    return FakeConnection([VERSION, ("", _deny)])


def _gaps(module, analyzer):
    """Run the analyzer and return the gaps it records."""
    results = analyzer.analyze()
    discovery = PostgreSQLDiscovery({"host": "h", "user": "u", "database": "d"})
    discovery._extract_analysis_gaps(module, results)
    discovery._collect_analyzer_issues(module, analyzer)
    return discovery.results["analysis_gaps"]


def _in_results(module, *sections):
    return [f"Failed to analyze {section} in {module}" for section in sections]


@pytest.mark.parametrize(
    "module,make_analyzer,expected",
    [
        pytest.param(
            "config",
            ConfigAnalyzer,
            _in_results(
                "config",
                "version_info",
                "runtime_settings",
                "memory_settings",
                "connection_settings",
                "wal_settings",
                "replication_settings",
                "security_settings",
                "performance_settings",
            )
            + [
                "Failed to get server settings",
                "Failed to get modified settings",
                "Failed to get restart-required settings",
            ],
            id="config",
        ),
        pytest.param(
            "schema",
            SchemaAnalyzer,
            [
                "Failed to count temp schemas",
                "Failed to get database catalog",
                "Failed to get schema inventory",
                "Failed to get table analysis",
                "Failed to get index analysis",
                "Failed to get constraint analysis",
                "Failed to get function analysis",
                "Failed to get trigger analysis",
                "Failed to get view analysis",
                "Failed to get sequence analysis",
                "Failed to get partition analysis",
                "Failed to get inheritance analysis",
                # These recorded an error before this change.
                "Failed to get operator analysis",
                "Failed to get aggregate analysis",
                "Failed to get cast analysis",
                "Failed to get collation analysis",
                "Failed to get operator class analysis",
                "Failed to get operator family analysis",
                "Failed to get role search_path analysis",
                "Failed to get rule analysis",
            ],
            id="schema",
        ),
        pytest.param(
            "performance",
            PerformanceAnalyzer,
            _in_results(
                "performance",
                "connection_analysis",
                "query_performance",
                "index_usage",
                "resource_utilization",
                "cache_performance",
                "lock_analysis",
                "replication_lag",
            )
            + [
                "Failed to get table statistics",
                "Failed to get database activity",
                "Failed to get wait events",
            ],
            id="performance",
        ),
        pytest.param(
            "security",
            SecurityAnalyzer,
            _in_results(
                "security",
                "user_role_analysis",
                "permission_analysis",
                "authentication_config",
                "security_settings",
                "row_level_security",
                "ssl_configuration",
            )
            + [
                "Failed to get privilege escalation analysis",
                "Failed to get default privileges",
            ],
            id="security",
        ),
        pytest.param(
            "features",
            FeatureAnalyzer,
            _in_results(
                "features",
                "extensions_analysis",
                "custom_data_types",
                "advanced_column_types",
                "full_text_search",
                "foreign_data_wrappers",
                "publication_subscription",
                "partitioning_features",
                "large_objects",
            )
            + [
                "Failed to get background workers",
                "Failed to get event triggers",
            ],
            id="features",
        ),
        pytest.param(
            "data_size",
            lambda connection: DataSizeAnalyzer(connection, config={"enabled": True}),
            ["Failed to get tables to analyze"],
            id="data_size",
        ),
    ],
)
def test_each_failed_section_records_one_gap(module, make_analyzer, expected):
    """Catches a failed section read that records no gap, so its empty
    result reads as "none", and a failure that records two gaps: one from
    its {"error": ...} result and one from an analyzer error. Also catches
    an analyzer error recorded without the server's error, which leaves the
    gap with its own description as the reason."""
    analyzer = make_analyzer(_denied_connection())

    gaps = _gaps(module, analyzer)

    assert sorted(gap["description"] for gap in gaps) == sorted(expected)
    without_reason = [
        gap["description"]
        for gap in gaps
        if not gap["description"].startswith("Failed to analyze ")
        and not re.fullmatch(
            r"permission denied for table [\w.]+", gap["error_message"]
        )
    ]
    assert without_reason == []


def test_a_failed_section_error_keeps_the_server_error():
    """The gap's error_message is the server's reason, so a reader can act on
    it, as for the sections that recorded an error before."""
    analyzer = SchemaAnalyzer(_denied_connection())
    discovery = PostgreSQLDiscovery({"host": "h", "user": "u", "database": "d"})

    assert analyzer._get_view_analysis() == []
    discovery._collect_analyzer_issues("schema", analyzer)

    assert [
        (gap["description"], gap["error_message"])
        for gap in discovery.results["analysis_gaps"]
    ] == [("Failed to get view analysis", "permission denied for table pg_depend")]


# Partial reads: the section's own read succeeds, and a read for each item
# fails for one item only. The warning names that item and not the other.


def _fail_for(value, rows):
    """A handler that refuses the read bound to value and answers others.

    Its error ends in a newline, as psycopg2's errors do.
    """

    def respond(sql, params):
        if params and value in params:
            raise Exception(f"permission denied for {value}\n")
        return rows

    return respond


def _schema_tables():
    """Two tables, the second a partitioned table that is also a partition."""
    return [
        {
            "schema_name": "app",
            "table_name": "orders",
            "table_oid": 101,
            "table_type": "r",
            "is_partition": False,
        },
        {
            "schema_name": "audit",
            "table_name": "events",
            "table_oid": 202,
            "table_type": "p",
            "is_partition": True,
        },
    ]


PARTIAL_READS = [
    pytest.param(
        lambda: SchemaAnalyzer(
            FakeConnection(
                [
                    VERSION,
                    (
                        "FROM pg_database d",
                        [{"database_name": "app"}, {"database_name": "billing"}],
                    ),
                    ("FROM pg_db_role_setting", _fail_for("billing", [])),
                ]
            )
        ),
        "_get_database_catalog",
        "Could not get settings for 1 database(s): billing. "
        "First error: permission denied for billing",
        id="database settings",
    ),
    pytest.param(
        lambda: SchemaAnalyzer(
            FakeConnection(
                [
                    VERSION,
                    (
                        "n.oid as schema_oid",
                        [
                            {"schema_name": "app", "schema_oid": 11},
                            {"schema_name": "audit", "schema_oid": 22},
                        ],
                    ),
                    ("table_name = 'schema_privileges'", []),
                    ("aclexplode(nspacl)", _fail_for("audit", [])),
                    ("as table_count", _fail_for(11, [{"table_count": 1}])),
                ]
            )
        ),
        "_get_schema_inventory",
        [
            "Could not get privileges for 1 schema(s): audit. "
            "First error: permission denied for audit",
            "Could not get object counts for 1 schema(s): app. "
            "First error: permission denied for 11",
        ],
        id="schema privileges and object counts",
    ),
    pytest.param(
        lambda: SchemaAnalyzer(
            FakeConnection(
                [
                    VERSION,
                    ("c.oid as table_oid", _schema_tables()),
                    ("as column_name", _fail_for(101, [])),
                    ("FROM pg_stats", _fail_for("events", [])),
                    ("parent_ns.nspname", _fail_for(202, [])),
                    ("pg_get_partkeydef(%s::oid)", _fail_for(202, [])),
                ]
            )
        ),
        "_get_table_analysis",
        [
            "Could not get columns for 1 table(s): app.orders. "
            "First error: permission denied for 101",
            "Could not get statistics for 1 table(s): audit.events. "
            "First error: permission denied for events",
            "Could not get parent table for 1 table(s): audit.events. "
            "First error: permission denied for 202",
            "Could not get partition key for 1 table(s): audit.events. "
            "First error: permission denied for 202",
        ],
        id="table details",
    ),
    pytest.param(
        lambda: SchemaAnalyzer(
            FakeConnection(
                [
                    VERSION,
                    (
                        "as index_definition",
                        [
                            {"schema_name": "app", "index_name": "orders_pkey"},
                            {"schema_name": "audit", "index_name": "events_pkey"},
                        ],
                    ),
                    ("FROM pg_stat_user_indexes", _fail_for("events_pkey", [])),
                ]
            )
        ),
        "_get_index_analysis",
        "Could not get usage stats for 1 index(es): audit.events_pkey. "
        "First error: permission denied for events_pkey",
        id="index usage",
    ),
    pytest.param(
        lambda: FeatureAnalyzer(
            FakeConnection(
                [
                    VERSION,
                    (
                        "e.extrelocatable",
                        [{"extname": "pgcrypto"}, {"extname": "hstore"}],
                    ),
                    ("as depends_on", []),
                    ("as foreign_tables", _fail_for("hstore", [{"tables": 0}])),
                ]
            )
        ),
        "_get_extensions_analysis",
        "Could not get object counts for 1 extension(s): hstore. "
        "First error: permission denied for hstore",
        id="extension objects",
    ),
    pytest.param(
        lambda: FeatureAnalyzer(
            FakeConnection(
                [
                    VERSION,
                    (
                        "t.typtype = 'e'",
                        [
                            {"schema_name": "app", "type_name": "mood"},
                            {"schema_name": "app", "type_name": "size"},
                        ],
                    ),
                    ("as usage_count", _fail_for("app.size", [{"usage_count": 2}])),
                ]
            )
        ),
        "_get_custom_data_types",
        "Could not get usage for 1 type(s): app.size. "
        "First error: permission denied for app.size",
        id="type usage",
    ),
    pytest.param(
        lambda: FeatureAnalyzer(
            FakeConnection(
                [
                    VERSION,
                    ("t.typname = 'hstore'", Exception("statement timeout\n")),
                    ("('geometry', 'geography')", Exception("connection lost\n")),
                ]
            )
        ),
        "_get_advanced_column_types",
        [
            "Could not get hstore columns: statement timeout",
            "Could not get spatial columns: connection lost",
        ],
        id="hstore and spatial columns",
    ),
    pytest.param(
        lambda: FeatureAnalyzer(
            FakeConnection(
                [
                    VERSION,
                    ("FROM pg_foreign_server s", [{"server_name": "remote"}]),
                    (
                        "FROM pg_user_mapping",
                        Exception("permission denied for table pg_user_mapping\n"),
                    ),
                ]
            )
        ),
        "_get_foreign_data_wrappers",
        "Could not read user mappings from pg_user_mapping: "
        "permission denied for table pg_user_mapping",
        id="user mappings",
    ),
    pytest.param(
        lambda: FeatureAnalyzer(
            FakeConnection(
                [
                    VERSION,
                    (
                        "FROM pg_subscription",
                        Exception("permission denied for table pg_subscription\n"),
                    ),
                ]
            )
        ),
        "_get_publication_subscription",
        "Could not read subscriptions: permission denied for table pg_subscription",
        id="subscriptions",
    ),
    pytest.param(
        lambda: FeatureAnalyzer(
            FakeConnection(
                [
                    VERSION,
                    (
                        "pg_get_partkeydef(c.oid)",
                        [
                            {"schema_name": "app", "table_name": "orders"},
                            {"schema_name": "audit", "table_name": "events"},
                        ],
                    ),
                    (
                        "as partition_count",
                        _fail_for("events", [{"partition_count": 4}]),
                    ),
                ]
            )
        ),
        "_get_partitioning_features",
        "Could not get partition count for 1 table(s): audit.events. "
        "First error: permission denied for events",
        id="partition counts",
    ),
    pytest.param(
        lambda: ConfigAnalyzer(
            FakeConnection(
                [
                    VERSION,
                    ("SELECT version()", [{"version": "PostgreSQL 16.4"}]),
                    ("'block_size'", Exception("statement timeout\n")),
                ]
            )
        ),
        "_get_version_info",
        "Could not get compile info: statement timeout",
        id="compile info",
    ),
    pytest.param(
        lambda: SecurityAnalyzer(
            FakeConnection(
                [
                    VERSION,
                    ("passwordcheck.%", Exception("statement timeout\n")),
                ]
            )
        ),
        "_get_authentication_config",
        "Could not get password policies: statement timeout",
        id="password policies",
    ),
]


@pytest.mark.parametrize("make_analyzer,method,expected", PARTIAL_READS)
def test_a_partial_read_records_a_warning(make_analyzer, method, expected):
    """Catches a read that fails for some items, which left the item without
    the detail, or out of a count, with no gap to say so."""
    analyzer = make_analyzer()
    expected = [expected] if isinstance(expected, str) else expected

    result = getattr(analyzer, method)()

    assert not (isinstance(result, dict) and "error" in result)
    assert [w["message"] for w in analyzer.warnings] == expected
    assert analyzer.errors == []


def _data_size_connection():
    """Two tables of two text columns. The column list of one table, and the
    size read of one column of the other, fail."""

    def columns(sql, params):
        if params[1] == "events":
            raise Exception("permission denied for table events\n")
        return [
            {"column_name": name, "data_type": "text", "storage_strategy": "EXTENDED"}
            for name in ("body", "note")
        ]

    def sizes(sql, params):
        if "pg_column_size(note)" in sql:
            raise Exception("permission denied for table orders\n")
        return [
            {
                "total_rows": 10,
                "count_gt_1kb": 0,
                "count_gt_64kb": 0,
                "max_size_bytes": 100,
                "avg_size_bytes": 50,
                "max_size_human": "100 bytes",
                "avg_size_human": "50 bytes",
            }
        ]

    tables = [
        {
            "schema_name": "app",
            "table_name": name,
            "table_oid": oid,
            "size_bytes": 8192,
            "size_gb": 0.0,
            "estimated_rows": 10,
        }
        for name, oid in (("orders", 1), ("events", 2))
    ]
    return FakeConnection(
        [
            ("as size_gb", tables),
            ("as storage_strategy", columns),
            ("pg_column_size", sizes),
        ]
    )


def test_a_data_size_read_that_fails_records_a_warning():
    """Catches a table whose column list failed, which dropped out of both
    tables_analyzed and tables_skipped, and a column whose size read failed,
    which dropped out of its table's columns. Neither recorded a gap."""
    analyzer = DataSizeAnalyzer(_data_size_connection(), config={"enabled": True})

    results = analyzer.analyze()

    assert [t["table"] for t in results["tables_analyzed"]] == ["orders"]
    assert [c["column_name"] for c in results["tables_analyzed"][0]["columns"]] == [
        "body"
    ]
    assert [w["message"] for w in analyzer.warnings] == [
        "Could not get column sizes for 1 table(s): app.events. "
        "First error: permission denied for table events",
        "Could not get sizes for 1 column(s): app.orders.note. "
        "First error: permission denied for table orders",
    ]


def test_a_failed_table_analysis_records_a_warning(monkeypatch):
    """Catches a table whose analysis raised, which dropped out of both
    tables_analyzed and tables_skipped with no gap."""
    analyzer = DataSizeAnalyzer(_data_size_connection(), config={"enabled": True})

    def broken(schema_name, table_name):
        raise Exception(f"connection lost at {table_name}\n")

    monkeypatch.setattr(analyzer, "_get_columns_to_check", broken)

    analyzer.analyze()

    assert [w["message"] for w in analyzer.warnings] == [
        "Could not get column sizes for 2 table(s): app.orders, app.events. "
        "First error: connection lost at orders"
    ]


class TestPartialReadWarning:
    def test_no_failure_records_no_warning(self):
        """Catches a warning, or an error that empties the section, recorded
        for a read that failed for no item."""
        analyzer = SchemaAnalyzer(
            FakeConnection(
                [
                    VERSION,
                    (
                        "FROM pg_database d",
                        [{"database_name": "app"}, {"database_name": "billing"}],
                    ),
                    ("FROM pg_db_role_setting", [{"config_setting": "work_mem=64MB"}]),
                ]
            )
        )

        databases = analyzer._get_database_catalog()

        assert [(d["database_name"], d["database_settings"]) for d in databases] == [
            ("app", ["work_mem=64MB"]),
            ("billing", ["work_mem=64MB"]),
        ]
        assert analyzer.warnings == []
        assert analyzer.errors == []

    def test_many_failures_record_one_warning_with_five_names(self):
        """Catches a gap for each item, which buries the report when a lost
        connection fails the read for every table, and a list of names that
        grows with the database."""
        analyzer = SchemaAnalyzer(FakeConnection([]))
        failures = [(f"app.t{i}", Exception(f"error {i}")) for i in range(1, 8)]

        analyzer.add_partial_read_warning("columns", "table(s)", failures)

        assert [w["message"] for w in analyzer.warnings] == [
            "Could not get columns for 7 table(s): "
            "app.t1, app.t2, app.t3, app.t4, app.t5 and 2 more. "
            "First error: error 1"
        ]

    def test_five_failures_name_each_item(self):
        """Catches "and 0 more" added when the names fit."""
        analyzer = SchemaAnalyzer(FakeConnection([]))
        failures = [(f"app.t{i}", Exception("x")) for i in range(1, 6)]

        analyzer.add_partial_read_warning("columns", "table(s)", failures)

        assert [w["message"] for w in analyzer.warnings] == [
            "Could not get columns for 5 table(s): "
            "app.t1, app.t2, app.t3, app.t4, app.t5. First error: x"
        ]

    def test_a_partial_read_reaches_a_gap(self):
        """The warning becomes an analysis gap, which is what a reader sees."""
        analyzer = SchemaAnalyzer(FakeConnection([]))
        discovery = PostgreSQLDiscovery({"host": "h", "user": "u", "database": "d"})

        analyzer.add_partial_read_warning(
            "settings", "database(s)", [("billing", Exception("denied"))]
        )
        discovery._collect_analyzer_issues("schema", analyzer)

        assert [
            (gap["type"], gap["description"])
            for gap in discovery.results["analysis_gaps"]
        ] == [
            (
                "analysis_warning",
                "Could not get settings for 1 database(s): billing. "
                "First error: denied",
            )
        ]
