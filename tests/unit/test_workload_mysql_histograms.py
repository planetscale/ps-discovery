"""MySQL distributions: the histograms of declared columns, and histograms.tsv."""

import json
from types import SimpleNamespace

import pytest

from planetscale_discovery.config.config_manager import MySQLConfig, WorkloadConfig
from planetscale_discovery.workload.cli_workload import handle_workload
from planetscale_discovery.workload.mysql import bundle, capture, histograms
from planetscale_discovery.workload.mysql import cli as mysql_cli
from planetscale_discovery.workload.store import WorkloadStore
from tests.fixtures.database_responses import MySQLFakeConnection
from tests.unit.test_workload_mysql import live_server, merged_with

# As MySQL 8.0.46 gave them for shop.orders after ANALYZE TABLE ... UPDATE HISTOGRAM.
STATUS = (
    '{"buckets": [["base64:type254:eA==", 0.6], ["base64:type254:eQ==", 1.0]], '
    '"data-type": "string", "null-values": 0.0, "collation-id": 255, '
    '"last-updated": "2026-11-29 22:16:57.434139", "sampling-rate": 1.0, '
    '"histogram-type": "singleton", "number-of-buckets-specified": 8}'
)
CUSTOMER = (
    '{"buckets": [[1, 0.6], [2, 1.0]], "data-type": "int", "null-values": 0.0, '
    '"collation-id": 8, "last-updated": "2026-11-29 22:16:57.433615", '
    '"sampling-rate": 0.5, "histogram-type": "singleton", '
    '"number-of-buckets-specified": 8}'
)
NOTE = (
    '{"buckets": [["base64:type254:YW5uQGV4YW1wbGUuY29t", 1.0]], '
    '"data-type": "string", "null-values": 0.0, "collation-id": 255, '
    '"last-updated": "2026-11-29 22:16:57.434078", "sampling-rate": 1.0, '
    '"histogram-type": "singleton", "number-of-buckets-specified": 8}'
)

COLUMNS = [
    {"db": "shop", "name": "orders", "col": "id", "type": "int"},
    {"db": "shop", "name": "orders", "col": "customer_id", "type": "int"},
    {"db": "shop", "name": "orders", "col": "status", "type": "varchar"},
    {"db": "shop", "name": "orders", "col": "note", "type": "text"},
    {"db": "shop", "name": "orders", "col": "kind", "type": "enum"},
    {"db": "shop", "name": "customers", "col": "id", "type": "int"},
    {"db": "crm", "name": "leads", "col": "status", "type": "varchar"},
    {
        "db": "shop",
        "name": "open_orders",
        "col": "status",
        "type": "varchar",
        "view": True,
    },
]

STATS = [
    {"db": "shop", "name": "orders", "col": "status", "histogram": STATUS},
    {"db": "shop", "name": "orders", "col": "customer_id", "histogram": CUSTOMER},
    {"db": "shop", "name": "orders", "col": "note", "histogram": NOTE},
]


def columns_of(sql, params):
    """Answer as the server does: only the databases bound, and a view's
    columns unless the query keeps base tables only."""
    base_only = "t.table_type = 'BASE TABLE'" in sql
    return [
        {k: v for k, v in c.items() if k != "view"}
        for c in COLUMNS
        if c["db"] in (params or ()) and not (base_only and c.get("view"))
    ]


def stats_for(sql, params, stats=STATS):
    """Answer as the server does: only the (schema, table, column) bound."""
    bound = iter(params or ())
    wanted = set(zip(bound, bound, bound))
    return [dict(s) for s in stats if (s["db"], s["name"], s["col"]) in wanted]


def server(stats=stats_for):
    return MySQLFakeConnection(
        [
            ("information_schema.columns", columns_of),
            ("information_schema.column_statistics", stats),
        ]
    )


def target(db, table, column, kind="varchar"):
    return {"schema": db, "table": table, "column": column, "type": kind}


# ---------------------------------------------------------------------------
# resolving the declaration
# ---------------------------------------------------------------------------


class TestResolve:
    def test_the_inventory_is_read_for_the_databases_in_scope(self):
        connection = server()
        found = histograms.inventory(connection, ["shop"])
        assert ("shop", "orders", "status", "varchar") in found
        assert all(hit[0] == "shop" for hit in found)
        sql, params = connection.executed[0]
        assert (
            "WHERE t.table_type = 'BASE TABLE' AND c.table_schema IN (%s)"
            in " ".join(sql.split())
        )
        assert params == ("shop",)

    def test_a_view_column_is_not_a_target(self):
        """Catches a view's column declared, reported missing forever, and given
        an ANALYZE TABLE that MySQL rejects for a view."""
        targets, _ = histograms.resolve(server(), ["shop"], ["status"], [])
        assert [histograms.name(t) for t in targets] == ["shop.orders.status"]

    def test_by_column_names_the_column_in_every_table(self):
        targets, problems = histograms.resolve(
            server(), ["shop", "crm"], ["status"], []
        )
        assert [histograms.name(t) for t in targets] == [
            "crm.leads.status",
            "shop.orders.status",
        ]
        assert problems == []

    def test_explicit_names_one_column(self):
        targets, _ = histograms.resolve(
            server(), ["shop"], [], ["shop.orders.customer_id"]
        )
        assert [histograms.name(t) for t in targets] == ["shop.orders.customer_id"]

    def test_a_declaration_matching_nothing_is_a_problem(self):
        _, problems = histograms.resolve(server(), ["shop"], ["missing_col"], [])
        assert problems == [
            "distributions: by_column 'missing_col' matched no column in the "
            "databases in scope — skipped, named"
        ]

    def test_a_type_the_planner_cannot_read_is_a_problem(self):
        """Catches an enum's values shipped for a histogram the planner refuses."""
        _, problems = histograms.resolve(server(), ["shop"], [], ["shop.orders.kind"])
        assert problems == [
            "distributions: shop.orders.kind: a enum column's histogram does not "
            "hold the values a query binds, so the planner cannot read it"
        ]

    def test_a_refused_column_is_not_a_target(self):
        """Catches a refused column read anyway at collect, where a problem
        is only a note."""
        targets, problems = histograms.resolve(
            server(), ["shop"], [], ["shop.orders.kind", "shop.orders.status"]
        )
        assert [histograms.name(t) for t in targets] == ["shop.orders.status"]
        assert len(problems) == 1

    @pytest.mark.parametrize(
        "kind",
        [
            "int",
            "bigint",
            "year",
            "decimal",
            "double",
            "date",
            "datetime",
            "varchar",
            "text",
        ],
    )
    def test_types_the_planner_reads(self, kind):
        assert histograms.refusal(kind) is None

    @pytest.mark.parametrize(
        "kind", ["enum", "set", "bit", "time", "timestamp", "blob", "varbinary", "json"]
    )
    def test_types_the_planner_refuses(self, kind):
        assert histograms.refusal(kind) is not None


# ---------------------------------------------------------------------------
# reading the histograms
# ---------------------------------------------------------------------------


class TestRead:
    def test_only_the_declared_columns_are_asked_for(self):
        """Catches a read of every histogram, values of undeclared columns included."""
        connection = server()
        histograms.read(
            connection,
            [
                target("shop", "orders", "status"),
                target("shop", "orders", "customer_id"),
            ],
        )
        sql, params = connection.executed[0]
        flat = " ".join(sql.split())
        assert (
            "WHERE (schema_name, table_name, column_name) IN ((%s, %s, %s), (%s, %s, %s))"
            in flat
        )
        assert params == ("shop", "orders", "status", "shop", "orders", "customer_id")

    def test_a_histogram_is_found_whatever_the_case_of_its_names(self):
        """Catches a histogram reported missing because MySQL, which compares
        names without case, gave them in another case than the inventory."""

        def folding(sql, params):
            bound = iter(params)
            wanted = {tuple(p.lower() for p in k) for k in zip(bound, bound, bound)}
            row = {"db": "Shop", "name": "Orders", "col": "Status", "histogram": STATUS}
            return [row] if ("shop", "orders", "status") in wanted else []

        doc = histograms.read(
            server(stats=folding), [target("shop", "orders", "status")]
        )
        assert doc["missing"] == []
        assert [(c["table"], c["column"], c["histogram"]) for c in doc["columns"]] == [
            ("orders", "status", STATUS)
        ]

    def test_each_column_is_selected_under_the_name_the_code_reads(self):
        """Catches HISTOGRAM read as histogram: information_schema answers an
        unaliased column in capitals, and the fake answers with the code's keys."""
        connection = server()
        histograms.inventory(connection, ["shop"])
        histograms.read(connection, [target("shop", "orders", "status")])
        columns_sql, stats_sql = (
            " ".join(sql.split()) for sql, _ in connection.executed
        )
        assert (
            "SELECT c.table_schema AS db, c.table_name AS name, "
            "c.column_name AS col, c.data_type AS type FROM" in columns_sql
        )
        assert (
            "SELECT schema_name AS db, table_name AS name, column_name AS col, "
            "histogram AS histogram FROM" in stats_sql
        )

    def test_an_undeclared_column_the_server_sends_is_dropped(self):
        """Catches a value kept because the server answered more than was asked."""
        everything = server(stats=lambda sql, params: [dict(s) for s in STATS])
        doc = histograms.read(everything, [target("shop", "orders", "status")])
        assert [c["column"] for c in doc["columns"]] == ["status"]
        assert "YW5uQGV4YW1wbGUuY29t" not in json.dumps(doc)

    def test_each_histogram_is_kept_as_mysql_gives_it(self):
        doc = histograms.read(
            server(),
            [
                target("shop", "orders", "customer_id", "int"),
                target("shop", "orders", "status"),
            ],
        )
        assert doc["columns"] == [
            {
                "schema": "shop",
                "table": "orders",
                "column": "customer_id",
                "histogram": CUSTOMER,
                "histogram_type": "singleton",
                "buckets": 2,
                "sampling_rate": 0.5,
                "last_updated": "2026-11-29 22:16:57.433615",
            },
            {
                "schema": "shop",
                "table": "orders",
                "column": "status",
                "histogram": STATUS,
                "histogram_type": "singleton",
                "buckets": 2,
                "sampling_rate": 1.0,
                "last_updated": "2026-11-29 22:16:57.434139",
            },
        ]
        assert doc["engine"] == "mysql"
        assert doc["source"] == "column_statistics"

    def test_a_column_with_no_histogram_is_missing(self):
        doc = histograms.read(server(), [target("crm", "leads", "status")])
        assert doc["columns"] == []
        assert doc["missing"] == [
            {"schema": "crm", "table": "leads", "column": "status"}
        ]

    def test_a_histogram_read_as_bytes_is_text(self):
        as_bytes = server(
            stats=lambda sql, params: [{**STATS[0], "histogram": STATUS.encode()}]
        )
        doc = histograms.read(as_bytes, [target("shop", "orders", "status")])
        assert doc["columns"][0]["histogram"] == STATUS


class TestTsv:
    def test_one_line_per_column_and_no_header(self):
        """Catches a header, which hides the file from the planner's intake."""
        doc = histograms.read(
            server(),
            [
                target("shop", "orders", "status"),
                target("shop", "orders", "customer_id"),
            ],
        )
        text = histograms.render_tsv(doc)
        assert text == (
            f"shop.orders.status\t{STATUS}\n" f"shop.orders.customer_id\t{CUSTOMER}\n"
        )
        first = text.splitlines()[0].split("\t")
        assert len(first) == 2 and first[1].startswith("{") and '"buckets"' in first[1]

    def test_the_analyze_command_is_one_per_table(self):
        missing = [
            {"schema": "shop", "table": "orders", "column": "status"},
            {"schema": "shop", "table": "orders", "column": "note"},
            {"schema": "crm", "table": "le`ads", "column": "status"},
        ]
        assert histograms.analyze_commands(missing) == [
            "ANALYZE TABLE `shop`.`orders` UPDATE HISTOGRAM ON `status`, `note` "
            "WITH 1024 BUCKETS;",
            "ANALYZE TABLE `crm`.`le``ads` UPDATE HISTOGRAM ON `status` "
            "WITH 1024 BUCKETS;",
        ]


# ---------------------------------------------------------------------------
# the bundle
# ---------------------------------------------------------------------------


def reading(missing=()):
    doc = histograms.read(server(), [target("shop", "orders", "status")])
    doc["missing"] = list(missing)
    return doc


class TestBundle:
    def test_histograms_tsv_is_written(self, tmp_path):
        bundle.write_bundle(
            tmp_path,
            merged_with(),
            {"tables": []},
            "9.9.9",
            "finalize",
            histograms=reading(),
        )
        assert sorted(p.name for p in tmp_path.iterdir()) == sorted(
            [*bundle.FILES, "histograms.tsv"]
        )
        assert (
            tmp_path / "histograms.tsv"
        ).read_text() == f"shop.orders.status\t{STATUS}\n"

    def test_coverage_names_each_histogram_and_holds_no_value(self, tmp_path):
        missing = [{"schema": "crm", "table": "leads", "column": "status"}]
        bundle.write_bundle(
            tmp_path,
            merged_with(),
            {"tables": []},
            "9.9.9",
            "finalize",
            histograms=reading(missing),
        )
        coverage = json.loads((tmp_path / "coverage.json").read_text())
        assert coverage["histograms"]["columns"] == [
            {
                "column": "shop.orders.status",
                "histogram_type": "singleton",
                "buckets": 2,
                "sampling_rate": 1.0,
                "last_updated": "2026-11-29 22:16:57.434139",
            }
        ]
        assert coverage["histograms"]["missing"] == ["crm.leads.status"]
        assert "base64:" not in (tmp_path / "coverage.json").read_text()

    def test_the_readme_says_histograms_tsv_holds_values(self, tmp_path):
        """Catches values that leave with the bundle and that the README hides."""
        bundle.write_bundle(
            tmp_path,
            merged_with(),
            {"tables": []},
            "9.9.9",
            "finalize",
            histograms=reading(),
        )
        readme = (tmp_path / "README.md").read_text()
        assert (
            "in histograms.tsv, the histograms of the declared columns with their "
            "values. No other file holds a value." in readme
        )
        assert "## histograms.tsv" in readme
        assert "| shop.orders.status | singleton | 2 | 1.0 |" in readme

    def test_a_missing_histogram_is_a_caveat(self):
        missing = [{"schema": "crm", "table": "leads", "column": "status"}]
        coverage = {
            **bundle.render_coverage(merged_with(), []),
            "histograms": bundle.histogram_coverage(reading(missing)),
        }
        notes = bundle.caveats(merged_with(), {"tables": []}, coverage)
        assert (
            "W232 histogram_missing: 1 declared columns had no histogram at the last "
            "collect, so histograms.tsv leaves them out: crm.leads.status." in notes
        )

    def test_a_failed_read_is_a_caveat_not_a_claim(self, tmp_path):
        """Catches "no column had a histogram" said of a read that failed."""
        note = (
            "distributions: the histogram read failed (OperationalError), so there "
            "is no histogram. The collect's output gives the error."
        )
        failed = {**reading(), "columns": [], "notes": [note]}
        bundle.write_bundle(
            tmp_path,
            merged_with(),
            {"tables": []},
            "9.9.9",
            "finalize",
            histograms=failed,
        )
        readme = (tmp_path / "README.md").read_text()
        assert f"- {note}" in readme
        assert "no histogram was captured, so there is no histograms.tsv" in readme
        assert "no declared column had a histogram" not in readme

    def test_no_histogram_means_no_file(self, tmp_path):
        empty = {**reading(), "columns": []}
        bundle.write_bundle(
            tmp_path,
            merged_with(),
            {"tables": []},
            "9.9.9",
            "finalize",
            histograms=empty,
        )
        assert not (tmp_path / "histograms.tsv").exists()
        assert "no value from a table" in (tmp_path / "README.md").read_text()


# ---------------------------------------------------------------------------
# the commands
# ---------------------------------------------------------------------------


def config(workload):
    return SimpleNamespace(
        engine="mysql", mysql=MySQLConfig(database="shop", workload=workload)
    )


def args(command, session, **flags):
    return SimpleNamespace(workload_command=command, session=str(session), **flags)


def histogram_server(stats=stats_for):
    """The tier 1 fake, answering the column inventory and the histograms too."""
    fake = live_server()
    fake.handlers = [
        ("information_schema.columns", columns_of),
        ("information_schema.column_statistics", stats),
        *fake.handlers,
    ]
    return fake


@pytest.fixture
def logger(mocker):
    return mocker.Mock()


def declared(*explicit, **extra):
    return WorkloadConfig(enabled=True, distributions_explicit=list(explicit), **extra)


class TestCommands:
    def test_init_names_the_columns_and_says_values_leave(
        self, logger, tmp_path, mocker
    ):
        """Catches histogram values that leave and that init does not name."""
        mocker.patch.object(capture, "connect", return_value=histogram_server())
        mocker.patch("planetscale_discovery.workload.cli_workload._print_cron_hint")
        workload = declared("shop.orders.status")
        assert (
            handle_workload(args("init", tmp_path / "s"), config(workload), logger) == 0
        )
        infos = [c[0][0] for c in logger.info.call_args_list]
        assert (
            "distributions: init and each collect capture the histogram of these 1 "
            "column(s), with its values VERBATIM:" in infos
        )
        assert "  shop.orders.status" in infos

    def test_by_column_is_captured_from_init_to_collect(self, logger, tmp_path, mocker):
        """Catches the by_column form dropped: a capture of no column, exit 0."""
        mocker.patch.object(capture, "connect", return_value=histogram_server())
        mocker.patch("planetscale_discovery.workload.cli_workload._print_cron_hint")
        workload = WorkloadConfig(enabled=True, distributions_by_column=["status"])
        session = tmp_path / "s"
        assert handle_workload(args("init", session), config(workload), logger) == 0
        infos = [c[0][0] for c in logger.info.call_args_list]
        assert "  shop.orders.status" in infos
        mocker.patch.object(capture, "connect", return_value=histogram_server())
        assert handle_workload(args("collect", session), config(workload), logger) == 0
        stored = WorkloadStore(str(session)).read_distributions()
        assert [(c["table"], c["column"]) for c in stored["columns"]] == [
            ("orders", "status")
        ]

    def test_init_stores_the_baseline_reading(self, logger, tmp_path, mocker):
        """Catches the reading init takes thrown away, which leaves a session
        with no histogram when every collect's read fails."""
        mocker.patch.object(capture, "connect", return_value=histogram_server())
        mocker.patch("planetscale_discovery.workload.cli_workload._print_cron_hint")
        session = tmp_path / "s"
        workload = declared("shop.orders.status")
        assert handle_workload(args("init", session), config(workload), logger) == 0
        stored = WorkloadStore(str(session)).read_distributions()
        assert [c["histogram"] for c in stored["columns"]] == [STATUS]
        assert stored["notes"] == []

    def test_collect_never_reads_a_refused_column(self, logger, tmp_path, mocker):
        """Catches an enum declared after init read and shipped: collect keeps
        the refusal as a note, and reads the other columns only."""
        session = self._session(tmp_path, mocker, declared("shop.orders.status"))
        kind = {"db": "shop", "name": "orders", "col": "kind", "histogram": CUSTOMER}
        fake = histogram_server(
            stats=lambda sql, params: stats_for(sql, params, STATS + [kind])
        )
        mocker.patch.object(capture, "connect", return_value=fake)
        workload = declared("shop.orders.status", "shop.orders.kind")
        assert handle_workload(args("collect", session), config(workload), logger) == 0
        stored = WorkloadStore(str(session)).read_distributions()
        assert [c["column"] for c in stored["columns"]] == ["status"]
        assert [n.split(":")[1].strip() for n in stored["notes"]] == [
            "shop.orders.kind"
        ]
        [(_, params)] = [
            (sql, p) for sql, p in fake.executed if "column_statistics" in sql
        ]
        assert "kind" not in params

    def test_a_failed_snapshot_reads_no_histogram(self, logger, tmp_path, mocker):
        """Catches a second failure, and a stored note, after the snapshot
        already failed, as when the connection closed."""
        session = self._session(tmp_path, mocker, declared("shop.orders.status"))
        fake = histogram_server()
        fake.handlers = [
            ("events_statements_summary_by_digest", Exception("Lost connection")),
            *fake.handlers,
        ]
        mocker.patch.object(capture, "connect", return_value=fake)
        workload = declared("shop.orders.status")
        assert handle_workload(args("collect", session), config(workload), logger) == 1
        assert not any("column_statistics" in sql for sql, _ in fake.executed)
        stored = WorkloadStore(str(session)).read_distributions()
        assert [c["histogram"] for c in stored["columns"]] == [STATUS]

    def test_init_stops_when_histograms_cannot_be_read(self, logger, tmp_path, mocker):
        """Catches a raw driver error, with no remedy, from MySQL 5.7."""
        failing = histogram_server(
            stats=Exception(
                "(1146, \"Table 'information_schema.column_statistics' "
                "doesn't exist\")"
            )
        )
        mocker.patch.object(capture, "connect", return_value=failing)
        session = tmp_path / "s"
        try:
            code = handle_workload(
                args("init", session), config(declared("shop.orders.status")), logger
            )
        except Exception:
            code = None
        assert code == mysql_cli.EXIT_CAPABILITY
        assert not WorkloadStore(str(session)).exists()
        assert "Histograms need MySQL 8.0 or later" in logger.error.call_args[0][0]

    def test_init_stops_on_a_column_it_cannot_capture(self, logger, tmp_path, mocker):
        mocker.patch.object(capture, "connect", return_value=histogram_server())
        session = tmp_path / "s"
        code = handle_workload(
            args("init", session), config(declared("shop.orders.kind")), logger
        )
        assert code == mysql_cli.EXIT_USAGE
        assert not WorkloadStore(str(session)).exists()

    def test_init_warns_and_gives_the_command_for_a_missing_histogram(
        self, logger, tmp_path, mocker
    ):
        mocker.patch.object(capture, "connect", return_value=histogram_server())
        mocker.patch("planetscale_discovery.workload.cli_workload._print_cron_hint")
        code = handle_workload(
            args("init", tmp_path / "s"), config(declared("shop.customers.id")), logger
        )
        assert code == 0
        warnings = [c[0][0] for c in logger.warning.call_args_list]
        assert warnings[0].startswith(
            "W232 histogram_missing: 1 declared column(s) have no histogram yet: "
            "shop.customers.id."
        )
        assert (
            "  ANALYZE TABLE `shop`.`customers` UPDATE HISTOGRAM ON `id` WITH 1024 "
            "BUCKETS;" in warnings
        )

    def _session(self, tmp_path, mocker, workload):
        mocker.patch.object(capture, "connect", return_value=histogram_server())
        mocker.patch("planetscale_discovery.workload.cli_workload._print_cron_hint")
        session = tmp_path / "s"
        handle_workload(args("init", session), config(workload), mocker.Mock())
        return session

    def test_collect_stores_the_reading(self, logger, tmp_path, mocker):
        workload = declared("shop.orders.status")
        session = self._session(tmp_path, mocker, workload)
        mocker.patch.object(capture, "connect", return_value=histogram_server())
        assert handle_workload(args("collect", session), config(workload), logger) == 0
        stored = WorkloadStore(str(session)).read_distributions()
        assert [c["histogram"] for c in stored["columns"]] == [STATUS]

    def test_a_failed_read_keeps_the_earlier_reading(self, logger, tmp_path, mocker):
        """Catches one bad collect erasing a good reading."""
        workload = declared("shop.orders.status")
        session = self._session(tmp_path, mocker, workload)
        mocker.patch.object(capture, "connect", return_value=histogram_server())
        handle_workload(args("collect", session), config(workload), logger)
        failing = histogram_server(stats=Exception("SELECT command denied"))
        mocker.patch.object(capture, "connect", return_value=failing)
        assert handle_workload(args("collect", session), config(workload), logger) == 0
        stored = WorkloadStore(str(session)).read_distributions()
        assert [c["histogram"] for c in stored["columns"]] == [STATUS]

    def test_a_first_failed_read_is_stored_as_a_note(self, logger, tmp_path, mocker):
        workload = declared("shop.orders.status")
        # Declared after init, so the session holds no reading yet.
        session = self._session(tmp_path, mocker, WorkloadConfig(enabled=True))
        failing = histogram_server(stats=Exception("SELECT command denied"))
        mocker.patch.object(capture, "connect", return_value=failing)
        handle_workload(args("collect", session), config(workload), logger)
        stored = WorkloadStore(str(session)).read_distributions()
        assert stored["columns"] == []
        # The note ships in coverage.json, so it holds no text from the server.
        assert stored["notes"] == [
            "distributions: the histogram read failed (Exception), so there is no "
            "histogram. The collect's output gives the error."
        ]
        assert "SELECT command denied" in logger.warning.call_args[0][0]

    def test_finalize_writes_histograms_tsv(self, logger, tmp_path, mocker, capsys):
        workload = declared("shop.orders.status")
        session = self._session(tmp_path, mocker, workload)
        mocker.patch.object(capture, "connect", return_value=histogram_server())
        handle_workload(args("collect", session), config(workload), logger)
        out = tmp_path / "bundle"
        code = handle_workload(
            args("finalize", session, out=str(out)), config(workload), logger
        )
        assert code == 0
        assert (out / "histograms.tsv").read_text() == f"shop.orders.status\t{STATUS}\n"
        assert (
            "histograms.tsv: 1 column(s), with their values" in capsys.readouterr().out
        )
