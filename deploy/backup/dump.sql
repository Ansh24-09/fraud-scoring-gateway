-- Dump and fingerprint the same snapshot, so they describe the same rows while the gateway keeps writing.
SET idle_in_transaction_session_timeout = 0;
BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY;
SELECT pg_export_snapshot() AS snapshot \gset
\setenv SNAPSHOT :snapshot
\! pg_dump --snapshot="$SNAPSHOT" --format=custom --file="$WORK/plain.dump" && touch "$WORK/dumped"
\o :tables
\ir fingerprint.sql
\o
COMMIT;
