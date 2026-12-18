"""
MySQL Environment Discovery Tool
Main coordinator for comprehensive MySQL environment analysis.
"""

import logging
import ssl
from datetime import datetime, timezone
from typing import Any, Dict, Optional

from .mysql_analyzers.config_analyzer import MySQLConfigAnalyzer
from .mysql_analyzers.schema_analyzer import MySQLSchemaAnalyzer
from .mysql_analyzers.performance_analyzer import MySQLPerformanceAnalyzer
from .mysql_analyzers.replication_analyzer import MySQLReplicationAnalyzer
from .mysql_analyzers.feature_analyzer import MySQLFeatureAnalyzer
from .mysql_analyzers.security_analyzer import MySQLSecurityAnalyzer

# The ssl_mode values that must not connect without TLS.
TLS_REQUIRED_MODES = ("required", "verify-ca", "verify-identity")

# The first PyMySQL that stops before the login when TLS is required and the
# server offers none.
MIN_PYMYSQL = (1, 2, 0)

# MySQL 8.0 and later cache table and index statistics, such as TABLE_ROWS,
# DATA_LENGTH, INDEX_LENGTH, UPDATE_TIME and CARDINALITY. information_schema
# returns the cached value until it is older than
# information_schema_stats_expiry seconds, 86400 by default. 0 makes each query
# read the storage engine, so a row count is the engine's current estimate and
# not a cached one up to a day old. Every analyzer uses the session that
# connect() opens, so one SET covers all of them.
FRESH_STATISTICS_SQL = "SET SESSION information_schema_stats_expiry = 0"


def _uses_tls(connection) -> bool:
    """Whether PyMySQL encrypted this connection.

    PyMySQL has no public attribute for this. ``_sock`` is the socket it reads
    and writes, and PyMySQL replaces it with an ``ssl.SSLSocket`` when TLS
    starts.
    """
    return isinstance(getattr(connection, "_sock", None), ssl.SSLSocket)


class MySQLDiscoveryTool:
    """MySQL discovery tool wrapper for unified CLI."""

    def __init__(self, config):
        self.config = config

    def discover(self):
        config_dict = {
            "host": self.config.mysql.host,
            "port": self.config.mysql.port,
            "user": self.config.mysql.username,
            "password": self.config.mysql.password,
            "database": self.config.mysql.database,
            "ssl_mode": self.config.mysql.ssl_mode,
            "ssl_ca": self.config.mysql.ssl_ca,
            "ssl_cert": self.config.mysql.ssl_cert,
            "ssl_key": self.config.mysql.ssl_key,
            "connect_timeout": self.config.mysql.connection_timeout,
        }

        discovery = MySQLDiscovery(config_dict)
        if not discovery.connect():
            raise ConnectionError("Failed to connect to MySQL database")

        try:
            analysis_modules = getattr(
                self.config,
                "mysql_analyzers",
                [
                    "config",
                    "schema",
                    "performance",
                    "replication",
                    "security",
                    "features",
                ],
            )

            return discovery.run_analysis(analysis_modules)
        finally:
            discovery.close()


class MySQLDiscovery:
    """Main MySQL environment discovery coordinator."""

    def __init__(self, connection_params: Dict[str, Any]):
        self.connection_params = connection_params
        self.connection = None
        self.results = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "discovery_version": "1.0.0",
            "engine": "mysql",
            "connection_info": {},
            "analysis_results": {},
            "analysis_gaps": [],
        }
        self.logger = logging.getLogger(__name__)

    def connect(self) -> bool:
        try:
            import pymysql  # type: ignore[import-untyped]

            params = {
                "host": self.connection_params.get("host", "localhost"),
                "port": self.connection_params.get("port", 3306),
                "user": self.connection_params.get("user", "root"),
                "password": self.connection_params.get("password", ""),
                "connect_timeout": self.connection_params.get("connect_timeout", 30),
                "charset": "utf8mb4",
                "autocommit": True,
            }

            # SSL handling — map MySQL-style ssl_mode to PyMySQL params.
            #   disabled         -> ssl_disabled=True, no TLS
            #   preferred        -> no TLS option, TLS when the server offers it
            #   required         -> TLS required, no cert chain verification
            #   verify-ca        -> ssl_ca required, verify chain only
            #   verify-identity  -> ssl_ca required, verify chain + hostname
            # MySQL's own spelling (VERIFY_IDENTITY) names the same modes. Any
            # other value is refused before connecting, never downgraded.
            # Only an unset or empty value means disabled. A YAML true, false
            # or number is refused below like any other unknown value.
            raw_ssl_mode = self.connection_params.get("ssl_mode")
            raw_ssl_mode = "" if raw_ssl_mode in (None, "") else str(raw_ssl_mode)
            ssl_mode = raw_ssl_mode.lower().replace("_", "-")
            ssl_ca = self.connection_params.get("ssl_ca")
            ssl_cert = self.connection_params.get("ssl_cert")
            ssl_key = self.connection_params.get("ssl_key")

            if ssl_mode in ("", "disabled"):
                params["ssl_disabled"] = True
            elif ssl_mode == "preferred":
                # Set no TLS option. PyMySQL then tries TLS without verifying
                # the certificate, and continues without TLS when the server
                # offers none.
                pass
            elif ssl_mode == "required":
                # PyMySQL ignores an empty dict. A dict with a key turns TLS
                # on, and PyMySQL 1.2.0 and later then fail when the server
                # offers no TLS. With no CA, PyMySQL skips verification.
                params["ssl"] = {"check_hostname": False, "verify_mode": False}
            elif ssl_mode in ("verify-ca", "verify-identity"):
                if not ssl_ca:
                    self.logger.error(
                        f"ssl_mode={ssl_mode!r} requires ssl_ca to be set "
                        "(--mysql-ssl-ca or MYSQL_SSL_CA)"
                    )
                    return False
                ssl_dict: Dict[str, Any] = {
                    "ca": ssl_ca,
                    "check_hostname": ssl_mode == "verify-identity",
                }
                if ssl_cert:
                    ssl_dict["cert"] = ssl_cert
                if ssl_key:
                    ssl_dict["key"] = ssl_key
                params["ssl"] = ssl_dict
            else:
                self.logger.error(
                    f"Unknown ssl_mode {raw_ssl_mode!r}. Use one of: disabled, "
                    "preferred, required, verify-ca, verify-identity"
                )
                return False

            # The floor is 1.2.0, but an existing install can be older, and
            # nothing checks the version at install time. pymysql.__version__
            # is the MySQLdb compatibility number, so read VERSION instead.
            version = getattr(pymysql, "VERSION", None)
            if (
                ssl_mode in ("preferred",) + TLS_REQUIRED_MODES
                and isinstance(version, tuple)
                and tuple(version[:3]) < MIN_PYMYSQL
            ):
                self.logger.warning(
                    f"PyMySQL {'.'.join(str(v) for v in version[:3])} is older "
                    "than 1.2.0. With it, ssl_mode='preferred' never tries TLS, "
                    "and a mode that requires TLS sends the login before this "
                    "tool can refuse a connection without TLS. Upgrade PyMySQL."
                )

            # Connect to specific database, or information_schema as fallback
            db = self.connection_params.get("database", "")
            params["database"] = db if db else "information_schema"

            connection = pymysql.connect(**params)

            # PyMySQL before 1.2.0 does not stop when the server offers no
            # TLS, even with an ssl dict. So a mode that requires TLS checks
            # the socket, and refuses a connection that is not encrypted.
            if ssl_mode in TLS_REQUIRED_MODES and not _uses_tls(connection):
                connection.close()
                self.logger.error(
                    f"ssl_mode={ssl_mode!r} requires TLS, but the connection "
                    "is not encrypted. Make sure the server offers TLS, and "
                    "use PyMySQL 1.2.0 or later."
                )
                return False
            self.connection = connection
            self._read_fresh_statistics()

            # Get connection info
            cursor = self.connection.cursor()
            # A caller that reads the server's logs marks its own statements.
            cursor.execute(
                self._statement_prefix()
                + "SELECT VERSION(), CURRENT_USER(), DATABASE()"
            )
            row = cursor.fetchone()
            cursor.close()

            self.results["connection_info"] = {
                "version_string": row[0] if row else "",
                "current_user": row[1] if row else "",
                "current_database": row[2] if row else None,
            }

            self.logger.info(f"Connected to MySQL: {row[0] if row else 'unknown'}")
            return True

        except ImportError:
            self.logger.error(
                "PyMySQL is not installed. Run ./setup.sh again and select MySQL."
            )
            return False
        except Exception as e:
            self.logger.error(f"Failed to connect to MySQL: {e}")
            return False

    def _statement_prefix(self) -> str:
        return self.connection_params.get("statement_prefix") or ""

    def _read_fresh_statistics(self) -> None:
        """Make information_schema read statistics from the storage engine.

        MySQL 5.7 and MariaDB have no statistics cache and no such variable,
        so they refuse the SET. Nothing is lost there, so the refusal is
        logged at debug level, discovery continues, and no gap is recorded.
        """
        cursor = None
        try:
            cursor = self.connection.cursor()
            cursor.execute(self._statement_prefix() + FRESH_STATISTICS_SQL)
        except Exception as e:
            self.logger.debug(
                "Could not set information_schema_stats_expiry, so "
                f"information_schema can return cached statistics: {e}"
            )
        finally:
            if cursor is not None:
                cursor.close()

    def run_analysis(self, modules: list = None) -> Dict[str, Any]:
        if not self.connection:
            raise RuntimeError("No database connection established")

        available_modules = {
            "config": MySQLConfigAnalyzer,
            "schema": MySQLSchemaAnalyzer,
            "performance": MySQLPerformanceAnalyzer,
            "replication": MySQLReplicationAnalyzer,
            "security": MySQLSecurityAnalyzer,
            "features": MySQLFeatureAnalyzer,
        }

        if modules is None:
            modules = list(available_modules.keys())

        self.logger.info(f"Running MySQL analysis modules: {modules}")

        # The schema and feature analyzers limit themselves to this database.
        # Empty means every non-system database on the server.
        analyzer_config = {"database": self.connection_params.get("database") or ""}

        for module_name in modules:
            if module_name not in available_modules:
                self.logger.warning(f"Unknown MySQL module: {module_name}")
                continue

            try:
                self.logger.info(f"Running {module_name} analysis...")
                analyzer = available_modules[module_name](
                    self.connection, analyzer_config
                )
                module_results = analyzer.analyze()
                self.results["analysis_results"][module_name] = module_results

                # Extract gaps
                self._extract_analysis_gaps(module_name, module_results)
                self._collect_analyzer_issues(module_name, analyzer)

                self.logger.info(f"Completed {module_name} analysis")

            except Exception as e:
                self.logger.error(f"Failed to run {module_name} analysis: {e}")
                self.results["analysis_results"][module_name] = {
                    "error": str(e),
                    "status": "failed",
                }
                self._add_analysis_gap(
                    module_name,
                    "module_failure",
                    f"Entire {module_name} analysis failed",
                    str(e),
                    "high",
                )

        return self.results

    def _add_analysis_gap(
        self,
        module: str,
        gap_type: str,
        description: str,
        error_msg: str,
        severity: str,
        code: Optional[str] = None,
        section: Optional[str] = None,
    ):
        gap = {
            "module": module,
            "type": gap_type,
            "description": description,
            "error_message": error_msg,
            "severity": severity,
        }
        if code is not None:
            gap["code"] = code
        if section is not None:
            gap["section"] = section
        self.results["analysis_gaps"].append(gap)

    def _collect_analyzer_issues(self, module_name: str, analyzer: Any):
        """Record analyzer errors and warnings as analysis gaps.

        Analyzers degrade gracefully: a rejected sub-query returns an empty list
        and records the reason on the analyzer. Without this, an empty section in
        the report is indistinguishable from a section that genuinely found
        nothing -- which is how a failed query can quietly become "no columns".
        The error's code and section are copied, so a reader can tell which
        section failed without parsing the message.
        """
        for error in getattr(analyzer, "errors", []):
            message = error.get("message", "Analysis error")
            self._add_analysis_gap(
                module_name,
                "analysis_error",
                message,
                error.get("exception", message),
                "medium",
                code=error.get("code"),
                section=error.get("section"),
            )

        for warning in getattr(analyzer, "warnings", []):
            message = warning.get("message", "Analysis warning")
            self._add_analysis_gap(
                module_name,
                "analysis_warning",
                message,
                message,
                "low",
                code=warning.get("code"),
                section=warning.get("section"),
            )

    def _extract_analysis_gaps(self, module_name: str, module_results: dict):
        if not isinstance(module_results, dict):
            return
        self._scan_for_errors(module_name, module_results, "")

    def _scan_for_errors(self, module_name: str, data: Any, path: str):
        """Record an error dict in the results as a gap, without looking inside it.

        An analyzer marks the dict of a failed query with a code, and the gap
        then names the dict's path as its section.
        """
        if isinstance(data, dict):
            if "error" in data:
                feature_name = path or "general"
                code = data.get("code")
                self._add_analysis_gap(
                    module_name,
                    "analysis_error",
                    f"Failed to analyze {feature_name} in {module_name}",
                    str(data["error"]),
                    "medium",
                    code=code,
                    section=feature_name if code else None,
                )
                return  # don't recurse into an error subtree
            for key, value in data.items():
                new_path = f"{path}.{key}" if path else key
                self._scan_for_errors(module_name, value, new_path)
        elif isinstance(data, list):
            for i, item in enumerate(data):
                self._scan_for_errors(module_name, item, f"{path}[{i}]")

    def close(self):
        if self.connection:
            self.connection.close()
            self.connection = None
