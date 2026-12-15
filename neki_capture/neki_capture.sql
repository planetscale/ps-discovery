-- Collect what a Neki sharding design needs from one PostgreSQL database, version 12 or later. Run it two or more times, at least an hour apart, from one directory:
--
--   psql -X "host=... dbname=app user=neki_capture" -f neki_capture.sql -v mcv=on
--
-- Each run reads catalogs and statistics views only, never a table, and writes neki-snapshot-<time>.jsonl: one JSON object per line, one line per section. A section the server refuses is left out of the file, never written empty, and psql prints the reason. With -v mcv=on the run also writes neki-mcv-<time>.csv, which holds real column values. One run with it is enough.

\set QUIET on
\set ON_ERROR_STOP on
\pset format unaligned
\pset tuples_only on
\pset pager off
SET default_transaction_read_only = on;
SET statement_timeout = '60s';
SET lock_timeout = '5s';
SET search_path = pg_catalog;
SET TimeZone = 'UTC';
SET client_encoding = 'UTF8';
SET standard_conforming_strings = on;

\if :{?mcv}
\else
\set mcv off
\endif

SELECT current_setting('server_version_num')::int >= 120000 AS supported,
       current_setting('server_version_num')::int >= 140000 AS pg14,
       to_char(clock_timestamp(), 'YYYYMMDD"T"HH24MISS.US') AS stamp,
       coalesce(current_setting('log_transaction_sample_rate', true), '0')::float8 > 0
           AS logging,
       (SELECT quote_ident(n.nspname) FROM pg_extension e
        JOIN pg_namespace n ON n.oid = e.extnamespace
        WHERE e.extname = 'pg_stat_statements') AS pgss
\gset

\if :supported
\else
DO $$ BEGIN RAISE EXCEPTION 'this script needs PostgreSQL 12 or later'; END $$;
\endif
\if :{?pgss}
\else
DO $$ BEGIN RAISE EXCEPTION 'pg_stat_statements is not installed in this database'
    USING HINT = 'Run CREATE EXTENSION pg_stat_statements as a superuser or the '
                 'provider''s admin role. It also has to be in shared_preload_libraries.';
END $$;
\endif

-- Reading it here stops the run before any file is written when the role cannot read pg_stat_statements.
SELECT count(*) FILTER (WHERE query = '<insufficient privilege>') AS hidden,
       count(*) FILTER (WHERE query = '<insufficient privilege>') > 0 AS any_hidden
FROM :pgss.pg_stat_statements
WHERE dbid = (SELECT oid FROM pg_database WHERE datname = current_database())
\gset

\set ON_ERROR_STOP off
\set attempted ''
\set written ''
\set refused ''
\set snapshot neki-snapshot- :stamp .jsonl
\o :snapshot

SELECT jsonb_build_object('section', 'server', 'rows', jsonb_build_array(jsonb_build_object(
    'captured_at', clock_timestamp(),
    'database', current_database(),
    'database_oid', (SELECT oid FROM pg_database WHERE datname = current_database()),
    'version', version(),
    'server_version_num', current_setting('server_version_num')::int,
    'database_size_bytes', pg_database_size(current_database()),
    'pgss_max', current_setting('pg_stat_statements.max', true),
    'log_destination', current_setting('log_destination'),
    'log_transaction_sample_rate', current_setting('log_transaction_sample_rate'))));
\set attempted :attempted,server \if :ERROR \set refused :refused,server \else \set written :written,server \endif

-- Statement text is kept only for SELECT, INSERT, UPDATE, DELETE and MERGE, which pg_stat_statements stores with every constant replaced by $n, and for the query of a DECLARE ... CURSOR, which it normalizes from PostgreSQL 16 and stores verbatim before. Comments are stripped first. When a comment marker is inside a quoted string or identifier, stripping would join text across the quotes, so the text is dropped as literal. A quoted string, a $$-quoted string or a bare number left in the text is masked: it becomes $n, numbered after the highest $n in the text, and the row's masked field counts the masked ones as literal and number. An integer that is a whole ORDER BY or GROUP BY item stays as written: it is a column position, or in a window's or an aggregate's ORDER BY a constant written in the query. So does an integer in a type's modifiers, as in numeric(19,4). The text is dropped as literal when a quote or a $ is left that no rule reads, such as a backslash in a quoted string or a tagged dollar quote. Masking runs on the statements with the most execution time first, up to 1,000,000 characters of text. Past that, a text with a quote, or a $ that starts no parameter, is dropped as literal, and one with a bare number as number. Every other statement keeps its counters and the reason its text was dropped. The capture role's own statements are left out.
SELECT jsonb_build_object('section', 'statements', 'rows', coalesce(jsonb_agg(q.r
    ORDER BY q.r->>'queryid', q.r->>'userid', q.r->>'toplevel'), '[]'))
FROM (
    SELECT to_jsonb(f.s) - 'query' || jsonb_build_object(
               'queryid', (f.s).queryid::text, 'kind', f.kind, 'dropped', fin.reason,
               'query', CASE WHEN fin.reason IS NULL THEN btrim(coalesce(m.text, f.text)) END)
           || CASE WHEN fin.reason IS NULL AND m.literals + m.numbers > 0
                   THEN jsonb_build_object('masked', jsonb_build_object(
                            'literal', m.literals, 'number', m.numbers))
                   ELSE '{}' END AS r
    FROM (
        SELECT s, k.kind, t.text, d.reason,
               d.reason IN ('literal', 'number') AND NOT b.fused
                   AND sum(length(t.text)) FILTER (WHERE d.reason IN ('literal', 'number'))
                       OVER (ORDER BY coalesce(to_jsonb(s)->>'total_exec_time',
                                               to_jsonb(s)->>'total_time')::float8 DESC,
                                      s.queryid) <= 1000000 AS masking
        FROM :pgss.pg_stat_statements s
        -- fused: a comment marker is inside a quoted string or identifier, so stripping comments joins text across quotes. The quote-aware strip keeps each quoted item whole; when it differs from the plain strip, the text is dropped as literal.
        CROSS JOIN LATERAL (SELECT regexp_replace(
            regexp_replace(s.query, '/\*.*?\*/', ' ', 'g'), '--[^\n]*', '', 'g') AS bare,
            regexp_replace(s.query, '("(?:[^"]|"")*"|[Ee]''(?:[^''\\]|''''|\\.)*''|''(?:[^'']|'''')*''|\$\$(?:[^$]|\$(?!\$))*\$\$)|/\*(?:[^*]|\*+[^*/])*\*+/|--[^\n]*', '\1', 'g')
                <> regexp_replace(regexp_replace(s.query, '/\*(?:[^*]|\*+[^*/])*\*+/', '', 'g'),
                                  '--[^\n]*', '', 'g') AS fused) b
        CROSS JOIN LATERAL (SELECT lower(substring(b.bare FROM '^[\s(]*([A-Za-z]+)')) AS kind) k
        CROSS JOIN LATERAL (SELECT CASE WHEN k.kind = 'declare' THEN substring(b.bare FROM
            '(?i)^\s*declare\s+(?:"(?:[^"]|"")+"|\w+)\s+(?:(?:binary|asensitive|insensitive|sensitive|no|scroll)\s+)*cursor\s+(?:(?:with|without)\s+hold\s+)?for\s+(.*)$')
            ELSE b.bare END AS text) t
        CROSS JOIN LATERAL (SELECT CASE
            WHEN s.query = '<insufficient privilege>' THEN 'hidden'
            WHEN k.kind IS NULL
              OR k.kind NOT IN ('select', 'insert', 'update', 'delete', 'with', 'merge', 'declare')
              OR t.text IS NULL
                THEN 'kind'
            WHEN b.fused OR t.text ~ '''|\$($|[^0-9])' THEN 'literal'
            WHEN t.text ~ '(^|[^\w$"])\.?[0-9]' THEN 'number'
            END AS reason) d
        WHERE s.dbid = (SELECT oid FROM pg_database WHERE datname = current_database())
          AND s.userid <> current_user::regrole::oid
    ) f
    -- Splits the text into tokens: a quoted identifier, a string, a parameter, a word, a number, a run of spaces or punctuation, or one other character. Every character is in one token, so a quote or a $ that starts no token is a token of its own, and makes the text unsafe.
    CROSS JOIN LATERAL (
        WITH tok AS (
            SELECT x.i, x.m[1] AS tok,
                   CASE WHEN x.m[1] ~ '^([EeBbXxNn]|[Uu]&)?''.*''$' OR x.m[1] ~ '^\$\$'
                            THEN 'literal'
                        WHEN x.m[1] ~ '^\.?[0-9]' THEN 'number'
                        WHEN x.m[1] ~ '^\$[0-9]' THEN 'param'
                        WHEN x.m[1] IN ('''', '"', '$') THEN 'stray'
                        WHEN x.m[1] ~ '^\s+$' THEN 'space'
                        ELSE 'word' END AS class
            FROM regexp_matches(CASE WHEN f.masking THEN f.text END,
                '("(?:[^"]|"")*"|[Ee]''(?:[^''\\]|''''|\\.)*''|[Uu]&''(?:[^'']|'''')*''|(?:[BbXxNn])?''(?:[^''\\]|'''')*''|\$\$(?:[^$]|\$(?!\$))*\$\$|\$[0-9]+|[[:alpha:]_][\w$]*|[0-9]\w*(?:\.\w*)?(?:(?<=[eE])[+-]\w+)?|\.[0-9]\w*(?:(?<=[eE])[+-]\w+)?|\s+|[(),]|[^\w\s"''$(),.]+|.)',
                'g') WITH ORDINALITY AS x(m, i)
        ), sig AS (
            SELECT tok.i, tok.tok, tok.class, lower(tok.tok) AS w,
                   lag(lower(tok.tok)) OVER o AS prev, lead(lower(tok.tok)) OVER o AS next,
                   sum((tok.tok = '(')::int) OVER o - sum((tok.tok = ')')::int) OVER o
                       + (tok.tok = ')')::int AS depth
            FROM tok WHERE tok.class <> 'space'
            WINDOW o AS (ORDER BY tok.i)
        ), ctx AS (
            -- listed: the latest marker at this depth is ORDER BY or GROUP BY. modifier: the parenthesis this token is in follows a type name. Each marker carries its flag as i * 2 + flag, so the running maximum's remainder is the latest marker's flag, and no join is needed.
            SELECT sig.*,
                   max(sig.i * 2 + coalesce(sig.w = 'by' AND sig.prev IN ('order', 'group'),
                                            false)::int)
                       FILTER (WHERE sig.tok = '(' OR sig.w IN ('by', 'select', 'from',
                           'where', 'having', 'window', 'limit', 'offset', 'fetch', 'for',
                           'union', 'intersect', 'except', 'returning', 'values', 'set', 'on',
                           'using', 'into', 'with', 'rows', 'range', 'groups', 'over'))
                       OVER (PARTITION BY sig.depth ORDER BY sig.i
                             ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING) % 2 = 1 AS listed,
                   max(sig.i * 2 + coalesce(sig.prev IN ('numeric', 'decimal', 'dec', 'varchar',
                           'char', 'character', 'varying', 'bpchar', 'nchar', 'bit', 'varbit',
                           'time', 'timetz', 'timestamp', 'timestamptz', 'interval', 'float'),
                                            false)::int)
                       FILTER (WHERE sig.tok = '(')
                       OVER (PARTITION BY sig.depth ORDER BY sig.i) % 2 = 1 AS modifier
            FROM sig
        ), kept AS (
            SELECT ctx.i FROM ctx
            WHERE ctx.class = 'number' AND ctx.tok ~ '^[0-9]+$'
              AND ((ctx.listed AND ctx.prev IN ('by', ',')
                    AND (ctx.next IS NULL OR ctx.next IN (',', ')', ';') OR ctx.next ~ '^[a-z_]'))
                OR ctx.modifier)
        ), marked AS (
            SELECT tok.*, lag(tok.tok) OVER (ORDER BY tok.i) AS before,
                   tok.class IN ('literal', 'number') AND kept.i IS NULL AS mask
            FROM tok LEFT JOIN kept ON kept.i = tok.i
        ), numbered AS (
            SELECT marked.*, count(*) FILTER (WHERE marked.mask) OVER (ORDER BY marked.i) AS n,
                   (SELECT coalesce(max(substr(p.tok, 2)::numeric), 0) FROM tok p
                    WHERE p.class = 'param') AS base
            FROM marked
        )
        SELECT coalesce(bool_or(class = 'stray'), false) AS unsafe,
               count(*) FILTER (WHERE mask AND class = 'literal') AS literals,
               count(*) FILTER (WHERE mask AND class = 'number') AS numbers,
               string_agg(CASE WHEN mask
                               THEN CASE WHEN before ~ '[\w$]$' THEN ' ' ELSE '' END
                                    || '$' || (base + n)
                               ELSE tok END, '' ORDER BY i) AS text
        FROM numbered
    ) m
    CROSS JOIN LATERAL (SELECT CASE WHEN NOT f.masking THEN f.reason
                                    WHEN m.unsafe THEN 'literal' END AS reason) fin
) q;
\set attempted :attempted,statements \if :ERROR \set refused :refused,statements \else \set written :written,statements \endif

\if :pg14
SELECT jsonb_build_object('section', 'pgss_info', 'rows', jsonb_agg(i))
FROM :pgss.pg_stat_statements_info i;
\set attempted :attempted,pgss_info \if :ERROR \set refused :refused,pgss_info \else \set written :written,pgss_info \endif
\endif

SELECT jsonb_build_object('section', 'table_activity', 'rows', coalesce(jsonb_agg(q
    ORDER BY q.schema_name, q.table_name), '[]'))
FROM (
    SELECT s.schemaname AS schema_name, s.relname AS table_name,
           s.seq_scan, s.seq_tup_read, s.idx_scan,
           s.n_tup_ins, s.n_tup_upd, s.n_tup_del,
           pg_total_relation_size(s.relid) AS total_size_bytes,
           pg_relation_size(s.relid) AS table_size_bytes,
           pg_indexes_size(s.relid) AS indexes_size_bytes
    FROM pg_stat_user_tables s
) q;
\set attempted :attempted,table_activity \if :ERROR \set refused :refused,table_activity \else \set written :written,table_activity \endif

SELECT jsonb_build_object('section', 'index_activity', 'rows', coalesce(jsonb_agg(q
    ORDER BY q.schema_name, q.table_name, q.index_name), '[]'))
FROM (
    SELECT s.schemaname AS schema_name, s.relname AS table_name,
           s.indexrelname AS index_name, s.idx_scan AS scans,
           a.attname AS leading_column,
           x.indisunique AS is_unique, x.indisprimary AS is_primary
    FROM pg_stat_user_indexes s
    JOIN pg_index x ON x.indexrelid = s.indexrelid
    LEFT JOIN pg_attribute a
           ON a.attrelid = s.relid AND a.attnum = x.indkey[0] AND x.indkey[0] <> 0
) q;
\set attempted :attempted,index_activity \if :ERROR \set refused :refused,index_activity \else \set written :written,index_activity \endif

-- PostgreSQL reserves the pg_ prefix for its own schemas. Before 14, a table never analyzed or vacuumed reads reltuples = 0, so its row count is written as -1, unknown.
SELECT jsonb_build_object('section', 'tables', 'rows', coalesce(jsonb_agg(q
    ORDER BY q.schema_name, q.table_name), '[]'))
FROM (
    SELECT n.nspname AS schema_name, c.relname AS table_name, c.oid AS table_oid,
           c.relkind AS table_type, c.relpersistence AS persistence,
           CASE WHEN c.reltuples = 0
                 AND current_setting('server_version_num')::int < 140000
                 AND pg_stat_get_last_analyze_time(c.oid) IS NULL
                 AND pg_stat_get_last_autoanalyze_time(c.oid) IS NULL
                 AND pg_stat_get_last_vacuum_time(c.oid) IS NULL
                 AND pg_stat_get_last_autovacuum_time(c.oid) IS NULL
                THEN -1 ELSE c.reltuples::bigint END AS estimated_rows,
           pg_stat_get_last_analyze_time(c.oid) AS last_analyze,
           pg_stat_get_last_autoanalyze_time(c.oid) AS last_autoanalyze,
           pg_relation_size(c.oid) AS table_size_bytes,
           pg_total_relation_size(c.oid) AS total_size_bytes,
           CASE WHEN c.relkind = 'p' THEN pg_get_partkeydef(c.oid) END AS partition_key
    FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
    WHERE c.relkind IN ('r', 'p')
      AND n.nspname <> 'information_schema' AND n.nspname !~ '^pg_'
) q;
\set attempted :attempted,tables \if :ERROR \set refused :refused,tables \else \set written :written,tables \endif

SELECT jsonb_build_object('section', 'columns', 'rows', coalesce(jsonb_agg(q
    ORDER BY q.table_oid, q.column_number), '[]'))
FROM (
    SELECT a.attrelid AS table_oid, a.attname AS column_name,
           a.attnum AS column_number,
           format_type(a.atttypid, a.atttypmod) AS data_type,
           a.attnotnull AS not_null, a.attidentity::text AS identity_kind,
           (SELECT d.objid::regclass::text
            FROM pg_depend d
            JOIN pg_class s ON s.oid = d.objid AND s.relkind = 'S'
            WHERE d.classid = 'pg_class'::regclass
              AND d.refclassid = 'pg_class'::regclass
              AND d.refobjid = a.attrelid AND d.refobjsubid = a.attnum
              AND d.deptype IN ('a', 'i')
            ORDER BY 1 LIMIT 1) AS owned_sequence
    FROM pg_attribute a
    JOIN pg_class c ON c.oid = a.attrelid
    JOIN pg_namespace n ON n.oid = c.relnamespace
    WHERE c.relkind IN ('r', 'p', 'v', 'm') AND a.attnum > 0 AND NOT a.attisdropped
      AND n.nspname <> 'information_schema' AND n.nspname !~ '^pg_'
) q;
\set attempted :attempted,columns \if :ERROR \set refused :refused,columns \else \set written :written,columns \endif

-- pg_stats shows a column only to a role that may SELECT it. No most_common_vals or histogram_bounds: those are values from the rows.
SELECT jsonb_build_object('section', 'column_stats', 'rows', coalesce(jsonb_agg(q
    ORDER BY q.schema_name, q.table_name, q.attname, q.inherited), '[]'))
FROM (
    SELECT s.schemaname AS schema_name, s.tablename AS table_name, s.attname,
           s.inherited, s.n_distinct, s.null_frac, s.correlation
    FROM pg_stats s
    WHERE s.schemaname <> 'information_schema' AND s.schemaname !~ '^pg_'
) q;
\set attempted :attempted,column_stats \if :ERROR \set refused :refused,column_stats \else \set written :written,column_stats \endif

SELECT jsonb_build_object('section', 'indexes', 'rows', coalesce(jsonb_agg(q
    ORDER BY q.schema_name, q.table_name, q.index_name), '[]'))
FROM (
    SELECT n.nspname AS schema_name, t.relname AS table_name, t.oid AS table_oid,
           t.relkind AS table_type,
           i.relname AS index_name, pg_get_indexdef(i.oid) AS index_definition,
           x.indisprimary AS is_primary, x.indisunique AS is_unique,
           EXISTS (SELECT 1 FROM pg_constraint k
                   WHERE k.conindid = i.oid AND k.contype IN ('p', 'u', 'x'))
               AS backs_constraint,
           EXISTS (SELECT 1 FROM pg_inherits h WHERE h.inhrelid = i.oid)
               AS partition_of_parent_index
    FROM pg_index x
    JOIN pg_class i ON i.oid = x.indexrelid
    JOIN pg_class t ON t.oid = x.indrelid
    JOIN pg_namespace n ON n.oid = i.relnamespace
    WHERE n.nspname <> 'information_schema' AND n.nspname !~ '^pg_'
) q;
\set attempted :attempted,indexes \if :ERROR \set refused :refused,indexes \else \set written :written,indexes \endif

SELECT jsonb_build_object('section', 'constraints', 'rows', coalesce(jsonb_agg(q
    ORDER BY q.schema_name, q.table_name, q.constraint_name), '[]'))
FROM (
    SELECT n.nspname AS schema_name, c.relname AS table_name, c.oid AS table_oid,
           con.conname AS constraint_name, con.contype::text AS constraint_type,
           con.conkey AS constrained_columns,
           fn.nspname AS foreign_schema, fc.relname AS foreign_table,
           con.confkey AS foreign_columns,
           con.confupdtype::text AS foreign_update_action,
           con.confdeltype::text AS foreign_delete_action,
           con.confmatchtype::text AS foreign_match_type,
           con.condeferrable AS is_deferrable, con.condeferred AS is_deferred,
           con.convalidated AS is_validated,
           pg_get_constraintdef(con.oid) AS constraint_definition,
           con.conparentid <> 0 AS inherited
    FROM pg_constraint con
    JOIN pg_class c ON c.oid = con.conrelid
    JOIN pg_namespace n ON n.oid = c.relnamespace
    LEFT JOIN pg_class fc ON fc.oid = con.confrelid
    LEFT JOIN pg_namespace fn ON fn.oid = fc.relnamespace
    WHERE n.nspname <> 'information_schema' AND n.nspname !~ '^pg_'
) q;
\set attempted :attempted,constraints \if :ERROR \set refused :refused,constraints \else \set written :written,constraints \endif

SELECT jsonb_build_object('section', 'partitions', 'rows', coalesce(jsonb_agg(q
    ORDER BY q.parent_schema, q.parent_table, q.partition_schema, q.partition_name),
    '[]'))
FROM (
    SELECT pn.nspname AS parent_schema, p.relname AS parent_table,
           n.nspname AS partition_schema, c.relname AS partition_name,
           pg_relation_size(c.oid) AS partition_size_bytes,
           pg_get_expr(c.relpartbound, c.oid) AS partition_bound
    FROM pg_inherits i
    JOIN pg_class p ON p.oid = i.inhparent AND p.relkind = 'p'
    JOIN pg_namespace pn ON pn.oid = p.relnamespace
    JOIN pg_class c ON c.oid = i.inhrelid AND c.relispartition
    JOIN pg_namespace n ON n.oid = c.relnamespace
    WHERE n.nspname <> 'information_schema' AND n.nspname !~ '^pg_'
) q;
\set attempted :attempted,partitions \if :ERROR \set refused :refused,partitions \else \set written :written,partitions \endif

SELECT jsonb_build_object('section', 'views', 'rows', coalesce(jsonb_agg(q
    ORDER BY q.schema_name, q.view_name), '[]'))
FROM (
    SELECT n.nspname AS schema_name, c.relname AS view_name, c.oid AS view_oid,
           c.relkind::text AS view_type, pg_get_viewdef(c.oid) AS view_definition,
           ARRAY(SELECT DISTINCT d.refobjid FROM pg_rewrite r
                 JOIN pg_depend d ON d.classid = 'pg_rewrite'::regclass
                  AND d.objid = r.oid AND d.refclassid = 'pg_class'::regclass
                 WHERE r.ev_class = c.oid AND d.refobjid <> c.oid
                 ORDER BY 1) AS depends_on,
           EXISTS (SELECT 1 FROM pg_depend d
                   WHERE d.classid = 'pg_class'::regclass AND d.objid = c.oid
                     AND d.deptype = 'e') AS from_extension
    FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
    WHERE c.relkind IN ('v', 'm')
      AND n.nspname <> 'information_schema' AND n.nspname !~ '^pg_'
) q;
\set attempted :attempted,views \if :ERROR \set refused :refused,views \else \set written :written,views \endif

SELECT jsonb_build_object('section', 'extensions', 'rows', coalesce(jsonb_agg(q
    ORDER BY q.extname), '[]'))
FROM (
    SELECT e.extname, n.nspname AS schema_name, e.extversion,
           e.extconfig AS config_tables
    FROM pg_extension e JOIN pg_namespace n ON n.oid = e.extnamespace
) q;
\set attempted :attempted,extensions \if :ERROR \set refused :refused,extensions \else \set written :written,extensions \endif

SELECT jsonb_build_object('section', 'enums', 'rows', coalesce(jsonb_agg(q
    ORDER BY q.schema_name, q.type_name), '[]'))
FROM (
    SELECT n.nspname AS schema_name, t.typname AS type_name,
           array_agg(e.enumlabel ORDER BY e.enumsortorder) AS enum_values
    FROM pg_type t
    JOIN pg_namespace n ON n.oid = t.typnamespace
    JOIN pg_enum e ON e.enumtypid = t.oid
    WHERE n.nspname <> 'information_schema' AND n.nspname !~ '^pg_'
    GROUP BY 1, 2
) q;
\set attempted :attempted,enums \if :ERROR \set refused :refused,enums \else \set written :written,enums \endif

-- The last line names every section attempted and every one written, so a snapshot without it was cut short, and a section attempted but not written was refused.
SELECT jsonb_build_object('section', 'end', 'rows', jsonb_build_array(jsonb_build_object(
    'attempted', string_to_array(ltrim(:'attempted', ','), ','),
    'written', string_to_array(ltrim(:'written', ','), ','))));
\o
SELECT replace(ltrim(:'refused', ','), ',', ', ') AS refused_list, :'refused' <> '' AS any_refused \gset
\echo wrote :snapshot
\if :any_refused
\echo 'warning: the server refused' :refused_list '- see the errors above'
\endif
\if :any_hidden
\echo 'warning:' :hidden 'statements hide their text from this role; grant it pg_read_all_stats'
\endif

\if :mcv
\set mcvfile neki-mcv- :stamp .csv
\o :mcvfile
COPY (
SELECT s.schemaname,
       s.tablename,
       s.attname,
       s.inherited,
       format_type(a.atttypid, a.atttypmod) AS format_type,
       s.n_distinct,
       s.null_frac,
       m.val  AS mcv_value,
       m.freq AS mcv_freq
FROM pg_stats s
JOIN pg_namespace n ON n.nspname = s.schemaname
JOIN pg_class c ON c.relnamespace = n.oid AND c.relname = s.tablename
JOIN pg_attribute a ON a.attrelid = c.oid AND a.attname = s.attname
LEFT JOIN LATERAL (
    SELECT u.val, u.freq
    FROM unnest(s.most_common_vals::text::text[], s.most_common_freqs) AS u(val, freq)
    WHERE length(u.val) <= 64
) m ON true
WHERE s.schemaname NOT IN ('pg_catalog', 'information_schema')
  AND s.attname !~* '(token|password|secret)'
  AND s.attname !~* '(^|_)(api|secret|access|private|auth|session|encryption)_key$'
  AND s.attname !~* '(^|_)(session|auth|cookie|csrf|refresh)_id$'
  AND s.attname ~* '(^|_)(id|uuid|guid|key)$'
  AND (a.atttypid IN ('int2'::regtype, 'int4'::regtype, 'int8'::regtype, 'uuid'::regtype)
       OR (a.atttypid IN ('varchar'::regtype, 'bpchar'::regtype)
           AND a.atttypmod > 4 AND a.atttypmod - 4 <= 40)
       OR (a.atttypid IN ('text'::regtype, 'varchar'::regtype)
           AND s.attname ~* '(^|_)(id|uuid|guid)$'))
ORDER BY s.schemaname, s.tablename, s.attname, s.inherited, m.freq DESC NULLS LAST,
         m.val
) TO STDOUT WITH (FORMAT csv, HEADER);
\o
\echo wrote :mcvfile 'It holds real column values: delete it after the upload.'
\endif

\if :logging
\echo 'transactions: logging is on. After the last run, run neki_log.py on the csvlog files, then turn the logging off.'
\else
\echo 'transactions: not logged. To capture them, see "Capturing transactions" in README.md.'
\endif
