# Thermal history backup snapshots

This changes diagnostic-history persistence only. It does not alter room settings,
safety thresholds, controller decisions, equipment commands, or normal live
recording. It requires no Core or Supervisor changes. It prevents Home Climate's
writer from remaining frozen when another integration fails backup preparation;
it cannot repair that other integration's failure or guarantee overall backup
success.

## Authority and lifecycle

- Working SQLite database and WAL: `.cache/house_climate_thermal.sqlite` and
  sidecars, excluded from stock HA configuration archives.
- Backup authority: `.storage/house_climate_thermal.v2.snapshot`, a closed immutable
  envelope containing a compact compressed SQLite database.
- Initial setup/migration creates and verifies a snapshot before switching away
  from the legacy database. Normal restart validates and retains the working DB.
- Each stock pre-backup hook refreshes the snapshot through SQLite online backup
  on a separate read connection, while the writer continues to commit. There is
  no periodic full-database rewrite, writer pause, persistent backup latch, or
  post-hook dependency. The post hook is deliberately a no-op.
- Snapshot publication is serialized across runtime reloads. A cancelled caller
  can leave its bounded executor work running until completion, but cannot leave
  a writer fence behind. Shutdown requests cancellation through a thread event.
- Snapshot work has a 120-second cooperative deadline (SQLite progress callbacks,
  streaming checks); OS filesystem calls such as fsync can exceed it. Lock/startup
  waits are separately bounded at 60 seconds. A failed refresh leaves prior working history intact. HA can continue
  the backup with a persistent warning and potentially stale or absent history.
- For an already migrated valid working DB, failure to refresh on ordinary
  restart does not stop recording. First migration/restore failures do not fall
  through to creating empty history.

## Why the fixed envelope is necessary

Stock securetar ultimately calls `tarfile.add`, which stats a path before opening
it. Atomic rename alone is insufficient for variable-size files: replacing a
smaller file with a larger database at this boundary silently truncates the
archive; replacing a larger file with a smaller one can fail the archive.

Every v2 envelope has exactly **4,297,064,448 bytes** (4 GiB + 2 MiB).
This includes the 4096-byte header and room for worst-case zlib expansion.
The header contains version, codec, payload lengths, generation, capture time,
last decision timestamp, and SHA-256 digests. Publication writes a new excluded
staging file, fsyncs, then atomically renames it. Readers get a complete old or
complete new inode with the same length. No published inode is modified in place.
SQLite integrity, schema and required tables are checked. Restore validates
lengths, decompression bounds, both digests and SQLite integrity before installing
its working database without overwriting an existing file/sidecar.

The uncompressed compact database is bounded at the **4 GiB** history
budget, not a smaller silently imposed retention limit. Compression overflow or
budget violation rejects refresh; it never drops retained records to fit. The
existing raw/rollup/episode retention policy is unchanged. Capacity must never be
changed in place; a future format needs a different pathname/version and explicit
migration rules.

## Disk and performance tradeoff

Zero padding is sparse on initial publication and compresses well in an archive.
**Stock restore does not preserve that sparseness.**
Allow for these separate phases in addition to existing files, backup archives,
other HA data and concurrent growth.

- Publication checks for three times the source SQLite page allocation plus
  256 MiB free (clone, VACUUM temporary database and rollback journal). At
  4 GiB allocated this is 12.25 GiB free. The subsequent compression stage
  keeps the compact clone and writes one new envelope. Existing snapshots
  stay in place until atomic replacement of v2. Reusable pages can make the
  source allocation larger than the live budget.
- Supervisor can materialize both an extracted and a copied configuration.
  With both snapshot versions present this can exceed 10 GiB just for the
  envelopes. Import additionally checks for declared raw size plus 256 MiB
  (up to 4.25 GiB). Allow more if staging overlaps.
- Compression and decompression stream in bounded 1 MiB chunks. Even a small
  payload costs a full logical member scan for stock tar. Larger histories
  can increase startup, archive and recovery times. Verify a successful backup
  and isolated restore on representative hardware. The cooperative deadline
  does not guarantee that a full-size history can be processed in time.

These checks cannot reserve space
against another process and cannot prevent stock Supervisor running out of space
before this integration starts. No-space errors preserve prior artifacts and do
not silently initialize empty history. A failed directory fsync after atomic
replace can mean a new valid snapshot exists but durability is unconfirmed; it is
reported as a failure, not successful publication.

## Restore and migration rules

A surviving working database wins. If absent, restore v2 first. Only if
v2 is absent, accept the original `.storage/house_climate_thermal.snapshot`
(HCTHSNP1, 1 GiB + 1 MiB envelope, 1 GiB raw limit). A corrupt v2 fails closed
even if v1 survives. A v1 restore publishes v2 on the next successful backup
refresh or ordinary restart. The old artifact remains untouched and can be
stale. Older readers cannot restore v2 and may instead load stale v1 or start
empty after cache loss. Before downgrading preserve current history offline
and verify a compatible pre-upgrade recovery point. Older writers can also
stall or reject snapshots above their 1 GiB budget.

Archive behavior previously verified against stock Core 2026.11.1 and Supervisor 2026.11.0:

- Both configuration archive filters exclude direct `.cache/*` children and keep
  the `.storage` snapshot. Staging directories under cache are excluded as well.
- Supervisor full Home Assistant restore clears the configuration tree before
  copying archive data. With `exclude_database`, it preserves only the recorder
  names `home-assistant_v?.db` / `-wal`, not Home Climate's cache. Legacy v1 archive
  layout follows the same clearing path. A partial restore that does not include
  Home Assistant configuration naturally does not restore this history either.
- Core's own restore similarly clears configuration except explicitly retained
  backup/recorder files. Therefore a true supported configuration restore has no
  working cache: the validated archived snapshot is imported. A newer pre-restore
  cache cannot override it.
- Ordinary restart retains the validated working cache, including records newer
  than the last archived snapshot. There is no routine shutdown data loss.
- Manual file overlays that retain `.cache`, selective third-party restores,
  copying an envelope alone, and cache-cleaner deletion are **not** a supported
  restore protocol. There is no claim to detect intentional restoration of an
  identical old snapshot beside a newer surviving working DB. Explicit recovery
  must preserve/move the working DB and sidecars first; never manipulate them
  while HA is writing.
- Upgrade/migration requires the old history writer to have stopped cleanly. Do
  not proceed with in-place migration after a reported `shutdown_timeout`; resolve
  that failed unload first (a clean Core stop is the safe operational boundary).
- Legacy `.storage/house_climate_thermal.sqlite` is captured with SQLite online
  backup, including committed WAL. Only after validated snapshot and working copy
  exist are its closed files moved into excluded cache rollback evidence named
  `house_climate_thermal.legacy*`. Failures preserve originals. A crash between
  these moves still leaves a validated snapshot/working copy as authority.
- Downgrading to an older Home Climate version requires an explicit offline
  migration back to the legacy path. Simply installing an older version would
  not discover the new cache/envelope. Rollback files are historical evidence,
  not automatically a current database. The migration rollback copy is retained
  indefinitely in excluded cache, not counted as active history retention; its
  extra disk use requires explicit offline cleanup after rollback is no longer
  needed. Never replace newer history with them
  without reviewing the intended recovery point.

Snapshot recovery point is the online capture associated with a successful pre
hook. It is not a promise of a strict five-minute RPO. Diagnostics expose capture
metadata, age, progress and errors. Repeated failed refreshes can leave an older
last-good snapshot, and the rest of the HA backup can still succeed. Check the persistent
warning and snapshot generation before relying on it. Loss is limited to diagnostic evidence newer than
whichever backup is actually restored; controls/settings remain separate.

## Reproduction and tests

Use the repository's Python 3.14 HA environment:

```sh
python -m unittest tests.test_thermal_snapshot -v
python -m unittest tests_homeassistant.test_thermal_storage tests_homeassistant.test_backup_manager_lifecycle -v
python -m unittest discover -s tests -q
python -m unittest discover -s tests_homeassistant -q
python scripts/package_hacs.py
```

Tests include actual stock HA failed-peer pre-hook aggregation without a post,
continued writes and retry, cancelled refresh, reload, WAL migration, failed
migration/refresh, corrupt restore, ordinary restart, real securetar stat/open
replacement and stock archive exclusion/restore clearing with a newer cache.
No tests connect to HA hardware or change the installed system.

Source references:
- [Supervisor archive/exclusions/restore, 2026.11.0](https://github.com/home-assistant/supervisor/blob/2026.11.0/supervisor/homeassistant/module.py)
- [Core archive exclusions, 2026.11.1](https://github.com/home-assistant/core/blob/2026.11.1/homeassistant/components/backup/const.py)
- [Core restore, 2026.11.1](https://github.com/home-assistant/core/blob/2026.11.1/homeassistant/backup_restore.py)
