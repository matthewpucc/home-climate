# Raw replay archive pilot

Disabled unless `/config/home_climate_archive.json` exists and contains
`"enabled": true`. Illustrative keys and private-network addresses (use your own verified local addresses, local paths, and dedicated secrets):

```json
{
  "enabled": false,
  "reclaim_acknowledged": false,
  "bind_ipv4": "192.168.1.20",
  "collector_ipv4": "192.168.1.21",
  "port": 18443,
  "token_file": "/config/.cache/archive-credentials/token",
  "tls_cert": "/config/.cache/archive-credentials/server.crt",
  "tls_key": "/config/.cache/archive-credentials/server.key"
}
```

Use real private addresses, an IP SAN on the certificate and a dedicated
43–128 character random URL-safe bearer token. Keep credentials out of HA
backups (including certificates' private keys), the archive and Git. Reprovision
the private files after an HA restore. No routes are installed on Core's
HTTP listener. No public reverse proxies or tunnels may forward the dedicated
port. Restrict reachability with a firewall as well as the collector's TCP peer
check; never make a shared public proxy the allowed peer. Verify both public
routes with a signed-in client before enabling the job.

Capture records successful *policy evaluations*, including effective settings
and the controller's scoped entity inputs before executor dispatch. This can
include private device/config details; guard the NAS dataset like an HA backup.
The raw spool is separate from the old recorder and backed by bounded disk
and queue guards. If those guards trip, HVAC continues; capture logs the first
fault and exposes missing tick numbers on subsequent records. Base the pilot
window on measured growth; acknowledged rows are retained by default. Once a
real restore/replay and an independent NAS backup are verified, an operator
can set `reclaim_acknowledged` on HA to recycle only rows covered by a validated
durable receipt. This does not touch the historical recorder DB. The
historical SQLite recorder, HA backup hooks, Prometheus config and NAS pruning
are unchanged. Make a verified copy of legacy history independently before
changing those paths. Older deduplicated observations cannot be made into raw
ticks retroactively.

Packets are read by an independently configured collector using a dedicated
connection. Published NAS batches are immutable and acknowledgment verifies
the exact ID range and payload hash. The archive is append-only in this pilot;
retain two years and keep a separate recoverable copy.

For offline replay, install the exact matching revision of this package and
run `python -m house_climate.replay_archive /path/stream/*.ndjson.gz` against a
scratch copy. Include the contiguous lead-in back to a recorded cadence reset;
no arbitrary in-memory checkpoint restoration is implemented. Replay compares
selected pre-dispatch decisions and does not reproduce command delivery or
physical equipment response. Do not enable local purging or decouple HA
backups until an operational restore and representative replay have passed.
