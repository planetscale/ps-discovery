# Changelog

All notable changes to PlanetScale Discovery Tools will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [2.5.0] - 2026-12-18

### Added

- **Render provider.** Cloud discovery inventories Render Postgres databases and read replicas. See [Render Setup](docs/providers/render.md).
- **MySQL workload capture.** `ps-discovery workload` runs on MySQL 8.0 and later, with the slow log for `capture_log` and histograms of declared columns. See [Workload Capture](docs/workload_capture.md#mysql).
- **More MySQL statistics.** MySQL discovery reads current row counts and sizes, column distinct counts and index I/O.
- **`neki_capture`.** A psql-only workload capture for hosts that cannot run the CLI. See [neki_capture](neki_capture/README.md).
- **Hashed common values in `column_stats.json`.** The workload capture records the most common values of each readable column as SHA-256 hashes.
- **Query log coverage in `manifest.json`.** A new `log` block lists each log read in the capture window and the parts of the window that no read covered.
- **Collection status.** `summary.collection_status` says whether each requested source was collected, and discovery warns when one was not. See [Output Format](docs/output-format.md#collection-status).

### Changed

- A failed PostgreSQL section read is recorded in `analysis_gaps`.
- The PostgreSQL settings reports show `[masked]` for secret settings.
- The standalone SQL script runs read-only with a pinned `search_path`, and no longer prints statement text.
- Releases are published to PyPI as `ps-discovery`.

### Fixed

- Workload capture reads `pg_stat_statements` versions before 1.8.

## [2.4.0] - 2026-11-25

### Added

- **CockroachDB support.** With `engine: postgres`, discovery detects CockroachDB and reads its catalogs. It reports the schema, sizes, jobs, zone configurations and CockroachDB-only features. See [CockroachDB Support](docs/cockroachdb.md).
- **Citus support in database discovery.** Each table records its Citus table type. Its sizes and statistics are read from every shard. A new `citus` section reports the nodes, placements and storage. See [Citus Extension Support](docs/citus.md).
- **More of the schema is captured.** PostgreSQL discovery adds operators, aggregates, casts, collations, operator classes, column defaults and generated expressions, and the extension that owns each view and type. MySQL discovery adds routine bodies and parameters.
- **Sampled transaction logs.** Workload capture can read a log written with `log_transaction_sample_rate`. See [Workload Capture](docs/workload_capture.md#sample-whole-transactions-instead).
- **Schema changes during a workload capture.** Each `collect` records when the schema changed. `finalize` renders `schema.sql` from the schema at the end of the capture.

### Changed

- `setup.sh` installs pinned, hash-verified dependencies.

## [2.3.0] - 2026-10-29

### Added

- **PostgreSQL `null_frac` and default sequences.** Column statistics now record `null_frac`. Each column whose default is one `nextval()` call names that sequence in `default_sequence`.
- **AWS replica links and billing fields.** Each RDS instance and Aurora cluster records its replica source and its replicas. Each RDS instance also records storage throughput, maximum allocated storage, the dedicated log volume and extended support. See [AWS Setup](docs/providers/aws.md).
- **Nested calls in workload bundles.** Each `neki:metrics` line in `workload.sql` has a `nested_calls` count, and the `coverage.json` checks count only top-level calls. See [Workload Bundle Format](docs/workload-bundle.md).

### Changed

- The workload bundle README caveats give the cause when `column_stats.json` is empty, and say when `pg_stat_statements` evicted entries.
- The minimum PyMySQL version is now 1.2.0.

### Fixed

- **MySQL `ssl_mode: required` connected without TLS.** A server that offers no TLS now causes the connection to fail. See [MySQL Setup](docs/mysql.md).
- **`log_fdw` counters did not match `burst.csv`.** Each `collect` now takes its snapshot after the log watch, so the counters in `workload.sql` cover the same traffic as `burst.csv`.

## [2.2.0] - 2026-10-09

### Added

- **Common values of declared columns.** The workload bundle has a new `distributions.json` with the most common values of each declared column. See [Recording the common values of chosen columns](docs/workload_capture.md#recording-the-common-values-of-chosen-columns).
- **Aurora Serverless capacity and storage.** The AWS analyzer records the ACU range of each `db.serverless` instance and the storage of each Aurora cluster. See [AWS Setup](docs/providers/aws.md).

### Changed

- The AWS IAM policy needs `cloudwatch:GetMetricData`, not `GetMetricStatistics`.
- **Query log capture settings.** `capture_log_source` is now `file` or `log_fdw`, and the new `capture_log_type` is `statement` or `pgaudit`. See [Capturing transaction shapes and values](docs/workload_capture.md#capturing-transaction-shapes-and-values).

### Fixed

- `mysql.database` now limits MySQL discovery to that database.

## [2.1.0] - 2026-10-05

### Added

- **Azure cloud discovery provider.** Discovers Azure Database for PostgreSQL Flexible Servers, Azure Database for MySQL Flexible Servers, and the virtual networks and network security groups around them. See [Azure Setup](docs/providers/azure.md).
- **Snowflake cloud discovery provider.** Inventories Snowflake Postgres instances with `SHOW POSTGRES INSTANCES` and `DESCRIBE POSTGRES INSTANCE`, one row per instance, under `cloud_results.providers.snowflake`. The discovery role needs `OPERATE` on each instance. See [Snowflake Setup](docs/providers/snowflake.md).
- **PostgreSQL identity and generated columns.** Each column in `table_analysis` now records `identity_kind`, `generated_kind` and `owned_sequence`. The workload bundle's `schema.sql` now writes identity clauses.

### Changed

- `workload finalize` no longer writes a statement whose counters did not change during the capture window.

### Fixed

- **User and role analysis failed on PostgreSQL 15 and earlier.** The query read `pg_auth_members.inherit_option`, which exists only on PostgreSQL 16 and later.
- **MySQL per-database object counts were lost under `ONLY_FULL_GROUP_BY`.** The count query failed on a server with the default `sql_mode` and was recorded as an analysis gap.
- **MySQL replication reads that the server rejected were reported as empty.** A user without `REPLICATION CLIENT` now gets an analysis gap, not an empty replica and binary log result.
- **The MySQL processlist summary looked server-wide without the `PROCESS` privilege.** When `Threads_connected` is larger than the processlist, the summary now sets `processlist_truncated` and the report gives a warning.

## [2.0.1] - 2026-09-24

### Changed

- `AGENTS.md` is now a guide for an agent that runs the tool. It says which files to send to PlanetScale, and it limits error correction to `config.yaml`. Contributor guidance is in `CONTRIBUTING.md`.

### Fixed

- `workload init` and `collect` no longer fail with `connection already closed` on a large `pg_stat_statements`.
- *Documentation* Corrections and clarifications for workload capture.

## [2.0.0] - 2026-09-15

### Added

- **Query workload capture.** A new opt-in `ps-discovery workload` subcommand records a PostgreSQL query workload over a few days from cron and writes a bundle for the PlanetScale migration team to plan a sharding scheme from. See [Workload Capture](docs/workload_capture.md) and [Workload Bundle Format](docs/workload-bundle.md).
- **Query log capture, for transaction shapes and per-value skew.** `pg_stat_statements` records statements rather than transactions and normalizes every literal, so it cannot say which tables one transaction writes together, or how unevenly a candidate shard key's values are accessed. Both answers are in the server's own query log, and `collect` can now read it. See [Capturing transaction shapes and values](docs/workload_capture.md#capturing-transaction-shapes-and-values).
- **PlanetScale cloud discovery provider.** Records the current PlanetScale Postgres estate: organizations, databases, branches, the cluster size and SKU each branch runs, and branch storage usage against capacity. Postgres databases only at this time.


## [1.3.1] - 2026-08-24

### Fixed

- **MySQL schema object counts were multiplied on servers with an empty schema.** A scoped (PlanetScale/Vitess-style) `information_schema` is now proven with `SHOW TABLES` before falling back to per-database iteration, and that iteration drops identical rows when merging. Previously a schema holding no base tables triggered the fallback, which re-ran every cross-database query once per schema.
- **Column metadata was lost on MySQL 5.6 and MariaDB before 10.2.** The column query is retried without `generation_expression` (MySQL 5.7.6+), rather than the whole statement failing and leaving `column_analysis` empty.
- **Binlog retention was always blank before MySQL 8.0.** `@@binlog_expire_logs_seconds` (8.0+) and `@@expire_logs_days` (removed in 8.4) are read independently, so a missing variable no longer skips the other.
- **Failed sub-queries are now reported.** `add_error` keeps the underlying exception, and analyzer errors and warnings appear as analysis gaps, so an empty section is distinguishable from a section that genuinely found nothing.
- The `information_schema.check_constraints` version guard (MySQL 8.0.16+) now runs, instead of the missing table being filed as a generic query failure.
- **MySQL feature detection reported features that no client used.** `LOCK TABLES` now comes from `Com_lock_tables` instead of `Table_locks_immediate`, Galera requires `wsrep_on=ON` with a real provider instead of any `wsrep_*` variable, and XA reads the `Com_xa_*` counters instead of `innodb_support_xa`. Each of the three old signals is true on a server that never uses the feature.

### Changed

- Refreshed the runtime dependencies (`boto3`, `botocore`, `s3transfer`) and the development dependencies (`cryptography`, `mypy`, `responses`, and others) to current versions.

## [1.3.0] - 2026-07-10

### Added

- **Config-driven runs.** The configuration file is now the source of truth. Running `ps-discovery` with no subcommand loads `./config.yaml` (auto-discovered) or the file passed to `--config` and runs whatever database and/or cloud modules it declares. Subcommands (`database`, `cloud`, `both`) remain available to run a single scope directly.
- Global run options (`--config`, `--engine`, `--providers`, `--output-dir`, `--log-level`) may now be given before or without a subcommand, e.g. `ps-discovery --config config.yaml`.
- Optional `modules:` list in the config file to explicitly select which modules run; when omitted, modules are inferred from the config contents.
- `setup.sh` now uses arrow-key selectors for engine and cloud provider (or the `PSDISCOVERY_ENGINE` / `PSDISCOVERY_PROVIDER` environment variables for non-interactive/CI use) and writes a starter `config.yaml`, never clobbering an existing one (writes `new-config.yaml` instead).

### Changed

- Minimum supported Python raised to **3.10** (3.9 is end-of-life); CI test matrix is now Python 3.10–3.14.
- Refreshed runtime and development dependencies to current versions, and regrouped Dependabot updates into `production`, `development`, and `github-actions` groups on a 14-day cooldown to reduce PR volume.

### Removed

- Configuration is now **YAML-only**; JSON config input is no longer supported.
- `config-template` no longer accepts `--format`; the output path must end in `.yaml` or `.yml`.

## [1.2.0] - 2026-05-26

### Added

- **MySQL and Vitess database discovery** alongside PostgreSQL, with engine selection via `--engine`. MySQL engine recognition in AWS and GCP cloud discovery (RDS MySQL, Aurora MySQL, Cloud SQL MySQL) ([guide](docs/mysql.md))
- **Neon** cloud discovery provider for projects, branches, and compute endpoints ([guide](docs/providers/neon.md))

### Fixed

- AWS Aurora: exclude `rdsadmin` from the database catalog to avoid permission errors
- Skip per-backend temporary schemas during schema analysis on clusters with very large `pg_namespace`

## [1.1.0] - 2026-03-09

Initial public release of PlanetScale Discovery Tools — a comprehensive suite for analyzing PostgreSQL databases and cloud infrastructure environments to support migration planning.

### Database Discovery

- **Configuration Analysis**: PostgreSQL server version, runtime settings, and tuning parameters
- **Schema Analysis**: Tables, columns, indexes, constraints, views, functions, triggers, sequences, and partitions
- **Performance Analysis**: Connection stats, query performance (via pg_stat_statements), cache hit ratios, index usage, lock analysis, replication lag, and wait events
- **Security Analysis**: Users, roles, permissions, row-level security policies, SSL configuration, and privilege escalation risks
- **Advanced Features Analysis**: Extensions, custom data types, foreign data wrappers, PostGIS, and other PostgreSQL-specific features
- **Data Size Analysis** (opt-in): Large column detection and LOB identification for migration sizing

### Cloud Infrastructure Discovery

- **AWS**: RDS instances, Aurora clusters, VPC topology (subnets, security groups, NACLs, route tables, NAT gateways), and focused single-database analysis mode
- **GCP**: Cloud SQL instances, AlloyDB clusters with storage usage via Cloud Monitoring API, VPC networks, and firewall rules
- **Supabase**: Managed PostgreSQL project inventory, connection pooling configuration, and database details
- **Heroku**: Postgres add-ons, PgBouncer pooling detection, follower/replica databases, cross-app attachments, and plan-based resource specifications

### CLI and Reporting

- Unified `ps-discovery` CLI with `database`, `cloud`, and `both` subcommands
- YAML configuration-driven execution for repeatable discovery runs
- JSON output containing complete structured analysis results
- Optional local markdown summary for quick review (`--local-summary`)
- Focused analysis mode (`--target-database`) for single-database cloud infrastructure scoping
- Configurable analyzer selection (`--analyzers`) to run only the modules you need

### Reliability and Safety

- Metadata-only collection — no actual table data is ever accessed
- Graceful degradation on permission errors — one module failure does not stop the entire discovery
- 5-minute query timeout to prevent runaway queries
- Read-only operation with minimal database performance impact
- Output files restricted to owner-only permissions (0600)
- 372 unit tests covering all analyzers
