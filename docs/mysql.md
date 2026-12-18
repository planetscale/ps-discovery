# MySQL Database Discovery Setup

## Overview

The PlanetScale Discovery CLI can analyze MySQL and MySQL-compatible databases including standard MySQL, MariaDB, Percona Server, Amazon Aurora MySQL, Google Cloud SQL for MySQL, Azure Database for MySQL, and PlanetScale (Vitess). The tool collects metadata about database configuration, schema structure, performance characteristics, replication topology, and feature usage without accessing actual table data.

> **Cloud provider support:** MySQL discovery is supported on AWS RDS MySQL,
> Aurora MySQL, GCP Cloud SQL MySQL, and Azure Database for MySQL Flexible
> Server. The Supabase, Heroku Postgres, Neon, and Render providers are
> PostgreSQL-only.

## Prerequisites

- MySQL-compatible database server (MySQL 5.7+, MySQL 8.0+, MariaDB 10.x, or compatible)
- Database user with read-only access to `information_schema` and system tables
- Python package: `pip install ".[mysql]"` (or select MySQL during `./setup.sh`)

## Quick Start

```bash
# Install with MySQL support
pip install ".[mysql]"

# Run discovery against a MySQL server directly
ps-discovery database --engine mysql --host db.example.com -u root -W

# Or run with a config file
ps-discovery --config mysql-config.yaml

# Generate a MySQL configuration template
ps-discovery config-template --output mysql-config.yaml --engines mysql
```

## Authentication Setup

### Option 1: Command-Line Flags

```bash
ps-discovery database --engine mysql \
  --host db.example.com \
  --port 3306 \
  --username discovery_user \
  -W  # prompts for password
```

### Option 2: Configuration File

```yaml
engine: mysql

mysql:
  host: db.example.com
  port: 3306
  database: ""  # Leave empty to discover all databases
  username: discovery_user
  password: your_password
  ssl_mode: disabled
```

Then run (the engine and modules come from the config):

```bash
ps-discovery --config mysql-config.yaml
```

### Option 3: Environment Variables

```bash
export MYSQL_HOST=db.example.com
export MYSQL_PORT=3306
export MYSQL_USER=discovery_user
export MYSQL_PASSWORD=your_password
export MYSQL_SSL_MODE=disabled
export DISCOVERY_ENGINE=mysql
```

Then run with minimal flags:

```bash
ps-discovery database --engine mysql
```

## Required Privileges

### Standard MySQL

Create a dedicated read-only user for discovery:

```sql
-- Create the discovery user
CREATE USER 'planetscale_discovery'@'%' IDENTIFIED BY 'secure_password_here';

-- Grant read access to all databases (for schema analysis)
GRANT SELECT ON *.* TO 'planetscale_discovery'@'%';

-- Grant process privilege (for performance analysis, SHOW PROCESSLIST)
GRANT PROCESS ON *.* TO 'planetscale_discovery'@'%';

-- Grant replication client (for binary log and replica status)
GRANT REPLICATION CLIENT ON *.* TO 'planetscale_discovery'@'%';

-- Apply changes
FLUSH PRIVILEGES;
```

### Amazon RDS / Aurora MySQL

The same grants apply. Create the user through the RDS master user:

```sql
CREATE USER 'planetscale_discovery'@'%' IDENTIFIED BY 'secure_password_here';
GRANT SELECT ON *.* TO 'planetscale_discovery'@'%';
GRANT PROCESS ON *.* TO 'planetscale_discovery'@'%';
GRANT REPLICATION CLIENT ON *.* TO 'planetscale_discovery'@'%';
```

Note: Some RDS-specific status variables may not be accessible. The tool handles this gracefully and reports any gaps.

### Google Cloud SQL for MySQL

Same grants as standard MySQL. If using Cloud SQL Auth Proxy, configure the proxy connection details as the host:

```yaml
mysql:
  host: 127.0.0.1  # Cloud SQL Proxy listens locally
  port: 3306
  username: planetscale_discovery
  password: your_password
```

### PlanetScale (Vitess)

For PlanetScale databases, your existing database credentials are sufficient. The discovery tool automatically detects PlanetScale/Vitess environments and adapts its queries accordingly.

```bash
ps-discovery database --engine mysql \
  --host aws.connect.psdb.cloud \
  --username your_branch_username \
  -W \
  --ssl-mode required
```

Or via config:

```yaml
engine: mysql

mysql:
  host: aws.connect.psdb.cloud
  port: 3306
  username: your_branch_username
  password: your_branch_password
  ssl_mode: required
```

**PlanetScale-specific behavior:**

- The tool detects scoped `information_schema` (Vitess) and automatically falls back to per-database iteration
- System databases (`_vt`, `mysql`, `performance_schema`) are excluded
- Features not supported by Vitess (e.g., foreign keys in older versions, stored procedures) are detected and reported

## SSL Configuration

The `ssl_mode` setting controls how the connection to MySQL is secured:

| Mode | Description |
|------|-------------|
| `disabled` | No SSL (default for local connections) |
| `preferred` | Use SSL if available, fall back to unencrypted |
| `required` | Require SSL, but don't verify the server certificate |
| `verify-ca` | Require SSL and verify the server certificate against the CA |
| `verify-identity` | Require SSL, verify the certificate, and verify the hostname |

MySQL's own spelling of these modes, such as `VERIFY_IDENTITY`, is accepted. An unset or empty `ssl_mode` means `disabled`, the default. With any other value, such as `require`, `verify-full` or a YAML `true` or `false`, the tool refuses to connect.

With `required`, `verify-ca` or `verify-identity`, the connection fails when the server offers no TLS. With `preferred`, the connection continues without TLS. The tool needs PyMySQL 1.2.0 or later, which stops before it sends the login.

For PlanetScale and most cloud-hosted MySQL instances, use `required` or higher.

## What Data Is Collected

### Configuration Analysis
- MySQL version, distribution (MySQL, MariaDB, Percona, Aurora), and build information
- Server variables (`SHOW GLOBAL VARIABLES`)
- Cloud platform detection (RDS, Aurora, Cloud SQL, PlanetScale, Azure, on-premise)

### Schema Analysis
- Database list (excluding system databases)
- Table metadata: row counts, data size, index size, storage engine, collation, row format
- Column details: data types, nullability, defaults, auto-increment, generated columns
- Indexes: type (BTREE, HASH, FULLTEXT, SPATIAL), uniqueness, cardinality, prefix lengths
- Index row operations (`io_counters` on each index): the rows fetched, updated and deleted through the index, from `performance_schema`. The counts start when the server starts, or when someone truncates `table_io_waits_summary_by_index_usage`. MySQL counts no index scans, so a range read that returns 30 rows counts 30 fetches. An index of a table that no statement opened since the start has no `io_counters`. No index has them when `performance_schema`, the instrument `wait/io/table/sql/handler` or the consumer `global_instrumentation` is off, when the role cannot read those settings, or when the server is Vitess. Through Vitess's vtgate, a `performance_schema` read goes to one shard, so on a sharded keyspace its counts are those of one shard. The tool treats the server as vtgate when `information_schema` is scoped to one database, when `@@version` contains `Vitess`, or when `@@version_comment` is vtgate's build string. A warning in `analysis_gaps` says which
- Column distinct counts (`column_statistics`): for each column that leads an index, InnoDB's estimate of its distinct values, which is the cardinality of the index's first key part. A column that leads several indexes gets the largest estimate. Prefix key parts such as `KEY (name(10))`, functional key parts, and indexes of empty tables or with no statistics yet are left out
- Views: definitions, updatability, definer, security type
- Stored procedures and functions: bodies, parameters, return types, definer, deterministic flag. A body reads `null` when the discovery user can see the routine but not its body; the global `SELECT` granted in the setup above shows every body
- Triggers: events, timing, firing order, action statements. MySQL lists a trigger only to a user with the `TRIGGER` privilege on its table, which the setup above leaves out because it also allows creating and dropping triggers. Without it, the report has no triggers and records a gap saying they may be missing
- Foreign key constraints with referential actions (CASCADE, SET NULL, etc.)
- CHECK constraints (MySQL 8.0.16+)
- Partitioning details: method, expression, partition sizes
- Per-database aggregates: object counts, storage engine distribution, index types, column types

Row counts, data and index sizes, index cardinality and table update times are the server's own statistics, read from `information_schema`. A row count is an estimate. MySQL 8.0 and later cache these statistics, and by default return a cached value for up to a day (`information_schema_stats_expiry = 86400`). A table loaded after the cache was filled can then report far fewer rows than it holds. Discovery sets `information_schema_stats_expiry = 0` for its own session, so MySQL reads the statistics from the storage engine for each query.

The setting changes only the discovery session, not the server. On a server with many tables, the schema analysis can take longer, because MySQL reads the storage engine for each table. MySQL 5.7 and MariaDB have no such cache and refuse the setting. Discovery then continues and records no gap. Any other server that refuses the setting can return cached values.

### Performance Analysis
- Global status counter deltas (per-second and per-day rates)
- Process list summary by command, user, host, database, and state
- InnoDB lock counters and current lock waits
- Deadlock detection from InnoDB status

### Replication Analysis
- Replica status (supports both modern `SHOW REPLICA STATUS` and legacy `SHOW SLAVE STATUS`)
- Binary log inventory and current position
- Binary log retention settings
- Binary log format (ROW, STATEMENT, MIXED)

### Security Analysis
- Aggregate user counts (total users, accounts without passwords, wildcard host accounts, locked accounts)
- Authentication plugin distribution (mysql_native_password, caching_sha2_password, etc.)
- SSL/TLS status (availability, required transport, TLS versions, users requiring SSL)
- Privilege summary (counts of users with broad privileges, SUPER, replication grants, database-level grants)
- Password validation policy settings

No individual usernames or specific grant details are collected.

### Feature/Technology Detection
- Full-text indexing usage
- Geospatial data types
- Foreign key constraints
- Table partitioning
- InnoDB compression
- SSL/TLS configuration
- Explicit table locking patterns
- XA transactions
- Prepared statements
- Galera Cluster (wsrep) detection

## What Is NOT Collected

- Table contents or row data
- Query text or slow query log entries
- User passwords or authentication credentials
- Connection strings or URIs
- Application code or business logic
- Billing or account information

## Configuration Examples

### Discover All Databases

Leave the `database` field empty to discover every database the user can access:

```yaml
engine: mysql

mysql:
  host: db.example.com
  port: 3306
  database: ""
  username: planetscale_discovery
  password: your_password
```

### Target a Specific Database

Set the `database` field to focus on one database:

```yaml
engine: mysql

mysql:
  host: db.example.com
  port: 3306
  database: my_application_db
  username: planetscale_discovery
  password: your_password
```

The schema analysis and the schema-based feature checks then cover that
database alone. Server configuration, status counters, the process list,
replication and user accounts belong to the whole server, so they still
describe the whole server.

### Combined MySQL + Cloud Discovery

```yaml
engine: mysql

mysql:
  host: db.example.com
  port: 3306
  username: planetscale_discovery
  password: your_password

providers:
  aws:
    enabled: true
    regions:
      - us-east-1

output:
  output_dir: ./mysql_discovery_output
```

Run with (the engine and modules come from the config):

```bash
ps-discovery --config combined-config.yaml
```

### Select Specific Analyzers

Run only the analyzers relevant to your assessment:

```bash
# Schema and features only
ps-discovery database --engine mysql --host db.example.com -u root -W \
  --analyzers schema,features

# Performance and replication only
ps-discovery database --engine mysql --host db.example.com -u root -W \
  --analyzers performance,replication
```

Available MySQL analyzers: `config`, `schema`, `performance`, `replication`, `security`, `features`

## Workload Capture

`ps-discovery workload` records the query workload from the `performance_schema`
statement digests over a few days, for sharding design. It is opt-in and
separate from discovery. Turn it on with `mysql.workload.enabled: true`. See
the MySQL section of [Query Workload Capture](workload_capture.md#mysql).

## Troubleshooting

### "PyMySQL is not installed" Error

**Problem:** MySQL dependencies are not installed.

**Solution:**
```bash
pip install ".[mysql]"
# Or re-run setup.sh and select MySQL when prompted
```

### "Can't connect to MySQL server" Error

**Problem:** Cannot reach the MySQL server.

**Solution:**
1. Verify the host and port are correct
2. Check that the MySQL server is running and accepting connections
3. Verify firewall rules allow connections from your machine
4. For cloud databases, ensure the IP allowlist includes your address

### "Access denied" Error

**Problem:** Authentication failed.

**Solution:**
1. Verify the username and password are correct
2. Check that the user has the required grants (see [Required Privileges](#required-privileges))
3. For PlanetScale, verify the branch credentials are active

### Incomplete Results or Gaps

**Problem:** Some analysis modules report errors or missing data.

**Solution:**
- Check the `analysis_gaps` section of the JSON report for specific details. A gap for a failed query has `code: "query_failed"`, and its `section` names the part of the results that the query was for. See [Analysis gaps](output-format.md#analysis-gaps)
- Ensure the user has `PROCESS` and `REPLICATION CLIENT` privileges
- Some managed services restrict access to certain system tables — the tool reports these as gaps and continues with available data

### PlanetScale/Vitess-Specific Issues

**Problem:** Schema analysis seems slow or incomplete.

**Solution:**
- PlanetScale uses scoped `information_schema`. The tool detects this and iterates per-database, which takes longer with many databases.
- Verify your branch credentials have access to the databases you want to analyze.
- Some Vitess features (e.g., stored procedures, triggers) may not be available — the tool reports these as gaps.

## Support

For issues with the discovery tool:
- Report bugs: https://github.com/planetscale/ps-discovery/issues
- Documentation: See main [README.md](../README.md)

For MySQL or PlanetScale-specific questions:
- PlanetScale Documentation: https://planetscale.com/docs
- MySQL Documentation: https://dev.mysql.com/doc/
