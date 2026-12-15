"""Query workload capture on MySQL: performance_schema statement digests.

The PostgreSQL capture reads pg_stat_statements. Its MySQL counterpart is
performance_schema.events_statements_summary_by_digest, which holds one row
for each normalized statement with cumulative counters. The session store, the
exit codes and the command flow are the same as on PostgreSQL. The probe, the
snapshot, the merge and the bundle are MySQL's own, because the two servers
share no catalog.
"""
