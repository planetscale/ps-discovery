# Sample output

These files come from a small test database, `app`, with two tables, `app.customers` (200 rows) and `app.orders` (2,000 rows), a view, and an `app` role that ran a few lookups and two explicit transactions five times between the two snapshots. Transactions were logged at a rate of 1 for the window.

The first run, before the logging was turned on:

```console
$ psql -X "host=localhost dbname=app user=discovery" -f neki_capture.sql
wrote neki-snapshot-20261103T154536.153644.jsonl
transactions: not logged. To capture them, see "Capturing transactions" in README.md.
```

The second run, with the most common values:

```console
$ psql -X "host=localhost dbname=app user=discovery" -f neki_capture.sql -v mcv=on
wrote neki-snapshot-20261103T154542.095812.jsonl
wrote neki-mcv-20261103T154542.095812.csv It holds real column values: delete it after the upload.
transactions: logging is on. After the last run, run neki_log.py on the csvlog files, then turn the logging off.
```

Then the log:

```console
$ python neki_log.py postgresql-2026-11-03.csv
left out 31 statements: 17 are in transactions that ran outside the capture window; 14 are in transactions that name none of your tables or views
wrote neki-transactions.csv: 55 statements in 30 transactions, 35 with bind values. It holds values from your queries: review it before you send it, and delete the log files after the upload
```

What to look at:

- The second snapshot's `statements` line holds 12 statements. 10 keep their text with `$n` placeholders. `BEGIN` and `COMMIT` keep their counters, with `"dropped": "kind"` and no text.
- Each snapshot's last line, `"section": "end"`, lists the sections the run attempted and wrote. Here they match, so nothing was refused or cut short.
- `neki-mcv-*.csv` and `neki-transactions.csv` are the two files that hold values: the `customer_id` values and their frequencies, and bind values such as `$1 = '17'`.
