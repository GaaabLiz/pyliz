# Snapshot subsystem maintenance

The public API remains available through `pylizlib.core.os.snap` and the
historical modules. The refactor separates internal responsibilities while
preserving formats, signatures, return values, and error behavior.

## Where to start

| Need | Entry point | Package |
|---|---|---|
| Catalogue API | `SnapshotCatalogue` | `catalogue.py` |
| Single-snapshot API | `SnapshotManager` | `manager.py` |
| Catalogue reads and dashboard data | `CatalogueReadService` | `operations/catalogue/` |
| Capture, duplication, and deletion | `SnapshotLifecycle` | `operations/lifecycle.py` |
| Editing and legacy association updates | `SnapshotEditor` | `operations/edits/` |
| Installation planning and publication | `SnapshotInstaller` | `operations/install/` |
| Local and registered directory removal | `SnapshotRemovalService` | `operations/removal/` |
| Synchronization from live sources | `SnapshotSynchronizer` | `operations/sync/` |
| Backup listing, cleanup, and restore | `CatalogueBackupService` | `operations/backup/` |
| Writing backup and snapshot archives | `SnapshotArchiveService` | `operations/backup/` |
| Catalogue ZIP export and snapshot imports | `CatalogueTransferService` | `operations/transfers/` |
| Search | `SnapshotSearchService` | `operations/search/` |
| Journal persistence and recovery | `SnapshotTransactionJournal`, `SnapshotRecoveryService` | `storage/journal/` |

Public model declarations and behavior are in `domain.py`. `models/` contains
configuration, example factories, and capture state. The public copy strategies
use shared support in `copying/`. `storage/` owns layout,
metadata, catalogue coordination, destination policy, and the snapshot ZIP
format used by backups and transfers. Start with a feature's service and follow
its collaborators for planning, staging, or publication.

Paths beginning with `core/` are relative to `pylizlib/`. The other paths are
relative to this package. General-purpose primitives do not import `snap` and
can be used with other data and filesystems. In particular:

- `core/os/paths/` distinguishes lexical form, filesystem identity, and containment;
- `core/os/filesystem/` contains trees, metadata, fingerprints, capacity checks,
  entries, atomic writes, and rename durability;
- `core/os/windows/` isolates drives, security descriptors, and alternate data
  streams, loading native bindings only when called;
- `core/os/archives/zip/` validates, extracts, and publishes generic archives;
- `core/data/text/` reads text and collects matches through structural contracts.

Policies for IDs, reserved names, associations, legacy formats, and commit
states live in `snap`. Historical public imports delegate to their canonical
implementations.

Metadata writes prepare a temporary file in the same directory, flush its
contents, preserve the previous bytes in a `.previous` sidecar, and publish it
with `os.replace`. If the final directory flush fails after the rename,
`MetadataDurabilityError.published` distinguishes JSON that is already visible
from a write that was not published. On SMB/NFS, a completed `fsync` is still
only confirmation from the system or server: the library cannot attest that the
server persisted the bytes to stable storage.

`SnapshotManager.install()` raises `SnapshotInstallMetadataError` if the content
commit succeeds but updating `date_last_used` or registering installed
destinations cannot be confirmed. The exception indicates that the directories
are already installed and exposes `metadata_field` and `metadata_published`
(`True`, `False`, or `None` if the adapter cannot determine the outcome). In
replacement mode, previous copies remain staged for recovery. Merge mode records
top-level entry replacements and their rollback copies; it does not create a
recursive backup of the entire destination. An alternate adapter should expose
`published` and `durability_confirmed` on post-publication write exceptions.

After a committed install or associated-directory restore, each displaced local
directory remains beside its destination with a generated name ending in
`_bck_<id>`. An application can still save through a file handle opened before
the directory was moved, so the library keeps these copies for manual review
and deletion. The library does not apply a retention limit or remove these
copies automatically. The local retained-original registry records each exact
path and filesystem identity. The library mirrors those records into a locked,
private per-user index at `~/.pylizlib/.pyliz_retained_originals_shared.json`,
so separate catalogues opened by that user can recognize the same copies.
Later snapshot captures, synchronization and associated-directory backups omit
only entries whose identity still matches a registered copy; user files with
similar names remain ordinary source data. Existing catalogue-local records
are copied into the shared index the next time their owning catalogue is used.
If a publication is rolled back, any staged tree that reached the destination
is moved to a generated backup path and registered the same way. This keeps a
late write through an open handle reachable after the rollback journal is
cleaned up, without feeding that copy into later captures or synchronization.
Copies made by releases before this registry existed cannot be classified
safely from their names alone, so they remain visible until a user reviews or
removes them manually.

`SnapshotCatalogue.list_retained_originals()` lists the copies owned by the
current client, including their operation, source destination, path and
creation time. `delete_retained_original(record_id)` removes only the selected
copy after checking its recorded filesystem identity. Deletion is explicit and
manual: an interrupted removal keeps a same-directory tombstone and registry
entry so the same call can safely resume. The method does not delete a path
whose identity changed after it was registered.

Use `SnapshotCatalogue.inspect_retained_originals()` when a management screen
must also show stale registry entries. It rechecks each path and adds a status:
`valid`, `delete_pending`, `missing`, `unavailable`, `identity_changed`,
`conflict`, or `forget_pending`. Calling it again retries the check after a
drive is remounted or permissions change. For a stale entry,
`forget_retained_original_reference(record_id)` removes only its registry
reference and never changes filesystem contents. A still-valid copy must be
removed with `delete_retained_original()` instead. Reference removal records a
retryable intent first, so an interrupted update remains visible and can be
finished by retrying the same call.

Explicit backups and restores of associated directories require every expected
association to be present. If a source or an archive folder is missing,
`SnapshotIncompleteError` is raised; `missing_folders` contains the missing
original paths and `unexpected_entries` contains archive entries with no
matching association. Restore checks the complete set before changing any
destination. The automatic pre-install backup is partial: it archives existing
destinations and lists them in the manifest, so missing destinations can be
recreated while the others remain protected. If no destination exists, the
archive is skipped and installation continues.
The installer creates this archive after staging the incoming copies. It
checks the displaced copies against the archive before committing. A mismatch
rolls back installation while the previous copies are still available.

For shared catalogues, set `SnapshotSettings.client_state_directory` to an
absolute directory in the client's local user profile. The installation registry
is keyed by a persistent catalogue UUID and never reads the legacy shared file.
Without this setting the catalogue-root registry retains its historical behavior.
Neither registry is included in exports. `date_last_used` is catalogue-wide. `SnapshotCatalogue.get_removable_paths(id)` returns
registered paths that still exist as real directories; `None` indicates a
legacy snapshot with no verifiable installation history. Automatic removal
refuses to proceed in that case because `date_last_used` does not identify
which paths were installed. A completed installation transfers each destination
to the snapshot that installed it in the same registry update. A destination
with multiple owners in an older registry requires reinstallation to establish
which snapshot owns it before automatic removal.

With client state configured, `get_client_paths()` and `set_client_paths()`
read and replace the current profile's mapping by folder ID. Creation records
the creating profile's paths in the staged snapshot. Other profiles must map
their local folders before installing, comparing, synchronizing, removing
associated folders or backing up live folders. A restore can use the current
profile's mapped archive IDs or complete explicit destinations. Portable
archives omit all profile mappings, and replacing a stored snapshot preserves
its existing profile sidecar under the catalogue transaction.

Removal of registered copies first creates an AD backup of their current local
state. It requires `SnapshotSettings.backup_path` and a successful backup before
touching the selected directories. Each copy is marked pending before removal
and unregistered afterward. If directory removal raises an error, the remover
checks the local path before updating the registry. It keeps surviving
directories registered and unregisters those confirmed absent. Any record
still marked pending requires review before retrying.

After prompting the user with `get_removable_paths()`, pass the confirmed paths
as `expected_paths` to `remove_installed_copies_with_result()`. The library checks
that the set matches the actual removal plan under the catalogue lock before
creating a backup or deleting any directory.
Pass `verify_backup=True` to compare each registered destination with its
published archive before removal. A mismatch cancels removal and leaves the
directories in place; the already-published backup remains available for review.

When the user explicitly selects the snapshot's local associations, use
`get_associated_paths_for_removal()` and pass the confirmed list as
`expected_paths` to `remove_associated_paths()`. This operation uses the
associations instead of the installation registry. Under the catalogue lock,
it reloads the snapshot, checks the confirmed paths and publishes an AD backup.
Then it moves each folder aside in a journaled transaction before committing
the removal. Pass `verify_backup=True` to compare every displaced directory
and file with the ZIP before committing. If verification fails, the transaction
rolls back the moves and retains the published backup. The comparison is
disabled by default.

Before restoring a backup in an interactive client, call
`SnapshotCatalogue.get_restore_plan()` and show the archive identity, stored
snapshot version and proposed destinations. For associated-directory backups,
an existing `alternative_directory` provides a parent for new local copies.
Each archive folder gets a separate child and existing destination children
are rejected. Pass the accepted plan to `restore_backup_from_plan()` so the
catalogue rechecks the archive and destinations before publishing. Archive
contents still undergo the usual extraction and integrity checks at execution.

## Automatic backup results

Snapshot backups and exports use ZIP DEFLATE compression. Set
`SnapshotSettings.backup_compression_level` from 0 to 9 to trade archive size
for creation time; the default is 6, matching Python's usual DEFLATE default.
Already-compressed media such as images and videos may shrink very little at a
higher level.

`SnapshotCatalogue.install_with_result()`, `delete_with_result()`,
`sync_with_result()`, and `remove_installed_copies_with_result()` return a
`SnapshotOperationResult`. `update_snapshot_with_result()` also returns
the saved model in `result.snapshot`. In every case, `result.backup_path`
is the published archive produced by that call, or `None` when no backup was
created. For example, an installation can succeed while recreating all its
targets and produce no preliminary archive. Errors still propagate. A backup
published before a later error can remain on disk even though the operation
raises and returns no result.

Before updating a snapshot from local folders, call `get_sync_plan()` and
show the user the source paths and any `emptying_paths`. Supply the accepted
plan as `expected_plan` to `sync_with_result()`. A missing or inaccessible
source stops the whole update. Sources that would clear a stored tree or leave
it without files require explicit confirmation, including when empty
subdirectories remain. The catalogue checks the plan before creating the
optional pre-update backup. The synchronizer rechecks it before copying and
before replacing any stored copy. It uses the same emptying check for the live
sources and the staged replacements.

An application that keeps its own verified recovery trees can also pass
`additional_excluded_source_entries` to `get_sync_plan()` and
`sync_with_result()`. Each entry is `(absolute_path, device, inode)`; the
library excludes that exact filesystem object only while its identity still
matches. The confirmed plan carries these entries forward and is rejected if
the paths or identities change before synchronization, so a new user entry at
a previously registered path is not silently omitted.

For interactive backup cleanup, call the catalogue's get_backup_cleanup_plan()
and display its paths. Pass the confirmed selection as expected_plan to
clear_managed_backups(). The library checks the selected file identities under
the catalogue lock before removing anything. With
``SnapshotSettings.backup_delete_to_trash=True``, approved archives move to the
system Trash; otherwise they are permanently deleted (the default). Backups
published after the selection remain available.

## Verify stored snapshot integrity

Call `catalogue.verify_snapshot_integrity(snapshot_id)` to hash each archived
association directory and compare its files, directories, sizes, and SHA-256
digests with the manifest captured for that snapshot. The method reads the
stored copies and does not inspect the current local source folders. It returns
only when every association matches; a missing legacy manifest or any mismatch
raises `SnapshotIntegrityError`.

Run the method in a worker and wrap it with `run_snapshot_operation()` to
receive the `VERIFYING` phase and byte-based percentage updates while files are
being hashed. Empty associations also contribute to completion progress.

## Compare a snapshot with local files

`catalogue.compare_snapshot_with_local(snapshot_id)` returns a
`SnapshotComparisonReport` containing each association's local path, optional
scan error, and separate lists of added, modified and removed files. Modified
files include both byte sizes. Text previews contain the complete
archived-to-local unified diff, without per-file byte or line limits or a
report-wide character budget. Binary and undecodable files remain marked as
modified without a text diff. Pass `include_text_previews=False` if the app
will fetch details on demand via
`catalogue.compare_snapshot_file_with_local(snapshot_id, folder_id, relative_path)`.
The detail report reads and aligns every line of both text versions and marks
changed rows. Interactive clients should run this call in a worker and release
the returned rows and text document when the preview closes. Changes limited
to encoding or line endings report that the text agrees.

A missing or unreadable local directory is reported as an error for that
association. It does not imply deletion of the captured files. Only file
contents are compared. Moves appear as an addition and a removal. The
catalogue read lease protects the stored capture while external processes can
still modify the local files between reads.

## Content search

Use `catalogue.search_snapshot(snapshot_id, params, on_progress=callback)`
to search a snapshot by ID and get a `SnapshotSearchReport`. The catalogue
validates the query before acquiring access and reloads the snapshot under the
same gate held throughout the scan. An unavailable snapshot ID raises
`FileNotFoundError`. Use `run_snapshot_operation()` for wait and phase feedback.
`SnapshotSearcher(catalogue)` uses the same service and also supports searching
a supplied list of snapshots.

`SnapshotSearchParams` reads in chunks and limits candidates to `max_files`
(default 10,000), results to `max_results` (default 1,000), and displayed text
per line to `max_line_preview_chars` (default 4,096). Pagination uses
`result_offset`; in `search_list()`, the page is shared across all snapshots.
Extensions are compared case-insensitively and can be compound, such as
`.TAR.GZ`.

Dot-prefixed files and directories, plus entries marked hidden by the
platform, are skipped by default. Set
`SnapshotSearchParams(include_hidden=True)` to include them. Hidden directories
are pruned from recursive scanning when the option is disabled.

If `encoding` is not specified, search detects BOMs and UTF-16 without a BOM
when the text is ASCII, tries UTF-8, and uses Windows-1252 if the text is not
valid UTF-8. If decoding fails later in the file, the file is read again using
Windows-1252. Files identified as binary by the initial sample are skipped; a
text decoding error is not reported as a binary file. Set `encoding` explicitly
to use another encoding.

Literal text searches are case-sensitive by default. Set
`SnapshotSearchParams(ignore_case=True)` to use Unicode case folding for both
file names and content; the option does not change regex matching. Text and
regex queries can span lines. Content is read in chunks of
`chunk_size` (default 65,536 **decoded characters**); the initial encoding
sample is 8,192 bytes. Regexes have a timeout for each match operation
(`regex_timeout_seconds`, default 0.1 seconds), not a global search deadline.
`max_context_chars` (default 1,048,576 characters) is the context budget per
side of the regex scan boundary. The left context supports lookbehind both
between chunks and in the final scan. It does not impose a strict maximum length on each match: a
longer span may be found when it fits in the current window, but matches across
chunks and the EOF tail are not guaranteed. Only `False` stops the current
snapshot search; the callback is also called while reading, so it can stop a
very large file.

`search_with_report()` reports cancellation and detects additional matches or
candidate files beyond the configured limits. It rejects links and propagates
directory traversal, read, decoding and match errors so the caller can report
a failed snapshot search. With a `SnapshotCatalogue`, it reloads the stored
snapshot by ID under the same lock it holds throughout the scan. Its
callback receives two zero counters during discovery and can cancel before
the candidate count is known. `validate_query()` allows checking
syntax before starting a background job. The existing list-returning methods keep their behavior.

## Catalogue statistics

```python
from pathlib import Path

from pylizlib.core.os.snap import SnapshotCatalogue, SnapshotSettings

catalogue = SnapshotCatalogue(Path("catalogue"), SnapshotSettings(backup_path=Path("backups")))
stats = catalogue.get_statistics()
print(stats.snapshot_count, stats.total_size_bytes, stats.average_snapshot_size_bytes)
print(stats.file_count, stats.directory_count, stats.largest_file)
print(stats.oldest_snapshot_date, stats.newest_snapshot_date, stats.backup_count, stats.catalogue_path)
```

`get_statistics()` loads snapshots using the same rules as `get_all()` and
aggregates their manifests in one pass. Totals cover captured association
contents. Sizes are logical bytes per path, and directory counts include each
association root and empty directories. `largest_file` reports the size,
snapshot ID, association ID, and relative path. Dates preserve the
`date_created` value and are ordered by interpreting timestamps without a time
zone as local times. For an empty catalogue, counts and sizes are zero, while
dates and the largest file are `None`.

For legacy associations without manifests, the operation reads only filesystem
metadata for copies in the catalogue. Contained paths and strict scanning use
the existing symlink rules. Errors from legacy scans are propagated.
`strict=True` also propagates I/O errors when loading snapshot metadata, as
`get_all()` does.

`get_snapshot_count()` reads only snapshot metadata. `get_backup_count()` counts
the ZIP files recognized by `list_backups()` in
`SnapshotSettings.backup_path` without inspecting their members. If that
directory is missing or not configured, the count is zero.
`get_statistics(include_backups=False)` skips the backup count and returns
`backup_count=None`.

## Creating and editing from fields

`SnapshotCatalogue.create_snapshot(snap_id=..., name=..., directory_paths=...)`
captures the supplied sources and returns the saved snapshot. The caller
supplies the snapshot ID; new association IDs use the catalogue's current
`SnapshotSettings.folder_id_length`. Configuration from fields lives in
`models/configuration.py`. The resulting model goes through
`SnapshotCatalogue.add()`, which uses the same capture workflow as
`SnapshotManager.create()`.

`SnapshotCatalogue.update_snapshot(snap_id, ...)` reads the stored snapshot
and applies the existing edit and backup workflow under one catalogue lock.
Omitted fields or fields set to `None` keep their stored values. When supplied,
`directory_paths` replaces the complete list in the given order. Equivalent
paths reuse the stored spelling, association IDs, copy names, and integrity
metadata. Duplicate paths and matches to multiple existing associations are
rejected. An empty list removes all associations from the catalogue entry.
`data_updates` merges custom values into the stored mapping; use
`data_remove` to explicitly remove keys. An update wins if a key appears in
both arguments. Normal catalogue edit timestamps still apply.

Field-based updates, object comparisons and explicit action lists all reach
`SnapshotEditor`. The catalogue selects the backup directory from its current
settings. The editor publishes any requested backup before setting the
catalogue edit timestamps and applying the journaled directory changes.
The edit and its recovery use the same writer to publish the exact staged
JSON bytes.

`SnapshotManager.update_json_base_fields()` and `update_json_data_fields()`
write each field separately through the metadata adapter. If a write fails,
earlier fields can already be published. Each write preserves unrelated JSON
keys, and the manager updates the live timestamp after the last write succeeds.

The legacy `install_directory()` and `uninstall_directory_by_folder_id()`
methods change one stored copy, update the live association list and then
save JSON. The directory change may already be complete if that save fails.

## Sizes and capture times

`SnapDirAssociation` does not measure the source when constructed or when JSON
is loaded. If `mb_size` is missing, it remains `None`, so a lookup does not
start potentially slow scans on network paths. After a successful copy,
create, add, edit, and sync calculate `mb_size` from the manifest of the copy
that was actually captured. A captured empty directory has size zero; an
unknown legacy value remains distinct from zero until the next capture.

Copy callbacks never exceed 100% and receive a final update even for empty
trees or when the source changes size during copying. Without a callback,
create does not perform a preliminary byte scan to estimate progress.

`date_created` retains its historical meaning as the creation time of the
metadata object. `capture_started_at` and `capture_completed_at` instead record
the start and end of the latest complete capture performed by create or sync,
as UTC timestamps with an explicit offset (`+00:00`). Both fields remain `None`
for legacy snapshots until they are captured again.

Snapshot associations must be disjoint from the configured backup directory.
The check rejects the backup directory itself, paths inside it, and parent
directories that contain it. Restore also rejects destinations that contain
the input ZIP, including when it was moved outside the configured backup
directory or the restore uses a destination mapping.

A backup destination must resolve outside the trees that will be archived.
This prevents previous ZIP files from being included and is checked even when
the destination uses an alias or symlink.

New AD and SD backups include `.pyliz_backup_manifest.json` with the version,
type, snapshot ID and name, date, source OS, and associations (ID, index,
internal name, and original path). Restore and `list_backups()` read this data
from the archive; renaming the ZIP does not change its type or identity. Before
installing, restoring, or removing copies, the library checks that destinations
are not critical, do not overlap the catalogue, and do not coincide with or
contain one another. The operation is rejected if a path cannot be resolved.
`SnapshotCatalogue.get_installation_plan()` applies the same destination
checks before an interactive client can show its confirmation. Installation
revalidates the live paths when the confirmed plan is executed.
Destructive destinations with symlink or junction components are rejected,
even when the link appears before `..`: the model preserves the lexical form,
while install/restore/remove require a path that can be used without traversing
links. A `..` component without a link keeps its meaning; it is not collapsed
with `abspath()`. Install and restore recheck planned targets after staging. If
a recovery parent has become a link, recovery stops and preserves the journal
and available copies.

Backups can also be restored after the snapshot has been deleted from the
catalogue. Older AD manifests and earlier archives without a manifest retain
the compatibility path that uses catalogue metadata or the legacy name. To
change the destination,
`SnapshotCatalogue.restore_backup_with_mapping(zip_path, {folder_id: path})`
accepts a mapping from persistent association IDs to new paths; associations
not listed keep the path saved in the archive.

SD import and restore reject trees containing the operational storage
`.pyliz_transactions` at the snapshot root. Catalogue import checks every
entry before publishing the first one. The reserved name includes case
variants and trailing dots or spaces that can become aliases on Windows.
Snapshot IDs cannot use this namespace either. Journals are created locally by
operations; archives carry data without introducing instructions to execute on
the next lookup. A directory with that name inside association data remains
ordinary user content.

Before replacing a snapshot through SD restore, the actual staged copy is
verified: every association must exist, and available manifests must match
paths, types, sizes, and file SHA-256 values. An incomplete or inconsistent
archive leaves the previous snapshot intact. The same check protects single
imports and duplication. Legacy metadata without a manifest remains explicitly
unverified; `allow_unverified_legacy_snapshots` continues to control its
installation and does not imply integrity guarantees.

With `allow_unverified_legacy_snapshots=True`, single and batch imports
rewrite legacy metadata in the staged copy before publication. Association IDs
and stored directory names remain stable. Where an integrity manifest is
missing, it is generated from the imported bytes and becomes the baseline for
later integrity checks. Both import routes verify existing manifests before
publication, regardless of the migration setting. Imports leave the source
archive untouched.

`import_catalogue_with_report()` lists newly imported and already present
snapshot IDs and gives a reason for each failed directory. Valid entries are
published even when others fail. `import_catalogue()` keeps its existing
return value.

Before deleting a snapshot, the catalogue reloads its metadata under the same
lock as backup creation and removal. The catalogue passes the configured
backup directory to the lifecycle service when pre-delete backups are enabled.
`SnapshotManager.delete()` directly removes the stored tree.

Before publication, a backup ZIP passes the same member and size checks used
to preflight restore. SD ZIPs also check every
association root and verify archived bytes against any recorded integrity
manifest. A failed check prevents automatic deletion, edit, or synchronization
from proceeding with an unusable backup. Associated-directory
exports can read current files with `export_assoc_dirs()` or the captured copies
with `export_captured_assoc_dirs()`. Both use the association layout of AD ZIPs.

ZIP extraction on POSIX restores executable bits for files with Unix ZIP
metadata. ZIP writing also accepts source timestamps earlier than 1980 and clamps them to
the range representable by the format. Before extraction, import and restore
check the entry count, total uncompressed bytes, and available space, including
the second staging area needed for publication. Defaults are 100 GiB and
1,000,000 entries; they can be changed or disabled with
`SnapshotSettings.max_archive_uncompressed_bytes` and
`max_archive_entries`. SD import and restore use the catalogue filesystem for
staging; AD restore chooses the volume of an associated destination. Set
`SnapshotSettings.archive_temp_directory` to choose another volume. The check
also accounts for the final copy, but does not reserve capacity against
concurrent writes.

`utils.py` and `serializer.py` retain the old APIs as facades. New internal
implementations use the responsible modules directly instead of going through
the aggregated exports in `snap.__init__`.

## Composition and interfaces

The manager and catalogue coordinate operations; they no longer contain the
large copy, publication, or restore algorithms. Services receive explicit
dependencies and do not inherit from a general-purpose manager.

The catalogue acquires access before calling the read workflows in
`operations/catalogue/`. These workflows coordinate recovery and
delegate metadata loading to `storage/catalogue.py`. The overview keeps the
gate across reading snapshots, measuring them, and listing backups. It passes
the snapshots it already loaded to the statistics calculation.

`SnapshotStorage.for_snapshot()` validates a snapshot and captures the paths
used by catalogue lookups and new managers. Each manager operation constructs
a context using the manager's current model and settings references and its
captured paths. Comparing against those paths detects changes to the snapshot
ID or JSON filename.

The contracts are limited to the capabilities in use:

- `DirectoryCopyStrategy` and `SourceSnapshotProvider` retain their existing
  public ABCs and runtime type checks.
- `SnapshotMetadata` describes saving, reading, partial updates, and access to
  the bytes needed for recovery. The default adapter is the serializer.
- `SnapshotPathLookup` is the path-only contract accepted by the historical
  search adapter. The catalogue supplies locking and lookup by ID to the service.
- `SnapshotLookup` provides the lookup used by association restore.
- `CatalogueQuery` exposes the reads needed for ZIP transfers.
- `MetadataCopyCapability` lets the extended strategy keep the source stable
  while copying attributes, without depending on the concrete provider class.
- `TextSearchConfiguration`, `MatchPage`, and `TimedPattern` expose only live
  configuration, pages isolated for retries, and matching with a timeout to
  the text engine. The engine does not know snapshot names or models.

Copying uses `SnapshotSettings.copy_metadata_mode`. The `BASIC` default
preserves current behavior: content is copied with `copy2`, along with standard
file and subdirectory metadata, but not metadata for the associated root
directory. Select the extended level with
`SnapshotSettings(copy_metadata_mode=CopyMetadataMode.EXTENDED)`. `EXTENDED`
wraps the configured strategy and also preserves root attributes, owner and
group when the process has the required permissions, extended attributes
(including ACLs exposed as attributes), DACLs and alternate data streams
on Windows, and hard links within each copied tree. If required metadata cannot
be copied, copying fails before publication. Features not exposed by the
operating system or not supported by the destination filesystem cannot be
guaranteed; hard links between different associations are not preserved
because associations are copied separately. Symlinks and junctions remain
rejected in both modes. This mode applies to directory copies: ZIP backups and
exports do not carry owners, ACLs, extended attributes, ADS, or hard-link
topology.

The `EditMove`, `EditPlan`, `InstallReplacement`, `SyncReplacement`, and
`RestoreReplacement` records give explicit names to data previously stored in
tuples or dictionaries. Their contained models remain mutable: a frozen record
does not freeze the snapshot or introduce a copy of it.

`SnapDirAssociation.copy_install_to()` first copies into private staging and
publishes only the complete result. If the destination already exists, even if
it appears during copying, the operation fails and cleanup does not remove it.
Cleanup handles only staging owned by the call; the outgoing manifest and
association metadata are updated after publication.

A full catalogue export requires readable, valid metadata for every
candidate snapshot directory. A missing metadata file, malformed JSON or
a mismatched snapshot ID aborts the export, keeping any previous archive.

## Journals and crash recovery

Snapshot replacements, association edits, synchronization, installation, and
association restore record their phases in `.pyliz_transactions` on the same
storage as the affected data. The journal is published atomically through
`SnapshotSerializer`; its state updates precede actions that recovery must
complete or undo. Renames sync the affected directories when the filesystem
supports it. On SMB, NFS, and platforms that do not provide this confirmation,
the library can detect and recover states left by a process crash, but cannot
attest that the server physically persisted the data.

Recovery runs when the catalogue loads snapshots and before later operations
that modify or copy their trees. A catalogue lookup checks the root journals
once before loading metadata, then recovers each selected snapshot under the
same gate. `prepared` is rolled back;
`commit_decided` is completed; `committed` repeats cleanup only. If a journal
cannot be read or an expected copy is missing, recovery stops and preserves
the journal and available copies rather than proceeding with ambiguous data.
Previous copies are deleted only after the journal records the commit.

Current journals use format v5. Catalogue-level and snapshot-level workspaces
identify their scopes relative to the catalogue, and synchronization records
its staging and destination names relative to the snapshot. Shared swaps
compare the recorded entry's identity within that scope even when a new
mount assigns a different device number. Filesystems must expose a consistent
file ID and modification time for recovery from another mount. If identity
cannot be verified, recovery preserves the journal and the available copies.
Tracked v5 swaps also record SHA-256 fingerprints for staged files and complete
directory trees, plus the original copy when a destination is being replaced.
If content at the published inode changes before an uncommitted swap is
recovered, recovery leaves that version at the destination, keeps the original
backup, and retains the journal for review. If the retained original changes
while recovery is pending, recovery preserves that backup and the journal
instead of deleting the late save. Older v5 journals without an original
fingerprint are kept for review whenever their original backup still exists.
After a rollback decision, newly published staging trees are moved to registered
backup paths before the journal workspace is removed; retries recognize these
copies by the recorded staged identity and do not delete them.
Version 4 journals remain readable with their earlier identity-only checks.

A journal that targets local folders records the initiating computer.
Installation, associated-folder removal and associated-folder restore require
that computer to resume an interrupted operation. A different computer reports
the unresolved journal without applying its local paths or discarding it.

Version 2 edit journals, version 3 tracked swaps, and version 4 portable
journals remain readable. Edits record their rollback stages so a second
interruption can resume moving the original entries back without discarding
entries that have already been restored. Swap records identify the original
and the staged copy before publication so recovery can preserve both copies
when another entry appears. Version 1 recovery preserves ambiguous entries.
Complete legacy local-folder recovery on the originating computer before
rolling out the new journal format to shared catalogues.

If another application occupies the destination, recovery keeps that entry
at its path, retains the original backup, and reports both paths. Move the
conflicting entry to a safe location to allow the journal's recorded decision
to resume. Ambiguous v1 swaps are retained for review because those journals
lack publication identities. Use a library version that understands the
journal format when resuming work. Older readers reject v5 journals.

Swap renames require native no-overwrite support on the destination volume.
When the filesystem cannot provide it, the operation fails and preserves the
available copies.

Each operation holds exclusive access to the catalogue from recovery through
cleanup. In addition to the thread gate, Windows and POSIX lock the first byte
of `.pyliz_catalogue.lock` using their native record-lock APIs. The library
also acquires `.pyliz_snapshot.lock` with the previous protocol so callers
using the original sidecar still participate where their platform supports it.
Both files remain after the operation. Replacing either file can split
ownership. Archives reserve these names at the root, including their Windows
aliases. Files with those names inside associations remain ordinary user data.

Wrap a public API call in `run_snapshot_operation()` to wait while another
request owns the catalogue. In a desktop application, make the call from a
background worker and forward its events to the UI thread.

```python
from pylizlib.core.os.snap import run_snapshot_operation

result = run_snapshot_operation(
    lambda: catalogue.install_with_result(snapshot),
    on_update=lambda update: events.put(update),
    is_cancelled=cancel_requested.is_set,
)
```

The callback receives a `SnapshotOperationUpdate` on the worker thread.
`phase` describes the current work, `progress` is the phase percentage
or `None`, and `detail` can identify the current item. Contention reports
`WAITING_FOR_CATALOGUE`. A cancellation request during waiting raises
`SnapshotOperationCancelled`; work that has started follows the operation's
usual completion and rollback rules. Search supports its existing cancellable
scan callback as well. Event callbacks should return promptly and must not
enter the catalogue. Faults accessing the share are reported as failures.

Calls made without the wrapper keep immediate `SnapshotBusyError` on
contention. Their existing progress and message callbacks can call
`get_all()`, `get_by_id()`, and `exists()` on the current catalogue.
Implicit recovery skips journals created by the active operation, and mutation
from a callback is rejected. Closing the native lock releases the catalogue
after success or failure. Workers created with `fork` discard inherited
leases and descriptors and must acquire the lock themselves.

For a dashboard, `catalogue.get_overview()` reads snapshots, statistics and
the configured backup list in one request. Even a catalogue read can run
recovery first, so it shares the exclusive gate.

Locks coordinate library callers that share the same catalogue. Applications
must also serialize operations on different catalogues that install into the
same destinations. A network catalogue requires the server and every client
mount to honor byte-range locking. Mount options that make locks local or
disable them are unsuitable. Validate exclusion with separate clients using
the actual share and mount options. Native acquisition errors stop the
operation. Local tests do not establish durability on a network filesystem.

| Workflow | Ordering and limit to preserve |
|---|---|
| Creation and duplication | Prepare the complete tree and JSON in staging. Check destination presence before recording the commit decision and publishing the root. Recovery completes a decided publication. |
| Edit | Plan using persisted identities, move the originals, publish, and save; if JSON publication does not happen, restore directories, bytes, and model. If publication happens but flush fails, keep the new state and retain removed directories still in staging. |
| Synchronization | Prepare all copies, replace them, update sizes/manifests, and save; restore copies and in-memory metadata according to the existing protocol. |
| Installation | Reject coincident or nested destinations before staging; verify and prepare all copies before changing targets; save `date_last_used` after the content commit. |
| Installed-copy removal | Use only registered paths, back up their current local state before the first deletion, and update the registry after each outcome. |
| Installation merge | Replace top-level collisions and use the displaced entry's spelling to verify its backup and restore it on rollback. |
| `_ad` restore | Restore recognized associations using staging and a journal; recovery completes or rolls back the swap after a crash. |
| Post-commit cleanup | Record errors and continue without reactivating rollback of data already published. |

A fix that changes these boundaries requires a product decision and its own
tests; it should not be bundled into a code move.

## Other compatibility constraints

- Associations keep `mb_size=None` until content is captured; saved sizes come
  from the copy manifests. `validate()` normalizes `original_path` to an
  absolute path anchored at the current working directory at construction time
  and is called by the properties that already called it. Normalization is
  lexical and does not follow symlinks. JSON rejects relative paths; on Windows,
  mapped network drives are converted to UNC paths when the mapping is
  available.
- The `SnapshotSettings()` defaults of the two public constructors retain their
  historical sharing behavior. Do not add implicit copies or reconstructions.
- Diff uses `folder_id` as a stable identity and preserves the order of adds,
  removals, and renames. Legacy actions are resolved before edits.
- JSON retains UTF-8, indentation, ISO dates, and legacy fallback. Partial
  updates preserve extra fields without constructing a model; all default
  writes are published atomically and retain the previous version in the
  `.previous` sidecar.
- The serializer resolves its hooks in the historical order: read/validate,
  prepare data, select the converter, encode, then resolve the writer.
- Symlink checks before and after I/O are not redundant and should not be
  removed. Backup, storage, and search traversal retain distinct policies.
- The persisted manifest and the internal fingerprint of the verified copy
  remain different representations. Verification by retry does not mean the
  filesystem/provider source was frozen.
- A callback enables byte estimation and receives completion for empty paths.
  Create passes `None` when there is no observer, avoiding the preliminary
  scan; install does the same.
- In search, only `False` stops the current snapshot; the callback is called
  before each file and during chunked reads.
- Catalogue import handles errors per entry and initially reads only the ID;
  single import instead validates the entire model.

## Checks before making changes

From the repository root:

```sh
.venv/bin/python -m pytest test/unit/core/test_documentation_contracts.py \
    test/unit/core/os/snap test/unit/core/os/filesystem test/unit/core/os/paths \
    test/unit/core/data/text -q --disable-warnings
.venv/bin/ruff check pylizlib/core/os/snap pylizlib/core/os/filesystem \
    pylizlib/core/os/paths pylizlib/core/os/windows pylizlib/core/os/archives \
    pylizlib/core/data/text
make docs-snap
```

Characterization tests are in `test_refactor_contracts.py`; tests for the
extracted modules and strategies are in `test_refactor_modules.py`.
`test_public_api.py` and `test_second_refactor_contracts.py` compare signatures,
defaults, identity, and public fields against fixtures from before the two
refactors. `test/unit/core/test_documentation_contracts.py` requires typed
Google-style sections for parameters, returns/yields, and declared fields, as
well as a blank line before comment blocks. These structural checks supplement
semantic review and behavioral tests; they do not by themselves prove that the
text is correct.

The HTML preview is at `temp_local/docs_snap_preview/index.html` and is
generated with the `dev` group already declared in the project. The historical
HTML under `docs/` must be regenerated explicitly before publishing the updated
documentation.

For filesystem workflow changes, check both success and copy, rename, save, and
cleanup errors. Compare contents, JSON, and in-memory state. Use isolated local
copies: many older tests share a fixture root and are not designed for parallel
execution. Native Windows tests require a Windows runner and declare skips for
unavailable capabilities; drive, ACL, and ADS mocks separately verify errors
and call order. A local suite on another OS does not prove equivalence with
Win32 calls. The drive/ADS backends therefore retain the existing bindings
behind the new boundary; replacing them first requires native conformance
tests. SMB/NFS also require a real environment to claim additional persistence
guarantees.

## Logging in applications

The shared `PylizLib` logger retains its `NullHandler`: the library does not
install handlers or change the global level. The application configures
logging as needed. INFO events describe operations and actual recovery; DEBUG
exposes phases, persisted journal decisions, backup formats, and search counts.
Queries, file contents, previews, and complete JSON documents are not added to
logs. Some messages contain IDs and paths needed to identify a phase; the
application controls their visibility.

Use `SnapshotSettings.local_source_excluded_directory_prefixes` to omit
application-owned directories when capturing or synchronizing local association
sources. Matching files and links are still subject to the normal validation
rules. Safety backups used for replacement and removal retain these directories.

## Remote catalogue integration

1. Snappy determines the native share using
   `pylizlib.core.os.filesystem.mounts.get_mount_identity`. On an explicitly
   selected, existing share, an administrator or the first configuring client
   calls `RemoteCatalogueIdentity.provision(path, filesystem=..., source=...)`.
   Store the returned filesystem, source and catalogue UUID in the local Snappy
   configuration. Provisioning is distinct from startup and retry.
2. Open via `SnapshotCatalogue(path, settings, remote_identity=identity)`, with
   an absolute `settings.client_state_directory` private to the profile.
   Before constructing the catalogue, Splash can call `identity.verify(path)`.
   Startup, catalogue switching and Retry should share this configuration.
3. Map `RemoteCatalogueUnavailable` to reconnect/remount instructions,
   `RemoteShareMismatch` to the expected server/share, `RemoteCatalogueMismatch`
   to the wrong or unprovisioned catalogue and `RemoteIdentityUnavailable`
   to mount inspection or marker access failure. Show permission errors
   separately from `SnapshotBusyError`. Retain the chosen configuration on error.
4. Use `get_overview().unreadable_snapshots` for partial legacy recovery
   diagnostics. Show a completed installation with a pending shared update as
   locally installed. The original profile retries that update when recovering
   snapshot storage. Keep the catalogue-wide last-installation date separate
   from the local installed-copy registry.

### Validate the real share with two accounts

Provision a disposable test catalogue on the actual share using the real
permissions and client mount options. As each account, create a file, let
the other account read and modify it, then rename and delete it. Exercise
snapshot creation, metadata edits and deletion from opposite accounts as well.
Repeat against the native client combinations you intend to deploy.

On the test catalogue, repeat the following for both persistent sidecars
(`.pyliz_snapshot.lock` with `byte_range=False`, then `.pyliz_catalogue.lock`
with `byte_range=True`). Use the path seen by each client.

```python
from pathlib import Path
from pylizlib.core.os.filesystem.locking import FileLock

with FileLock(Path("<test catalogue>/<sidecar>"), byte_range=True, create_mode=None):
    input("Lock held. Press Enter to release.")
```

While A holds a sidecar, B must get `FileLockBusyError`, then acquire the same
sidecar after A releases it. Repeat with the roles reversed. Finally disconnect
one client during an operation and check that the other client cannot enter
while the first still owns the gate and that recovery preserves committed
data. Keep sidecar ACLs writable by the intended group. Provisioning requests
`0660` on POSIX subject to umask; it never replaces or chmods existing sidecars.
A permission failure requires fixing ACLs on the server. Lock exclusion on a
local filesystem does not establish exclusion over SMB or NFS.

### Snapshot incarnation identity

`snapshot_identity(id, provision=True)` captures a catalogue-local opaque token
for the currently stored snapshot. Repeated reads retain that token across
metadata and association edits. `snapshot_identity(id)` never creates a token:
callers checking a previously captured event must treat a missing or different
token as unverified. A deleted and recreated snapshot has no previous token;
a restored or replaced tree receives a fresh token if a token was present.
Tokens live in `.pyliz_client_paths`, are excluded from portable archives, and
are never taken from an imported snapshot. Identity provisioning creates the
mapping directory with the same permissions as mapping writes, subject to the
process umask and inherited ACLs. Existing directory permissions are preserved.
For shared POSIX catalogues, ensure the intended clients can traverse the
directory, read the token and write their mappings. An administrator may need
to repair permissions on directories previously created as `0700`.
All clients sharing a catalogue must run an identity-aware version to rely on
this check during replacement. This
identity does not make filesystem or remote-lock guarantees stronger than the
underlying server and mount.
