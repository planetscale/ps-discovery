# neki_capture

One SQL script that collects what a PlanetScale migration engineer needs to design a sharding scheme for [PlanetScale Neki](https://neki.dev) from one PostgreSQL database, version 12 or later. It needs only `psql`. It reads no cloud API and installs nothing.

- `neki_capture.sql` reads the schema, the statistics and the query workload.
- `neki_log.py` is optional, and the only file that needs Python. It reads a server log export for the transactions, which the statistics cannot show.

## What it reads

`neki_capture.sql` reads catalogs and statistics views only:

- `pg_class`, `pg_attribute`, `pg_index`, `pg_constraint` and the other `pg_catalog` tables, for the schema
- `pg_stat_user_tables`, `pg_stat_user_indexes` and `pg_stats`, for sizes, activity and column statistics
- `pg_stat_statements`, for the query workload

It reads no table and changes nothing on the server. Reading a table's size takes the same light lock a `SELECT` takes, for an instant. The session is read-only, with a 60 second statement timeout, and a 5 second lock timeout so it never waits behind a schema change.

## Privileges

Use a dedicated role. The script leaves out every statement its own role runs, so a role your application also uses would hide the application's statements.

```sql
CREATE ROLE neki_capture LOGIN PASSWORD '...';
GRANT pg_monitor TO neki_capture;
GRANT SELECT ON ALL TABLES IN SCHEMA app TO neki_capture;
```

Repeat the last line for each schema. PostgreSQL shows a column's statistics in `pg_stats` only to a role that can `SELECT` the column, so the grant is needed to see them. The script never reads a table.

`pg_stat_statements` must be installed in the database you point it at. Adding it to `shared_preload_libraries` needs a restart, and `CREATE EXTENSION pg_stat_statements` needs a superuser or your provider's admin role.

## Running it

Run it from a directory of its own, which collects the files:

```bash
mkdir neki-capture && cd neki-capture && umask 077
psql -X "host=db.example.com dbname=app user=neki_capture" -f /path/to/neki_capture.sql -v mcv=on
```

`-v mcv=on` also writes the most common values of identifier-like columns, which a sharding scheme is planned from. That file holds real values from your data: see [Files that hold real values](#files-that-hold-real-values). One run with it is enough.

Leave the password out of the connection string and set `PGPASSWORD` or use `~/.pgpass` instead. The other `PG*` environment variables work too.

**Run it two or more times.** Each run writes one snapshot, and the workload is what changed between the first and the last. Runs an hour or more apart, spread across a busy period, describe the workload best. A cron entry works, without `-v mcv=on` once one run has had it:

```cron
0 * * * * cd /path/to/neki-capture && umask 077 && psql -X "..." -f /path/to/neki_capture.sql
```

The script stops with exit code 3, before writing any file, when the server is older than PostgreSQL 12 or the role cannot read `pg_stat_statements`. When a privilege is missing for one part, psql prints the error, that part is left out of the snapshot, and the run continues and ends with a warning that names the parts left out. A role that can see only its own statements' text gets a warning to grant it `pg_read_all_stats`.

## Capturing transactions

PostgreSQL's statistics count statements, not transactions, so they cannot show which tables your application writes together. Two tables written in one transaction usually belong on the same shard. To capture that, log a sample of whole transactions for the whole capture, then hand the log to `neki_log.py`.

As a superuser, on PostgreSQL 12 or later:

```sql
ALTER SYSTEM SET log_transaction_sample_rate = 0.01;
ALTER SYSTEM SET log_min_duration_statement = -1;
ALTER SYSTEM SET log_statement = 'none';
ALTER SYSTEM SET log_destination = 'stderr,csvlog';  -- keep what you had, add csvlog
SELECT pg_reload_conf();
```

None of these settings needs a restart, but csvlog needs `logging_collector = on`, which does. On a managed service, set the same parameters where its configuration lives, such as the parameter group on RDS.

- `log_transaction_sample_rate` is the share of transactions logged, each one with every statement. Choose it with your migration engineer. The log holds about rate × statements, at 150 to 300 bytes per statement.
- `log_min_duration_statement = -1` and `log_statement = 'none'` stop PostgreSQL from also logging single statements from transactions outside the sample.
- On PostgreSQL 13 and later, `ALTER SYSTEM SET log_parameter_max_length = 0` keeps bind values out of the log. The transactions are still captured, but not which values they share. A client that writes literals into its SQL still puts them in the statement text.

After the last `neki_capture.sql` run, export the csvlog files (`*.csv` in the log directory) and run, in the capture directory, with Python 3.10 or later:

```bash
python /path/to/neki_log.py /path/to/postgresql-*.csv
```

It writes `neki-transactions.csv` from the logged transactions of the captured database that ran at least partly between the first and the last snapshot. It keeps whole transactions, so a transaction that began before the first snapshot or ended after the last is written with all its statements, and only those that name one of your tables or views. It prints how many statements it left out, by reason: another database, a transaction outside the capture window, a log row it already read, or a transaction that names none of your tables or views. If `log_timezone` is not UTC, pass it with `--log-timezone`.

Then turn the logging off:

```sql
ALTER SYSTEM RESET log_transaction_sample_rate;
ALTER SYSTEM RESET log_min_duration_statement;
ALTER SYSTEM RESET log_statement;
ALTER SYSTEM RESET log_destination;
SELECT pg_reload_conf();
```

Delete the exported log files once the capture is sent. They hold values from your queries.

## What it writes

| File | Holds |
| --- | --- |
| `neki-snapshot-<time>.jsonl` | One reading: the schema, sizes, column statistics (no values), `pg_stat_statements`, and the table and index counters |
| `neki-mcv-<time>.csv` | Only with `-v mcv=on`. See below |
| `neki-transactions.csv` | Only after `neki_log.py`. See above |

A snapshot holds one JSON object per line, one line per part. A part the server refused is missing from the file, never written empty, and a field that could not be read is left out. The last line, `"section": "end"`, lists every part the run attempted and every part it wrote. A snapshot without that line was cut short, by a killed run or a full disk, and a part attempted but not written was refused. A table that has never been analyzed has a row count of -1, unknown, never 0.

The schema is copied as written: view bodies, index and partition expressions, and `CHECK` and other constraint definitions. A definition can hold a literal its author wrote, such as `CHECK (status <> 'void')`, but never a value read from a row.

### Statement text

Statement text comes from `pg_stat_statements`, which replaces the literal values of `SELECT`, `INSERT`, `UPDATE`, `DELETE` and `MERGE` statements with `$1`, `$2` and so on. It does the same for the query of a `DECLARE ... CURSOR` from PostgreSQL 16, and stores it as written before. A stored text can still hold a value. The script removes comments, and it keeps the text of those statements only, with a cursor reduced to its query. It drops the text of every other statement, so `SET`, `CREATE ROLE ... PASSWORD` and other utility statements never reach the file.

In a text it keeps, the script masks each quoted string, `$$`-quoted string and number that is left. It writes `$n` in its place, numbered after the highest `$n` in the text, and a `masked` field on the statement counts the strings as `literal` and the numbers as `number`. A statement with nothing masked has no `masked` field. Two kinds of integer stay as written:

- A whole `ORDER BY` or `GROUP BY` item, such as `ORDER BY 1`. In a query's `ORDER BY` or `GROUP BY` it is a column position. In the `ORDER BY` of a window or an aggregate it is a constant written in the query.
- A type's modifiers, such as `numeric(10,2)`.

The script drops a text as `literal` when it cannot read a quote in it, such as a backslash in a quoted string or a tagged dollar quote like `$fn$`. It also drops a text as `literal` when a comment marker, `--` or `/*`, is inside a quoted string or identifier, because stripping the comment would join text across the quotes. Masking starts with the statements that took the most execution time and stops after 1,000,000 characters of text, to keep the run well inside its time limit. Past that, a text that holds a quote, or a `$` that starts no parameter, is dropped as `literal`, and one that holds a number as `number`.

A dropped statement keeps its counters and the reason, so the migration engineer can see what share of the workload was left out.

### Files that hold real values

`-v mcv=on` writes `neki-mcv-<time>.csv`: the most common values of identifier-like columns and their frequencies, from `pg_stats`. `neki-transactions.csv` holds the statements from the server log with whatever values the log carried. Both hold **real values from your data**. A sharding scheme is planned from where values fall, so the example above includes `-v mcv=on`. Leave it off only if your migration engineer agrees. Review both files before you send them, and delete them after the upload.

No other file holds a value from your data.

## What to send

Send a tarball of the capture directory, then delete it.

## Known limitations

This script is the smallest capture that a sharding design can start from. [ps-discovery](../README.md) does more, and each item below is something it handles that this script leaves to you.

- **It checks less before it starts.** It stops only when the server is older than PostgreSQL 12 or `pg_stat_statements` cannot be read. It does not check that you are connected to the primary, so on a standby it captures only the queries routed to that standby. Nor does it check `pg_stat_statements.track`: with `none` the capture holds no queries, and with `top` a statement inside a function is counted as the call, not on its own. Check these before the first run.
- **Most common values cover identifier-like columns only.** `-v mcv=on` reads columns whose names end in `id`, `uuid`, `guid` or `key`, of an integer, `uuid` or short text type, and values of 64 characters or less. It leaves out names that suggest a secret, such as `api_key`, `session_id` or `refresh_id`. A candidate shard key with another name, such as `tenant` or `region`, is not included. ps-discovery reads the columns your migration engineer names, and can hash the values instead of sending them.
- **Some statement text is still dropped.** A text with a backslash in a quoted string, a tagged dollar quote, or a comment marker inside a quoted string or identifier loses its text, keeping only its counters, and so does a text past the 1,000,000 characters that masking reads.
- **Some column positions are masked.** An integer in `GROUP BY ROLLUP`, `CUBE`, `GROUPING SETS` or `GROUP BY DISTINCT` is a column position, but the script masks it, so the text groups by a parameter.
- **Transactions come from a csvlog export only.** `neki_log.py` does not read stderr-format logs or pgAudit, and does not read the log over the database connection on RDS and Aurora. It does not measure what share of the window's statements the sampled log holds.
- **A partial snapshot still exits 0.** When the server refuses one part, the run continues and exits 0, so a cron job has to read the output to tell a partial snapshot from a complete one. The run prints a warning naming the parts left out, and the snapshot's last line lists the parts attempted and written.
- **Every snapshot holds the whole schema.** A database with tens of thousands of tables or partitions writes large files. Compress the directory before you send it.
- **It reads one PostgreSQL database and nothing around it.** It has no support for Citus, MySQL or Vitess, and reads no cloud provider's API, so the instance size, replicas and region are not captured.
