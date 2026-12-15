import re
from typing import Any, Dict, Iterator, List, Optional, Tuple

from planetscale_discovery.common.base_analyzer import DatabaseAnalyzer
from planetscale_discovery.common.utils import generate_timestamp
from planetscale_discovery.workload.burst.readiness import (
    log_sample_rate,
    sample_rate_note,
)
from planetscale_discovery.workload.burst.sql import SafeCursor
from planetscale_discovery.workload.logs.csvlog import to_statement
from planetscale_discovery.workload.logs.pgaudit import (
    ObjectLoggingError,
    loss_summary,
    new_summary,
    records_from_csvlog,
    summary_warnings,
)
from planetscale_discovery.workload.logs.record import COLUMNS, KNOWN_WIDTHS
from planetscale_discovery.workload.logs.timestamps import instant_utc
from planetscale_discovery.workload.logs.transactions import (
    group_by_session,
    transactions,
)

STATUS_OK = "ok"
STATUS_DEGRADED = "degraded"
STATUS_FAILED = "failed"

SOURCE_LIVE = "log_fdw"
SOURCE_FILE = "file"

WORK_SCHEMA = "ps_discovery_burst"
LOG_SERVER = "ps_discovery_log_server"

CSV_LOG_FILE = re.compile(r"\.csv$", re.I)

# Why a read leaves a file out on purpose. manifest.json counts a file skipped
# for any other reason as one the read could not read.
SKIP_NOT_CSV = "not a csv log"
SKIP_ALREADY_READ = "already read by an earlier burst"

FETCH_SIZE = 2000


class BurstCollector(DatabaseAnalyzer):
    def __init__(
        self,
        connection,
        config=None,
        logger=None,
        already_read=(),
        since=None,
        until=None,
    ):
        super().__init__(connection, config, logger)
        self.already_read = set(already_read)
        self.since = since
        self.until = until
        self._sql = SafeCursor(connection, logger=self.logger)
        self._fdw_schema: Optional[str] = None
        self._setup_done = False
        self._created_extension = False
        self._since_instant = None
        self._until_instant = None
        self._skipped_before_watermark = 0
        self._skipped_after_watermark = 0
        self._log_tz: Optional[str] = None
        # pgAudit csv rows are AUDIT: lines; statement rows stay on to_statement.
        self._audit = False
        self._audit_summary: Optional[Dict[str, Any]] = None
        # Persists across files so a repeated statement id is still object logging.
        self._audit_last: List[Tuple[str, str]] = []

    @property
    def errors_seen(self) -> List[str]:
        return self._sql.errors

    def analyze(self) -> Dict[str, Any]:
        return self.collect()

    def collect(self) -> Dict[str, Any]:
        started = generate_timestamp()
        result: Dict[str, Any] = {
            "kind": "burst",
            "schema_version": 1,
            "source": SOURCE_LIVE,
            "captured_at_client": started,
            "status": STATUS_FAILED,
            "files_read": [],
            "files_skipped": [],
            "statements": [],
            "warnings": [],
        }

        try:
            try:
                prepared = self._prepare()
            except Exception as exc:
                self.add_error("could not prepare the burst schema", exc)
                prepared = False
            if not prepared:
                # The warnings carry what to do; the errors, the driver's text.
                result["warnings"] = [w["message"] for w in self.warnings] + list(
                    self.errors_seen
                )
                result["window_start"], result["window_end"] = _event_window(
                    [], started
                )
                return result

            try:
                files = self._log_files()
            except Exception as exc:
                # Aborted by the failure, so _cleanup's first DROP would fail too.
                self._sql.rollback()
                self.add_error("could not list the server's log files", exc)
                result["warnings"] = list(self.errors_seen) + [str(exc)]
                result["window_start"], result["window_end"] = _event_window(
                    [], started
                )
                return result

            statements: List[Dict[str, Any]] = []
            # log_fdw is always csv; the type selects which parser reads message.
            self._audit = (self.config or {}).get("capture_log_type") == "pgaudit"
            if self._audit:
                self._audit_summary = new_summary()
                self._audit_last = []
            log_timezone = self._log_timezone()
            self._log_tz = log_timezone
            sample, sample_warnings = sampling(
                (self.config or {}).get("capture_log_type"),
                (self.config or {}).get("capture_log_sample_rate"),
                self._sampling_settings(),
            )
            self._since_instant = instant_utc(self.since, log_timezone)
            self._until_instant = instant_utc(self.until, log_timezone)
            self._skipped_before_watermark = 0
            self._skipped_after_watermark = 0
            for name, size in files:
                if not CSV_LOG_FILE.search(name):
                    result["files_skipped"].append({"file": name, "why": SKIP_NOT_CSV})
                    continue
                # Only an unwatermarked read needs this; a watermark dedupes rows.
                if name in self.already_read and self._since_instant is None:
                    result["files_skipped"].append(
                        {"file": name, "why": SKIP_ALREADY_READ}
                    )
                    continue
                try:
                    read = list(self._read_file(name))
                # Object logging corrupts the whole window, so this file is not skipped.
                except ObjectLoggingError:
                    raise
                except Exception as exc:
                    self.add_warning(f"could not read {name}: {exc}")
                    result["files_skipped"].append({"file": name, "why": str(exc)})
                    self._sql.rollback()
                    continue
                statements.extend(read)
                result["files_read"].append(
                    {"file": name, "bytes": size, "kept": len(read)}
                )
                self._sql.commit()

            result["statements"] = statements
            result["skipped_before_watermark"] = self._skipped_before_watermark
            result["skipped_after_watermark"] = self._skipped_after_watermark
            result["captured_at_server"] = self._server_now() or started
            result["log_timezone"] = log_timezone
            result["sessions"] = _session_summary(statements)
            result["status"] = STATUS_OK if result["files_read"] else STATUS_DEGRADED
            result.update(sample)
            result["warnings"] = (
                list(self.errors_seen) + _skip_warnings(result) + sample_warnings
            )
            # Same loss warnings a pgAudit file import reports.
            if self._audit and self._audit_summary is not None:
                result["warnings"] = list(result["warnings"]) + summary_warnings(
                    self._audit_summary
                )
                if result["files_read"]:
                    result["loss_summary"] = loss_summary(self._audit_summary)
            result["window_start"], result["window_end"] = _event_window(
                statements, result["captured_at_server"], log_timezone
            )
            # The bounds the rows were filtered to. The statements give only a
            # first and a last, and a quiet start or end looks the same as a gap.
            # They come from the clock of the host that runs collect.
            if self.since is not None and self.until is not None:
                result["read_start"], result["read_end"] = self.since, self.until
        finally:
            self._cleanup()
        return result

    def _execute(self, sql: str, params=None) -> bool:
        if self._sql.execute(sql, params):
            return True
        error = self._sql.errors[-1]
        prefix = f"{sql.split()[0].lower()}: "
        prefix_len = len(prefix)
        exc_text = error[prefix_len:] if error.startswith(prefix) else error
        self.add_warning(f"{sql[:60]}: {exc_text}")
        return False

    def _prepare(self) -> bool:
        # search_path stays pg_catalog, so no query resolves an operator or a
        # function from the work schema. _read_file puts the work schema
        # first for the one call that needs it. pg_temp is named last on both
        # paths, because a path without it searches it first for tables, views
        # and types.
        for sql in (
            "SET default_transaction_read_only = off",
            "SET search_path = pg_catalog, pg_temp",
        ):
            if not self._execute(sql):
                return False
        self._sql.commit()
        self._created_extension = self._log_fdw_schema() is None
        # A killed run's leftovers are dropped. A schema another role owns
        # cannot be, so the CREATE below fails instead of adopting it.
        self._execute(f"DROP SCHEMA IF EXISTS {WORK_SCHEMA} CASCADE")
        self._execute(f"DROP SERVER IF EXISTS {LOG_SERVER} CASCADE")
        self._sql.commit()
        if not self._execute(
            "CREATE EXTENSION IF NOT EXISTS log_fdw WITH SCHEMA public"
        ):
            return False
        if not self._execute(f"CREATE SCHEMA {WORK_SCHEMA}"):
            self.add_warning(
                f"could not create schema {WORK_SCHEMA}, so the log was not "
                "read. The log is read only through a schema this run "
                "creates. If the schema already exists, another role may own "
                "it: drop it as its owner, then collect again"
            )
            return False

        if not self._server_exists():
            if not self._execute(
                f"CREATE SERVER {LOG_SERVER} FOREIGN DATA WRAPPER log_fdw"
            ):
                return False

        self._fdw_schema = self._log_fdw_schema()
        if not self._fdw_schema:
            self.add_warning(
                "log_fdw is present but its schema is not in pg_extension, "
                "so its functions cannot be called"
            )
            self._sql.rollback()
            return False

        self._sql.commit()
        self._setup_done = True
        return True

    def _log_fdw_schema(self) -> Optional[str]:
        row = self._sql.one(
            "SELECT n.nspname AS schema FROM pg_catalog.pg_extension e"
            " JOIN pg_catalog.pg_namespace n ON n.oid = e.extnamespace"
            " WHERE e.extname = 'log_fdw'"
        )
        return str(row["schema"]) if row and row.get("schema") else None

    def _server_exists(self) -> bool:
        row = self._sql.one(
            "SELECT 1 AS found FROM pg_catalog.pg_foreign_server WHERE srvname = %s",
            (LOG_SERVER,),
        )
        return bool(row)

    def _log_files(self) -> List[tuple]:
        schema = str(self._fdw_schema).replace('"', '""')
        rows = self._sql.all(
            f'SELECT * FROM "{schema}".list_postgres_log_files() ORDER BY 1'
        )
        files = []
        for row in rows:
            values = list(row.values())
            name = str(values[0])
            size = values[1] if len(values) > 1 else None
            files.append((name, size))
        return files

    def _read_file(self, name: str) -> Iterator[Dict[str, Any]]:
        bare = _table_name(name)
        table = f"{WORK_SCHEMA}.{bare}"
        self._execute(f"DROP FOREIGN TABLE IF EXISTS {table}")
        # log_fdw creates the table in the first schema on the search path.
        # The work schema is one this run created, and it is there for this
        # call only.
        if not self._execute(f"SET search_path = {WORK_SCHEMA}, pg_temp"):
            raise RuntimeError(f"could not set the work schema to map {name}")
        # Bound parameters make the driver read % as a placeholder, so double it.
        schema = str(self._fdw_schema).replace('"', '""').replace("%", "%%")
        try:
            created = self._execute(
                f'SELECT "{schema}".create_foreign_table_for_log_file(%s, %s, %s)',
                (bare, LOG_SERVER, name),
            )
        finally:
            self._execute("SET search_path = pg_catalog, pg_temp")
        if not created:
            raise RuntimeError(
                f"could not map {name} to a foreign table; the role needs "
                "rds_superuser, and a GRANT does not reach an already-open session"
            )
        try:
            width = self._column_count(table)
            if width not in KNOWN_WIDTHS:
                raise ValueError(
                    f"{name} produced {width} columns, which is not a csvlog "
                    "shape (23, 24 or 26)"
                )
            rows: Iterator[Dict[str, Any]] = self._stream(table, width)
            # to_statement drops AUDIT: lines, so parse the audit payload first.
            if self._audit:
                rows = records_from_csvlog(rows, self._audit_summary, self._audit_last)
            for row in rows:
                statement = to_statement(row)
                if statement is None:
                    continue
                if self._before_watermark(statement.get("log_time")):
                    self._skipped_before_watermark += 1
                    continue
                if self._after_watermark(statement.get("log_time")):
                    self._skipped_after_watermark += 1
                    continue
                statement["log_file"] = name
                yield statement
        finally:
            self._execute(f"DROP FOREIGN TABLE IF EXISTS {table}")

    def _before_watermark(self, log_time: Any) -> bool:
        instant = instant_utc(log_time, self._log_tz)
        if self._since_instant is None or instant is None:
            return False
        return instant <= self._since_instant

    def _after_watermark(self, log_time: Any) -> bool:
        instant = instant_utc(log_time, self._log_tz)
        if self._until_instant is None or instant is None:
            return False
        return instant > self._until_instant

    def _column_count(self, table: str) -> int:
        schema, _, name = table.partition(".")
        row = self._sql.one(
            "SELECT count(*) AS columns FROM information_schema.columns"
            " WHERE table_schema = %s AND table_name = %s",
            (schema, name),
        )
        return int((row or {}).get("columns") or 0)

    def _stream(self, table: str, width: int) -> Iterator[Dict[str, Any]]:
        columns = ", ".join(COLUMNS[:width])
        name = f"ps_burst_{table.rsplit('.', 1)[-1]}"
        with self.connection.cursor(name=name) as cursor:
            cursor.itersize = FETCH_SIZE
            cursor.execute(
                f"SELECT {columns} FROM {table} ORDER BY session_id, session_line_num"
            )
            for row in cursor:
                yield dict(row) if not isinstance(row, dict) else row

    def _cleanup(self) -> None:
        if not self._setup_done:
            return
        self._execute(f"DROP SCHEMA IF EXISTS {WORK_SCHEMA} CASCADE")
        self._execute(f"DROP SERVER IF EXISTS {LOG_SERVER}")
        if self._created_extension:
            self._execute("DROP EXTENSION IF EXISTS log_fdw")
        self._sql.commit()

    def _server_now(self) -> Optional[str]:
        try:
            row = self._sql.one("SELECT clock_timestamp() AS now")
        except Exception:
            return None
        value = (row or {}).get("now")
        return str(value) if value is not None else None

    def _sampling_settings(self) -> Optional[Dict[str, Optional[str]]]:
        row = self._sql.one_or_none(
            "SELECT current_setting('log_min_duration_statement', true)"
            " AS log_min_duration_statement,"
            " current_setting('log_statement', true) AS log_statement,"
            " current_setting('log_transaction_sample_rate', true)"
            " AS log_transaction_sample_rate"
        )
        if row is None:
            return None
        return {name: None if v is None else str(v) for name, v in row.items()}

    def _log_timezone(self) -> Optional[str]:
        try:
            row = self._sql.one("SHOW log_timezone")
        except Exception:
            return None
        if not row:
            return None
        value = list(row.values())[0]
        return str(value) if value else None


def sampling(
    log_type: Optional[str],
    configured: Optional[float],
    settings: Optional[Dict[str, Optional[str]]] = None,
) -> Tuple[Dict[str, Any], List[str]]:
    """The burst's sample_rate and its source, and the warnings that go with it.

    ``settings`` are the server's logging settings, which only a live read has.
    A file with no configured rate is read as a complete log. pgAudit does not
    sample, so a pgAudit burst records no rate.
    """
    if log_type == "pgaudit":
        return {}, []
    warnings: List[str] = []
    server: Optional[float] = None
    if settings is not None:
        server = log_sample_rate(settings)
        note = sample_rate_note(settings)
        if note and note["code"] == "sampled_log_holds_unsampled_statements":
            warnings.append(note["detail"])
        if server is None and configured is None:
            warnings.append(
                "the logging settings this session sees log no whole "
                f"transactions (log_min_duration_statement = "
                f"{settings.get('log_min_duration_statement')}, log_statement = "
                f"{settings.get('log_statement')}, log_transaction_sample_rate = "
                f"{settings.get('log_transaction_sample_rate')}), so the log "
                "is read as holding fragments of them. A setting made with "
                "ALTER ROLE on another role is not visible here: if the "
                "application's role samples its transactions, set "
                "capture_log_sample_rate to its rate. Otherwise run "
                "'workload init --check'"
            )
    if configured is not None:
        if server is not None and abs(server - float(configured)) > 1e-9:
            warnings.append(
                f"capture_log_sample_rate is {float(configured):g}, but this "
                f"server's settings log {server:g} of its transactions. The "
                "configured rate is recorded"
            )
        return {"sample_rate": float(configured), "sample_rate_source": "config"}, (
            warnings
        )
    if server is not None:
        return {"sample_rate": server, "sample_rate_source": "server"}, warnings
    return {"sample_rate": None, "sample_rate_source": None}, warnings


def _skip_warnings(result: Dict[str, Any]) -> List[str]:
    skipped = result.get("files_skipped") or []
    if result.get("files_read") or not skipped:
        return []
    reasons = sorted({str(entry.get("why") or "") for entry in skipped})
    return [
        f"no log file was read: {len(skipped)} file(s) were skipped "
        f"({'; '.join(reasons)})"
    ]


def _event_window(
    statements: List[Dict[str, Any]],
    fallback: Optional[str],
    log_timezone: Optional[str] = None,
) -> "tuple[str, str]":
    instants = [
        instant
        for instant in (
            instant_utc(statement.get("log_time"), log_timezone)
            for statement in statements
        )
        if instant is not None
    ]
    if not instants:
        stamp = fallback or generate_timestamp()
        return stamp, stamp
    start = min(instants).isoformat().replace("+00:00", "Z")
    end = max(instants).isoformat().replace("+00:00", "Z")
    return start, end


def _table_name(log_file: str) -> str:
    return "log_" + re.sub(r"[^A-Za-z0-9]+", "_", log_file).strip("_").lower()[:48]


def _session_summary(statements: List[Dict[str, Any]]) -> Dict[str, Any]:
    sessions = group_by_session(statements)
    shapes = [
        transaction
        for records in sessions.values()
        for transaction in transactions(records)
    ]
    explicit = [t for t in shapes if t["explicit"]]
    return {
        "sessions": len(sessions),
        "statements": len(statements),
        "with_values": sum(1 for s in statements if s.get("parameters")),
        "transactions": len(shapes),
        "explicit_transactions": len(explicit),
        "closed_transactions": sum(1 for t in explicit if t["closed"]),
        "open_transactions": sum(1 for t in explicit if not t["closed"]),
    }
