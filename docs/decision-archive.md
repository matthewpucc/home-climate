# Thermal decisions in PostgreSQL

This supersedes the larger SQLite snapshot proposal in #129. Leave the
1 GiB recorder and v1 restore format unchanged. A raw replay tick describes
pre-dispatch policy. It cannot reproduce every thermal payload or its regime.
Treat the two streams as different evidence, never as two executed commands.

## Opt-in and recovery

1. Preserve an independent, verified recovery point before migration. Inventory
   committed decisions by count and UTC range. Already expired or dropped
   decisions cannot be reconstructed. Verify storage headroom and both trust
   paths before enabling anything. Use the normal versioned integration update.
2. Use the existing [private TLS listener](raw-replay-archive.md). Add
   `"decision_export": true` and `"reclaim_decisions": false` to its enabled
   settings and reload cleanly. The archive peer gains access to private
   thermal data. Never expose this port publicly. No database credentials
   belong on HA. The writer pins decisions against ordinary age expiry before
   cleanup, even if the listener fails to start. Other retention is unchanged.
   The pin persists in SQLite across restarts and config removal.
3. Run the authenticated collector in copy mode. Each verified receipt advances
   an SQLite checkpoint, including during initial migration. Retry until empty.
   Verify counts, timestamps and exact identities against PostgreSQL. For an
   independent second pass set a new, non-secret `decision_rescan_id` string
   (1–64 characters) and reload. It resets the cursor once per new ID.
   Check every batch again. Duplicate keys with differing bytes must halt.
4. Only after verified copy, an independent recovery test and separate review,
   set `"reclaim_decisions": true`, reload and enable retirement at the
   collector. The trusted peer may now authorize removal of old decisions.
   It must recheck each exact record against committed PostgreSQL data before
   acknowledging. The bearer is a trust boundary. The digest detects changed
   bytes and is not independent proof of a database commit. Keep this off if
   that peer is untrusted. The latest 24 hours by event time and pending rows
   stay local. HA lookback, MCP and HA snapshots include only local detail.
   Consult the database reader for older decisions. Check clock accuracy.
5. To pause, disable collector retirement first, disable local reclamation and
   suspend the job. Keep the pin and both stores. Monitor `thermal_storage`
   committed/dropped counts and used pages plus WAL. Before downgrading,
   preserve pending decisions and verify remote recovery. Old releases ignore
   the pin and may expire unexported data. After a restore disable retirement
   and repeat the rescan. Restoring SQLite alone cannot recover retired data.

## Collector contract

The same TLS, private peer and bearer restrictions apply. GET `/v1/decisions`
returns 204 when drained or up to 256 UTF-8 NDJSON lines (4 MiB maximum).
Each array holds version 1, entry, session, exact Python float hex epoch
seconds, regime digest, original payload JSON text and regime JSON text.
Order is event time, entry, session. Use the exact SQLite primary key, with
float8 seconds retained separately from any rounded display timestamp.
Late inserts behind the checkpoint atomically reset it for idempotent replay.

After durable commit and digest readback POST to the path plus `/ack` with
`count` and `sha256` of ASCII `copy`, newline and exact response bytes.
The optional `/v1/decisions/retired` path uses the same protocol with
`retired` replacing `copy`. This independent second pass only offers rows
through the copy checkpoint older than one day. HA rechecks the prefix under
an immediate transaction and retires only its exact keys. Stale receipts fail.
Retry failures on the next bounded run. Never advance past a conflict.

SQLite stays the durable outbox for successfully committed decisions. No
network or PostgreSQL work runs on the control loop. The existing 128-item
queue and disk budget remain finite. Long outages or a full store can drop
new observations before commit. Monitor those counters independently from
successful exports. No receipt can recover events that never committed.
