# Workload Bundle Format

## Overview

This document describes what `ps-discovery workload finalize` writes. A capture
on MySQL writes different files, described in [MySQL bundle](#mysql-bundle).

The bundle is the deliverable of a workload capture. Hand it to the PlanetScale
migration team, who use it to plan a sharding scheme for a migration to
[PlanetScale Neki](https://neki.dev). Sharding decisions need the query
workload, not only the schema: which tables a statement reads together, how
often each pattern runs, and how many rows each table holds.

The bundle holds captured data. It holds no conclusions. It recommends no shard
key and proposes no topology.

## The capture id

Every capture gets an eight-character id, and it appears in four places: the
bundle directory name, `manifest.json` as `capture_id`, and a
`-- neki:capture <id>` header at the top of `workload.sql` and `schema.sql`.

Files get separated. Someone unpacks two archives side by side, or attaches one
file to a ticket. The id ties them back together, and because it is derived
rather than random it also says *which* capture: the same database over the same
window always produces the same id, and any other pair produces a different one.
Re-running `finalize` on a session therefore writes the same directory rather
than a new one each time.

It is a truncated SHA-256 of the database name, its OID, and the window's start
and end. Nothing about the id is secret, and it identifies a capture rather than
a customer.

## Files

| File | Contents |
| --- | --- |
| `workload.sql` | the query log: one statement per record, `;`-terminated, with `-- neki:` metric headers |
| `schema.sql` | sequences, tables, indexes, constraints, views, and foreign keys last |
| `plantest_counts.json` | row count per table, plus NDV and null fraction for the indexed and constrained columns the capture role may `SELECT` ([why](#column-statistics)) |
| `plantest_counts-card.json` | identical bytes, under the second name the planning tools open |
| `manifest.json` | when the capture ran, over which intervals, and how the query log covered them |
| `column_stats.json` | per-column value distribution, for judging a shard key, with the most common values as hashes |
| `table_activity.json` | writes, index use, size and growth per table, over the measured window |
| `README.md` | a summary of what was collected, regenerated for each bundle |

Two more files appear only when the query log was captured:

| File | Contents |
| --- | --- |
| `burst.csv` | the query log: every statement the server logged, or a sample of whole transactions, **with literal values in the `parameters` column**, which is real data, by design. `session_id` and `command_tag` carry the transaction framing: which statements shared a session, and which rows opened or closed a transaction |
| `coverage.json` | how much of the aggregate workload the log windows observed, and whether they landed on ordinary traffic |

Both checks in `coverage.json` compare the log with the calls that a client
sent. A call that a function, procedure or trigger runs never reaches the log,
so the checks leave out the `nested_calls` of each statement.
`nested_calls_left_out` counts those calls, and `statements.only_nested` counts
the statements that ran only inside a function, procedure or trigger. When the
server cannot separate the two (PostgreSQL 13 and earlier), `nesting_unknown` is
`true` and the checks count every call.

A log written with `log_transaction_sample_rate` holds a sample of the
transactions, each one whole. `sampling.rates` lists the rate each log window
was written at, and `sampling.bursts_without_a_rate` counts the windows read as
a complete log because no rate was recorded. `representativeness` divides each
window's statement count by its rate before comparing it with the aggregate
window, and reports the result as `estimated_statements_per_second`.

Each entry in `coverage.heaviest_not_observed` carries `expected_in_log`: the
statement's calls times the share of the window's calls that the log holds.
That share covers both a sample and a log that covers only part of the window.
`chance_absent` is the probability of seeing the statement zero times at that
expectation if each of its calls ran in its own transaction, and
`not_observed_likely_by_chance` counts the missed statements whose
`chance_absent` is at least 0.05. A statement with a high `chance_absent` was
missed by chance.

`chance_absent` is a lower bound. A sample takes whole transactions, so calls
that share a transaction are kept or missed together. A statement that runs
5,000 times in 5 transactions, sampled at 0.001, has a `chance_absent` of
0.007 but is missed 99.5% of the time. `pg_stat_statements` records no
per-statement transaction count, so the tool cannot tell the two apart. Before
reading a low `chance_absent` as a gap in the log, check whether the statement
runs many times inside one transaction, in a loop or a batch.

Every capture declares the columns your migration engineer names, and the
bundle then holds one more file:

| File | Contents |
| --- | --- |
| `distributions.json` | the most common values of each declared column and how often each occurs, **which are values from your data, verbatim by default, hashed with `hash_values: true`**. See [Value distributions](#value-distributions) |

The first four are the planning tools' input. `manifest.json`,
`column_stats.json`, `table_activity.json` and `distributions.json` are read by
the migration tooling rather than the planning tools: one records how the
capture was taken, the others what the data looks like and how it was used.
Nothing else is written, because a file nothing reads is a file someone has to
explain. Counts that describe the capture — how many statements were collected,
how many were left out and why — are printed by `finalize` and summarized in
`README.md`.

Every file is mode `0600`. The directory is mode `0700` and carries a
`.gitignore`, so you cannot commit the bundle by accident.

Keep the bundle a directory and hand it over whole. The files reference each
other by relative path, and the planning tools resolve some default paths inside
the bundle directory.

## Statement selection

`workload.sql` is the query log, so it holds query patterns only: `SELECT`,
`INSERT`, `UPDATE`, `DELETE` and `MERGE`. The filter is an allowlist rather than
a blocklist. A blocklist always misses the next case, such as DDL, `GRANT`,
`CHECKPOINT` or transaction control.

The tool also excludes statements that name no relation in `schema.sql`. These
are monitoring queries, `psql` queries and this tool's own catalog reads. They
are not the application's workload, and no planner can route a statement whose
relation is absent from the schema file.

When `workload.schemas` is set, a statement can name only tables in a schema
that the setting leaves out. That statement can be the application's, so the
tool counts it apart, per schema, and the README lists the schemas captured.

A view is a relation for this purpose. An application that reads through a view
names only the view, so `schema.sql` carries the view definitions and the filter
counts the view names. An extension's views do not count, however, even when the
extension installed them into an ordinary schema: `public.pg_stat_statements`
belongs to `pg_stat_statements`, not to the application, and counting it would
return this tool's own reads to the query log. The tool reads the extension that
owns each view from the catalog, so a view such as PostGIS's
`public.geometry_columns` is left out of `schema.sql` and of the count too.
`CREATE EXTENSION` creates it on the target.

`finalize` counts both kinds and names them in its summary. The tool ranks, caps
and samples nothing. It emits every statement that ran during the window and
names a captured relation, however rare. A statement found in existing
PostgreSQL statistics but that did not run during the capture window is
excluded.
Deciding which statements matter needs a cost model and a candidate topology,
which the planning tools supply.

### Metric headers

Each record in `workload.sql` carries its counters as comments, so the file
holds the traffic weight as well as the statement:

    -- neki:stmt id=<statement id>
    -- neki:metrics calls=12904 total_exec_time_ms=88213.4 rows=1032320 nested_calls=0
    SELECT ... ;

A query log alone weights every pattern equally, so the weight travels with the
statement.

`nested_calls` counts how many of the `calls` ran inside a function, procedure
or trigger. It comes from the `toplevel` column of `pg_stat_statements`. A
statement whose `nested_calls` equals `calls` ran only inside one, so it can
name `NEW`, `OLD` or a function parameter, which exist only there. PostgreSQL
records a nested statement only when `pg_stat_statements.track` is `all`.

The header leaves `nested_calls` out when the server cannot say.
`pg_stat_statements` has no `toplevel` column before PostgreSQL 14, and there
one entry holds both kinds of call. The README's caveats name this case, and
count the statements that ran nested.

The planning tools do not read these headers yet. Their SQL loader supplies no
count, so every pattern arrives weighted 1 and a rare statement carries the
weight of a hot one. This is being addressed on the planning side. Until it is,
read a report's cost ranking as a ranking of patterns and not of traffic.

## Schema reconstruction

`schema.sql` is rendered from the catalog metadata that the schema analyzer
already collects, so the default path takes no table locks and needs no
`pg_dump`.

`init` reads the schema and stores it in the session. `finalize` reads it again
when it can connect, and renders `schema.sql` from that newer read, because a
migration during the window adds columns that the statements use. The README's
"Schema read" row says which read `schema.sql` comes from.

Each `collect` records a fingerprint of the schema. When the fingerprint is new
to the session, `collect` reads the whole schema and keeps a copy. The README's
"Schema changes during the window" row counts the changes, and a caveat names
the two snapshots around each one. A statement that ran before a column or a
table was dropped or renamed can name something that `schema.sql` does not
hold. The caveat is how a reader finds that out.

When `finalize` cannot connect, it renders the stored copy that matches the last
snapshot, so `schema.sql` is the schema at the end of the window. A session with
no such copy renders the schema from `init`, and a caveat says so.

The tool does not render the hard parts by hand. It stores the output of
PostgreSQL's own `pg_get_indexdef` and `pg_get_constraintdef` verbatim, so
opclasses, `INCLUDE` columns, partial predicates and foreign-key actions come
back as strings that the server produced. The tool assembles only the
`CREATE TABLE` skeleton.

The renderer takes a dictionary rather than a connection, so it also works
against an archived discovery JSON.

The tool re-parses every statement before it writes the statement. Failures move
out, so `schema.sql` is guaranteed to parse, and the count of what was left out
is reported. Two notes on fidelity:

- The tool emits sequences before tables. A `serial` column's default is
  `nextval('seq'::regclass)`, which cannot resolve otherwise.
- Views come after the tables, and after any view they read. `pg_get_viewdef`
  supplies the body, so only the `CREATE VIEW` header is assembled here.
- `pg_get_constraintdef` is not a fixed point under re-parse. Feed PostgreSQL its
  own output and it re-renders some casts. `pg_dump` behaves the same way.
  Byte-identical catalog text is therefore not achievable. The tests assert
  idempotency instead.

## Manifest format

`manifest.json` says when the capture ran. It holds no findings: everything
about *what* was captured is readable from the files above, and a second copy
here would be a second source that can disagree with them. The `log` block says
how the query log's reads covered the window, which no other file records.

```json
{
  "schema_version": 3,
  "capture_id": "b01d8e74",
  "generated_at": "2026-08-31T14:27:19Z",
  "discovery_version": "2.5.0",
  "window": { "start": "...", "end": "...", "tz": "UTC" },
  "intervals": [{ "start": "...", "end": "...", "calls": 146079 }],
  "intervals_skipped": [],
  "resets_observed": 0,
  "capped": false,
  "pgss": { "max": 5000, "evicted": false },
  "log": {
    "reads": [
      {
        "start": "2026-08-31T09:00:00Z",
        "end": "2026-08-31T09:10:00Z",
        "bounds": "read",
        "source": "log_fdw",
        "sample_rate": 1.0,
        "files_read": 2,
        "files_not_read": 0,
        "records_lost": null
      }
    ],
    "gaps": [{ "start": "...", "end": "2026-08-31T09:00:00Z" }],
    "known_shortfalls": ["gap"]
  }
}
```

`schema_version` is a contract with the tool that reads the file, so it moves
when a field changes meaning, not when this tool changes. A new field does not
move it, because the reader ignores a key that it does not know.

`intervals` carries one entry per measured pair of snapshots, with that
interval's own call count. Nothing else in the bundle records it, and it is
what shows a quiet hour: an interval reporting `"calls": 0` is a gap in the
traffic that the total alone would hide. An interval the tool could not measure,
because the two snapshots are not ordered by the server clock, appears in
`intervals_skipped` with a reason instead.

Every timestamp comes from the database server rather than the host running
cron, so a clock difference between the two cannot shift the window.
`generated_at` is an exception: it is when `finalize` ran. The bounds of a
`log_fdw` read in `log` are the other: they come from the host that ran
`collect`, because the read filtered the log by them.

`capped` is true when any snapshot reached `workload.statement_row_limit`, which
means the tail of the workload is missing from that snapshot.

`pgss.evicted` reports whether PostgreSQL discarded statements **during this
window**, comparing `pg_stat_statements_info.dealloc` at the first and last
snapshot. A server that evicted statements last month and none during the
capture lost nothing from this result, and reports `false`. It is **`null`**
when the server cannot say: `pg_stat_statements_info` arrived in PostgreSQL 14,
so 12 and 13 report unknown rather than a `false` that would claim nothing was
lost. Treat `null` as unknown, not as falsy.

When `pgss.evicted` is `true`, the README's caveats say so too.

### The query log's coverage

`log` says how the query log's reads covered the window. With `capture_log`
off, it holds no read and names `no_log`.

- `reads` holds one entry for each log read whose statements or bounds fall in
  the window, in the order of their start.
  `bounds` is `read` when `start` and `end` are the bounds that the read
  filtered the log to. A `log_fdw` read has them. An exported file has none, so
  its `bounds` is `statements`, and `start` and `end` are its first and last
  statement. A quiet start or end then looks the same as a gap.
- `sample_rate` is the share of the server's transactions that the log holds,
  or `null` when it is not known.
- `files_not_read` counts the log files that a read could not read.
  `records_lost` counts the pgAudit records that were in the log and became no
  statement. It is `null` for a statement log, because its reader keeps no such
  count, and when a stored count is not a number. Treat `null` as unknown, not
  as zero.
- `gaps` are the parts of the window that no read covered. A read that read no
  file covers nothing. `gaps` is `null` when a read's bounds or the window are
  not known.
- `known_shortfalls` names each known reason that the log may not hold every
  statement of the window:

| Code | Reason |
| --- | --- |
| `no_log` | No log read is in the window |
| `no_window` | The capture has one snapshot, so it measures no window |
| `read_unreadable` | `finalize` could not open a stored log read |
| `bounds_unknown` | A read has only its first and last statement as bounds |
| `gap` | Part of the window has no read |
| `sampled` | A read holds a sample of the server's transactions |
| `rate_unknown` | A read records no sample rate. pgAudit records none. A statement log records none when its settings log no whole transactions, or when it is an exported file and `capture_log_sample_rate` is not set |
| `records_lost` | A pgAudit read lost records |
| `files_not_read` | A read could not read a log file |

An empty list is not a guarantee that the log holds every statement. The
server can lose log lines that no reader sees, a log file can rotate away
before a `log_fdw` read, and a statement that runs across a snapshot can fall
into a different interval from its log line.

A `log_fdw` capture names `gap` unless the clock of the host that runs
`collect` is wrong. Each `collect` reads only the `capture_log_seconds` that it
watched, and the window starts at the snapshot that `init` takes, before the
first watch.

## Column statistics

Row counts say how big a table is. They cannot say whether a column can spread
it. A key whose most common value holds 40% of the rows puts 40% of that table
on one shard, however many shards there are, and no row count shows that.

`column_stats.json` carries, per column, `n_distinct`, `null_frac`,
`correlation`, the first ten entries of `most_common_freqs` with the share of
the table the whole list accounts for, and the values behind those ten as
hashes. Read `top_share` first: it is the fraction of rows holding the single
most common value.

    {"table": "public.customer", "column": "c_credit",
     "n_distinct": 2.0, "null_frac": 0.0, "top_share": 0.9012,
     "top_frequencies": [0.9012, 0.0988],
     "top_value_hashes": [
       "565dffb1fb9958b2c8ec527d6843426d9d150c5e15c94fcd1beef656d1f640da",
       "8e25f8c018a678899427604d7aae01363dabc4bafc2299d25132021ddc3b1470"],
     "mcv_coverage": 1.0,
     "first_seen": {"n_distinct": 2.0, "null_frac": 0.0, "top_share": 0.9012}}

A `top_share` of `null` means PostgreSQL kept no list of common values for that
column, which happens when the values are all but unique. That is a good sign
for a shard key rather than missing data.

Every snapshot records this, and the file keeps the first and last reading, so a
column that spreads evenly at the start of a capture and piles onto one value by
the end is visible as a change. `columns_whose_skew_moved` counts how many moved
by more than five percentage points.

**Values only as hashes.** `most_common_vals` and `histogram_bounds` hold
sampled rows from your tables. `histogram_bounds` is never read.
`most_common_vals` is read only for the values whose frequencies are kept, and
each value is replaced by its SHA-256 hash, with no salt, as it is read, so no
value is written to disk. `top_value_hashes` lists the hashes in the order of
`top_frequencies`. An empty list means the column has no common values. `null`
means the values are not given: the column's name suggests a secret, such as
`api_key`, `session_id` or a name with `token`, `password` or `secret` in it,
the column holds binary or date and time values, a value does not read as its
type, or the values do not match their frequencies. The hash is the one that
`distributions.json` uses with `hash_values: true`, so a value can be matched to
its traffic in `burst.csv`.

A hash hides a value that nobody can guess, such as a UUID. It does not hide a
value that is easy to guess, such as a status name or a small number, because
whoever holds the file can hash each candidate and compare. Treat the hashes as
the values.

The values of the columns
you declare are in [`distributions.json`](#value-distributions).

The figures come from the last `ANALYZE`, so they are a sample and an estimate,
and they describe one column at a time rather than a composite key.

PostgreSQL shows a column in `pg_stats` only to a role that may `SELECT` the
column. A role that holds only `pg_monitor`, as the capture guide sets up, sees
only the columns you grant it. When no table in the capture has a row in
`pg_stats`, the README's caveats say so and name the cause: no `ANALYZE` has
run, the analyzed tables hold no rows, the role may not `SELECT` the columns,
or no snapshot could read `pg_stats`. A snapshot that cannot read `pg_stats`
does not replace an earlier reading, and the caveats count those snapshots.

## Value distributions

`column_stats.json` says how skewed a column is, and names the values that
carry the skew only as hashes, which cannot be placed on a shard.
`distributions.json` holds the values themselves, for the columns you declare under
`database.workload.distributions`. The file holds values from your data, and
the bundle README lists each column in it.
[The setup](workload_capture.md#recording-the-common-values-of-chosen-columns)
is in the capture guide.

It comes from PostgreSQL's own statistics: `pg_stats` as the last `ANALYZE`
left it. No table is scanned. Every `collect` reads the declared columns again,
and the bundle carries the latest reading.

```json
{
  "schema_version": 1,
  "source": "pg_stats_mcv",
  "capture_id": "b01d8e74",
  "values_hashed": false,
  "columns_declared": {
    "by_column": ["organization_id"],
    "explicit": ["issues.status"]
  },
  "columns": [
    {
      "table": "public.issues",
      "column": "status",
      "declared": "explicit",
      "n_distinct": 2.0,
      "null_frac": 0.0,
      "mcv": [
        {"value": "open", "frequency": 0.71},
        {"value": "closed", "frequency": 0.29}
      ],
      "mcv_coverage": 1.0,
      "last_analyze": "2026-09-03 08:00:00.412311+00:00",
      "last_autoanalyze": null
    }
  ]
}
```

`schema_version` and `source` are a contract with the tool that reads the file.
`source` is `pg_stats_mcv` because the values are the head of an `ANALYZE`
sample, not a complete count. `values_hashed` says which form `mcv` takes, and
the field name inside each entry says it again: `value_hash` when hashed,
`value` when verbatim. `columns_declared` repeats the declaration as you wrote
it.

Per column:

| Field | Meaning |
| --- | --- |
| `table`, `column` | the column, with the table as `schema.table` |
| `declared` | `by_column` or `explicit`: which part of the declaration matched it |
| `n_distinct`, `null_frac` | as `pg_stats` reports them. A negative `n_distinct` is a fraction of the rows |
| `mcv` | the most common values, most frequent first, each with the fraction of rows that holds it |
| `mcv_coverage` | the fraction of rows the whole list accounts for, or `null` when PostgreSQL kept no list |
| `last_analyze`, `last_autoanalyze` | when the statistics were gathered, so a stale reading says so |

A parent table with children reports its whole-tree row, because that is what a
query against the parent reads. A partition reports its own.

### How values are hashed

With `hash_values: true`, each entry carries `value_hash` in place of `value`,
and `values_hashed` is `true`. The migration team can match a hash to the
values in `burst.csv`, but cannot place a hashed value on a shard.

Each hash is the SHA-256 of a type prefix and a canonical form of the value. It
is unsalted, so the same value always gives the same hash. That is what lets the
hash be matched against the values in `burst.csv`.

| Column type | Hashed text |
| --- | --- |
| `smallint`, `integer`, `bigint`, `oid`, `numeric` | `n:` and the value as a plain decimal: no exponent, no leading zeros, no trailing fractional zeros, and `-0` as `0` |
| `real`, `double precision` | `n:` and the shortest decimal that reads back as the same float, as above. `NaN` and the infinities hash as `n:nan`, `n:inf` and `n:-inf` |
| everything else, arrays included | `s:` and the value as PostgreSQL renders it, in Unicode NFC |

You can check a hash yourself. The hash of the `status` value `open` above is
`b2010a543c7d5770aa2b013869749de21c49d8d125deff18fed45db37235d6c3`:

    printf 's:open' | shasum -a 256

The same property is the limit of the protection. A hash hides a value that
cannot be guessed, like a UUID. It does not hide one that can: whoever holds the
file can hash every status name or every small integer id and compare. Read the
hash of a guessable value as the value itself.

### Columns that are left out

A declared column is left out of the file, and named in the README's caveats,
when:

- it matched no column in the captured schemas, or an `explicit` entry was
  malformed or matched more than one;
- its type is `bytea`, `bit`, `date`, or any time, timestamp or interval type,
  or an array of one, because those have no canonical form here;
- `pg_stats` has no row for it, because the table was never analyzed or the
  capture role may not read the column;
- the read failed, or no `collect` reached the database after you declared it.

`init` stops on a bad entry, a type outside this list, and a column the capture
role cannot read. So in a capture whose columns `init` checked, a column is left
out because its table was never analyzed, or because a read failed.

A value that has no hash for its column's type, such as `NaN` in a `numeric`
column, is left out of the column's list, and the caveats give the count.
`mcv_coverage` then covers the values that remain.

A failed read never replaces an earlier good one, so one bad tick does not erase
the reading.

## Table activity

`table_activity.json` answers four questions the query log cannot.

**Which tables absorbed the writes.** Statements are never parsed, so the query
log cannot attribute a write to a table. These counters can, and write
concentration is what decides whether a shard becomes a hotspot.

**Which indexes actually served the traffic**, and the column at the front of
each. That is evidence of the real access path, arrived at from use rather than
inferred from statement text, so it corroborates or contradicts a shard key
chosen from the workload.

**How big each table and index is**, and how much it grew over the window.
Shard count is decided in bytes, and a row count cannot give them.

**Which interval was the busiest**, because a burst and a steady rate produce
the same window average.

    {"table": "public.order_line3", "rows_inserted": 11826,
     "rows_updated": 13011, "rows_deleted": 0, "index_scans": 2821,
     "sequential_scans": 0, "rows_read_sequentially": 0,
     "total_size_bytes": 1073741824, "table_size_bytes": 644245094,
     "indexes_size_bytes": 429496730,
     "first_seen": {"total_size_bytes": 1069547520,
                    "table_size_bytes": 641728512,
                    "indexes_size_bytes": 427819008},
     "total_size_growth_bytes": 4194304,
     "peak_writes_per_second": 41.2,
     "peak_interval_start": "2026-08-25T03:00:00+00:00"}

    {"table": "public.stock6", "index": "stock6_pkey",
     "leading_column": "s_w_id", "is_unique": true, "is_primary": true,
     "scans": 63522, "rows_read": 127044, "rows_fetched": 63522,
     "size_bytes": 268435456, "first_seen": {"size_bytes": 266338304},
     "size_growth_bytes": 2097152}

`table_size_bytes` is the table alone. `total_size_bytes` adds TOAST and every
index, so it is the figure to size a shard from. `first_seen` holds the same
reading taken at the first snapshot, and the growth field is the difference. A
`null` means not measured, not empty.

Sizes are bytes on disk, so they include bloat, and a partitioned parent reads
`0` because its partitions hold the data. Over a short window a size change can
measure vacuum rather than growth; `rows_inserted - rows_deleted` is the
steadier estimate.

`peak_writes_per_second` is the highest write rate any one interval carried, and
`peak_interval_start` says which.

Every counter is for the measured window, differenced from the snapshots. Every
size is a reading, carried rather than differenced. A counter is `null` when no
snapshot read it, as a table's `index_scans` is when the table has no index. A
`null` is never a zero. The `window` block repeats
the same start, end, duration and interval count that
`manifest.json` carries, so the two files can be read together and a write rate
derived from them.

A table with `sequential_scans` above zero is read without an index, which fans
out to every shard once the table is split.

`indexes_not_scanned_in_window` counts indexes no query used during the capture.
An index whose scans could not be read is not counted.
The name is deliberate: over a short window that number says nothing about
whether an index is dead, only that nothing reached for it while you were
watching. A nightly report can be the sole user of an index and leave it at zero
in an eight-minute capture.

Index definitions are not repeated here. `schema.sql` holds them, and they were
most of the size of the file this replaces.

## Cardinality format

    {
      "version": 1,
      "tables": {
        "public": {
          "users": {
            "rowCount": 4242,
            "columns": { "email": { "NDV": 4000, "NullFrac": 0.25 } }
          },
          "orders": { "rowCount": 99 }
        }
      }
    }

`tables` nests by schema, then table. `rowCount` is PostgreSQL's `reltuples`
estimate (never refreshed by this tool; `finalize` names never-analyzed
tables, which report 0 rows and no columns). `columns` appears only for
columns in an index or a PK/FK/unique constraint; `NDV` is `n_distinct`
decoded (a negative value is a fraction of the rows) and floored at 1, and a
column with an unknown or undecodable count is dropped. Ordinary tables only,
no extra keys.

Both filenames carry identical bytes, because the planning tools open the
`-card` name.

## MySQL bundle

A capture on MySQL writes a different set of files. The sections earlier in
this document describe the PostgreSQL bundle only. The MySQL bundle directory
is named `workload-<id>`, where the id comes from the server and the capture
window.

| File | Holds |
| --- | --- |
| `workload.csv` | One row for each statement and interval |
| `schema.sql` | `SHOW CREATE TABLE` for each base table in scope, after a `USE` for its database. The `AUTO_INCREMENT=` table option, the table's next id, is left out |
| `manifest.json` | When the capture ran, its intervals, and the `performance_schema` settings |
| `coverage.json` | The statements the digest table could not describe, and the statements left out of `workload.csv` |
| `README.md` | The same counts and caveats, for a person |
| `burst.csv` | Only with `capture_log` on: each statement of the slow log with its literal values, its session and its timing |
| `histograms.tsv` | Only with distributions declared: the histogram of each declared column, with its values |

### workload.csv

A CSV file with a header row. Each row is one statement in one interval in
which it ran:

| Column | Holds |
| --- | --- |
| `timestamp` | The end of the interval, in RFC 3339 UTC |
| `schema` | The statement's default database, empty when it had none |
| `query` | The digest text |
| `times_called` | The calls in the interval |
| `total_query_time_us` | The total time of those calls, in microseconds |
| `rows_sent` | The rows the calls returned |
| `rows_examined` | The rows the calls read |

The digest text is MySQL's normalized statement. Each literal is `?`, a list of
values is `(...)`, and a multi-row `INSERT` ends with `/* , ... */`. MySQL also
writes some words differently from the statement: an unqualified column with a
keyword's name, such as `status`, becomes `STATUS`, and `INTERVAL ? DAY` becomes
`INTERVAL ? SQL_TSI_DAY`. A digest text therefore does not always parse as SQL.
The tool writes the text as MySQL gives it, after redaction, and parses
nothing.

Three filters apply, in this order:

1. The statement is a `SELECT`, `INSERT`, `UPDATE`, `DELETE` or `REPLACE`.
2. The digest text does not end with `...`, and is less than 90% of the digest
   length limit in bytes. MySQL does not always mark a cut, so a longer text may
   end in the middle of the statement, and may have lost a table's name.
3. The statement names a table in `schema.sql`. A table named with its database,
   `` `crm` . `leads` ``, counts when that database and table were captured. A
   table named alone counts when it was captured in the statement's default
   database, the `schema` column.

### histograms.tsv

Written only when columns are declared under `mysql.workload.distributions`
and at least one has a histogram. **It holds values**: each bucket of a
histogram holds a value of the column, or the bounds of a range of values.

One line per column, with no header: the column as `schema.table.column`, a
tab, and the `HISTOGRAM` JSON from `information_schema.COLUMN_STATISTICS`,
unchanged. A singleton histogram lists each value with its cumulative
frequency. An equi-height histogram lists ranges, each with its cumulative
frequency and its count of distinct values. A string value is written as
`base64:type254:<base64>`, as MySQL gives it. `coverage.json` names each
column's histogram type, bucket count, sampling rate and last update under
`histograms`, with no value, and lists the declared columns that had no
histogram.

### burst.csv

Written only with `capture_log` on, when a query log window falls inside the
capture and a statement in it names a captured table. **It holds literal
values**: each statement as the slow log recorded it.

| Column | Holds |
| --- | --- |
| `timestamp` | When the statement started, in RFC 3339 UTC |
| `session_id` | `<window>.<run>.<thread id>`. A thread id names one connection only within one run of the server, and no transaction spans two windows |
| `user` | The user that ran it |
| `schema` | Its default database, empty when it had none |
| `query` | The statement text, with its values |
| `query_time` | Its time, in seconds |
| `lock_time` | Its time waiting for locks, in seconds |
| `rows_sent` | The rows it returned |
| `rows_examined` | The rows it read |

A statement is kept when it names a captured table. `BEGIN`, `START
TRANSACTION`, `COMMIT`, `ROLLBACK` and `SET autocommit` are kept where they
open or close a transaction that holds a kept statement, so a reader frames
each transaction per `session_id` from the statement text, and finds no
transaction that is only a `BEGIN` and a `COMMIT`. A statement on another
table inside a kept transaction is left out. A protocol command, such as a
`COM_STMT_PREPARE`, is not a statement and is left out.

### coverage.json

Counts over the intervals that were not skipped:

| Key | Holds |
| --- | --- |
| `intervals`, `skipped_intervals` | The intervals, and those skipped because their two snapshots came from different servers |
| `server_restarts` | The intervals in which the server restarted |
| `digest_calls` | The calls counted in the digest table |
| `overflow_calls` | The calls in the overflow row, after the table filled |
| `digest_lost` | The increase of `Performance_schema_digest_lost` |
| `binary_protocol_executions` | Statements counted under `statement/com/Execute`, which have no digest row |
| `sql_executes` | SQL `EXECUTE` statements, whose digest text names no table |
| `stored_program_statements` | Statements inside stored programs, which have no digest |
| `intervals_without_event_counts` | Intervals in which the three counts above could not be read |
| `excluded` | For each reason a statement was left out of `workload.csv`, the statements and their calls |

## Verifying the format

`tests/integration/test_planner_contract.py` runs the planning tool against a
generated bundle and asserts the counters that the tool itself reports: it read
every record, it parsed every statement, and it lost no statement beyond
template deduplication. The test also compares this tool's cardinality file
against the same figures read independently from the database.

Every other test asserts that the output matches a format documented in this
repository, which cannot catch a misreading by the planning tools. Run the contract
test before you trust a release. It needs the planner binary and a database, and
skips without either:

    PLANNER_BIN=/path/to/planner \
    WORKLOAD_E2E_DSN="host=... dbname=... user=..." \
      pytest tests/integration/test_planner_contract.py

## Related

- [Workload capture](workload_capture.md)
