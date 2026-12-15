# PlanetScale SQL-Based Discovery

This directory contains a standalone SQL script for customers who cannot run the full PlanetScale Discovery CLI tool directly in their environment but can execute SQL queries against their PostgreSQL database.

## Overview

The `planetscale_discovery.sql` script collects the same key metadata as the CLI tool, including:

- PostgreSQL version and configuration
- Database catalog and schema structure
- Table details, columns, and data types
- Index analysis and usage statistics
- Constraints and foreign key relationships
- Functions, triggers, views, and sequences
- Extensions and advanced features
- Partitioning information
- Performance statistics
- Replication status
- Security and user information
- Query performance counters per statement, without the statement text (if pg_stat_statements is available)

**Important:** This script only collects metadata - no actual customer data is queried. All operations are read-only.

## Requirements

### Minimum PostgreSQL Version

- PostgreSQL 10 or later
- `psql` 10 or later as the client

The script reads views and columns that PostgreSQL 10 added, such as `pg_sequences` and the `_lsn` columns of `pg_stat_replication`, so on PostgreSQL 9.6 and earlier those sections fail. `pg_stat_statements` names its time columns `total_exec_time` and `mean_exec_time` from extension version 1.8 (PostgreSQL 13), and `total_time` and `mean_time` before. The script reads the names the installed view has, so an extension that was not updated after a server upgrade also works.

### Required Permissions

Run the script as a dedicated low-privilege role. It does not need a superuser or the provider's admin role, and you should not use one: the script reads objects that other roles in the database can create, so the role that runs it should hold no more privileges than it needs. Create the role like this:

```sql
-- Create a dedicated discovery user
CREATE USER planetscale_discovery WITH PASSWORD 'secure_password';

-- Grant connect permission
GRANT CONNECT ON DATABASE your_database TO planetscale_discovery;

-- Grant usage on schemas
GRANT USAGE ON SCHEMA public TO planetscale_discovery;
GRANT USAGE ON SCHEMA your_schema TO planetscale_discovery;

-- Grant read access to system catalogs (automatically available to all users)
-- No additional grants needed for pg_catalog views

-- Statistics and pg_stat_statements access (PostgreSQL 10+)
GRANT pg_monitor TO planetscale_discovery;
-- Or, for the statistics alone:
-- GRANT pg_read_all_stats TO planetscale_discovery;

-- If pg_stat_statements is installed in a schema other than public
GRANT USAGE ON SCHEMA its_schema TO planetscale_discovery;
```

**Note:** Most system catalog queries work without elevated privileges. Some advanced features (like `pg_stat_statements` or replication views) may require additional permissions depending on your PostgreSQL configuration.

### Managed PostgreSQL Services

This script works with managed PostgreSQL services:

- **AWS RDS/Aurora PostgreSQL**
- **GCP Cloud SQL/AlloyDB**
- **Azure Database for PostgreSQL**
- **Supabase**
- **Heroku Postgres**
- **Neon**
- **Render Postgres**
- **Self-hosted PostgreSQL**

On each of them, use the dedicated role above rather than an admin role such as `postgres` on Supabase, `neondb_owner` on Neon, or the default user that Render creates with the database. Create the role with the admin role, then run the script as the new role.

Connect directly or through a session-mode pooler. A transaction-mode pooler can send each statement to a different server connection, so the session settings the script makes first would not apply to the queries that follow.

Some replication and advanced statistics views may not be accessible on managed services - the script handles this gracefully.

## Important: Multiple Databases

⚠️ **Critical Limitation:** PostgreSQL clusters can contain multiple databases, but this SQL script can only analyze **one database at a time** - the database you connect to.

### How to Check Which Databases Exist

Before running the discovery script, check what databases exist in your cluster:

```bash
# List all databases
psql -h your-hostname -U your-username -d postgres -c "\l"

# Or with SQL
psql -h your-hostname -U your-username -d postgres -c "SELECT datname, pg_size_pretty(pg_database_size(datname)) AS size FROM pg_database WHERE datistemplate = false ORDER BY pg_database_size(datname) DESC;"
```

### Running Discovery on Multiple Databases

If your cluster has multiple databases with application data, you need to run the script separately for each database:

```bash
# Run on the first database
psql -h your-hostname -U your-username -d database1 \
     -f planetscale_discovery.sql -o database1_discovery.txt

# Run on the second database
psql -h your-hostname -U your-username -d database2 \
     -f planetscale_discovery.sql -o database2_discovery.txt
```

**Important:** The default `postgres` database is usually empty. Make sure to run the script against your actual application database(s)!

## Usage

### Using psql (Recommended)

The simplest method is to use the `psql` command-line tool:

```bash
# Basic usage - output to terminal
psql -h your-hostname \
     -p 5432 \
     -U your-username \
     -d your-database \
     -f planetscale_discovery.sql

# Recommended: Save output to a file
psql -h your-hostname \
     -p 5432 \
     -U your-username \
     -d your-database \
     -f planetscale_discovery.sql \
     -o discovery_output.txt

# With SSL/TLS (recommended for security)
psql "host=your-hostname port=5432 dbname=your-database user=your-username sslmode=require" \
     -f planetscale_discovery.sql \
     -o discovery_output.txt

# Using environment variable for password (avoid typing password interactively)
PGPASSWORD='your-password' psql -h your-hostname \
                                 -U your-username \
                                 -d your-database \
                                 -f planetscale_discovery.sql \
                                 -o discovery_output.txt
```

**Environment Variables:**

You can also use standard PostgreSQL environment variables:

```bash
export PGHOST=your-hostname
export PGPORT=5432
export PGDATABASE=your-database
export PGUSER=your-username
export PGPASSWORD=your-password

# Then simply run:
psql -f planetscale_discovery.sql -o discovery_output.txt
```

## Output Format

The script generates a comprehensive text report with clearly labeled sections:

```
==================================================================================
PlanetScale PostgreSQL Discovery Analysis
Generated at: 2024-01-15 10:30:00 UTC
==================================================================================

==================================================================================
SECTION 1: VERSION AND CONFIGURATION
==================================================================================
[Configuration details...]

==================================================================================
SECTION 2: DATABASE CATALOG
==================================================================================
[Database inventory...]

[...additional sections...]
```

## What to Do with the Output

### 1. Save the Output File

Save the complete output to a file:

```bash
# If you didn't use -o flag during execution
psql [...] -f planetscale_discovery.sql > discovery_output.txt 2>&1
```

### 2. Share with PlanetScale

Share the output file via:

- Email (if file size permits)
- Secure file sharing service

### 3. Compress Large Files

If the output file is large (common for databases with many tables):

```bash
# Create compressed archive
gzip discovery_output.txt

# Or zip format
zip discovery_output.zip discovery_output.txt
```

## Expected Output Size

The output size varies based on your database:

- **Small database** (< 50 tables): 50-200 KB
- **Medium database** (50-500 tables): 200 KB - 2 MB
- **Large database** (500+ tables): 2 MB - 20 MB+

The script limits detailed column information to the 500 largest tables to keep output manageable.

## Troubleshooting

### "permission denied" Errors

Some sections may fail with permission errors on managed databases. This is expected and the script continues:

```
ERROR: permission denied for table pg_stat_replication
```

These are gracefully handled - the sections that succeed provide sufficient information.

### pg_stat_statements Not Available

If the extension isn't installed, the script prints:

```
Skipped: pg_stat_statements is not installed in this database
```

This is expected. The other sections are not affected.

### Connection Issues

If you have connection problems:

```bash
# Test basic connectivity first
psql -h your-hostname -U your-username -d your-database -c "SELECT version();"

# Check for firewall issues
nc -zv your-hostname 5432

# Verify SSL requirements
psql "host=your-hostname sslmode=require" -c "SELECT version();"
```

### Timeout Issues

The script stops any single query after 5 minutes, and gives up on a query that waits more than 5 seconds for a lock. Either one prints an error for that query, and the script continues with the next one. A failed query leaves its whole section empty, not only the row for the table that timed out:

```
ERROR:  canceling statement due to statement timeout
ERROR:  canceling statement due to lock timeout
```

For a very large database, raise the limit by editing the `SET statement_timeout` line at the top of the script. A lock timeout means another session held a lock on a table, for example during DDL. Run the script again later.

### Character Encoding Issues

If you see encoding errors in output:

```bash
# Explicitly set client encoding
psql --set client_encoding=UTF8 \
     -h your-hostname \
     -U your-username \
     -d your-database \
     -f planetscale_discovery.sql \
     -o discovery_output.txt
```

## Security Considerations

### What the Script Does NOT Collect

- ❌ Actual table data or row contents
- ❌ Query result sets
- ❌ Password hashes or credentials
- ❌ Application code or business logic
- ❌ Personal Identifiable Information (PII)
- ❌ Connection strings with passwords
- ❌ Statement text from `pg_stat_activity` or `pg_stat_statements`. Statement text can hold literal values, for example the password in `CREATE ROLE ... PASSWORD`, so the script leaves it out. It reports a `pg_stat_statements` entry by its `queryid` and counters, and a running statement by the `pid` of its session

### What the Script DOES Collect

- ✅ Table and column names
- ✅ Data types and constraints
- ✅ Index definitions
- ✅ Function and trigger code (if present)
- ✅ Configuration parameter names and values. The value of a string setting whose name contains `password`, `passphrase`, `secret`, `key`, `token` or `conninfo` shows as `[masked]`, because a standby's `primary_conninfo` can hold a replication password. The script masks a setting by its name only. A credential written into another setting, such as the environment of an `archive_command`, is shown as written
- ✅ User/role names (not passwords)
- ✅ Database sizes and statistics

### Safe to Run in Production

Yes, this script is safe to run in production:

- Apart from the session settings at the top, all queries are read-only (`SELECT` statements only), and the session is set to read-only before the first query
- No data modification (`INSERT`, `UPDATE`, `DELETE`, `DROP`, etc.)
- No schema changes (`CREATE`, `ALTER`, etc.)
- Minimal performance impact (reads from system catalogs)
- Size functions take a brief `ACCESS SHARE` lock on each table. The script waits at most 5 seconds for one and stops any query after 5 minutes
- It pins `search_path` to `pg_catalog`, with `pg_temp` last, and reads `pg_stat_statements` from the extension's own schema, so a function, operator or view that another role created in a schema such as `public` is never run. A temporary table that an earlier client left on a pooled connection cannot hide a catalog view either, because `pg_catalog` is searched first

However, as a best practice:

- Run during off-peak hours if possible
- Test in a non-production environment first
- Monitor query execution time on very large databases

## Support

If you encounter issues with the SQL script:

1. Check the Troubleshooting section above
1. Contact PlanetScale migration support
1. Include:
   - PostgreSQL version
   - Database platform (RDS, Cloud SQL, self-hosted, etc.)
   - Error message or unexpected output
   - Approximate database size

## Version History

- **v1.0** (2024-01): Initial release with comprehensive discovery queries

## License

This script is part of the PlanetScale Discovery Tools suite. See the main repository LICENSE file for details.
