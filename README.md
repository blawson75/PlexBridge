# PlexBridge 0.1.0 — experimental local GUI

Single-user browser app for comparing two Plex movie libraries and copying media without overwrites. Python 3.11+; Flask and PlexAPI. No LLM required.

## System dependencies

- Python 3.11+ with pip and venv.
- Python packages in `requirements.txt` (install inside the virtual environment).
- **FFmpeg and FFprobe**: install both as operating-system dependencies for local preview transcoding and planned detailed media inspection. Use a build with H.264 (`libx264`), AAC and MP3 (`libmp3lame`) encoding support. These are external executables, not pip packages.

### Ubuntu / Debian (including ai-dev)

```bash
sudo apt update
sudo apt install -y python3 python3-venv python3-pip ffmpeg
```

### macOS (Homebrew)

```bash
brew install ffmpeg
```

### Windows (WinGet)

```powershell
winget install --id Gyan.FFmpeg --exact
```

Open a new terminal after installation if PATH has changed.

### Verify media dependencies

```bash
ffmpeg -version
ffprobe -version
ffmpeg -encoders
```

Both executables must be available on the PATH of the account running PlexBridge (on the application host, not necessarily the Plex server or browser device). Verify that the encoder list contains `libx264`, `aac` and `libmp3lame`. For a container deployment, install FFmpeg inside the application container.

**Development status:** Local FFmpeg remuxing and transcoding are implemented on the development branch; live playback testing is pending. Auto preview converts MKV/Matroska video directly to H.264/AAC MP4 using local FFmpeg (720p), with Plex transcoding as a fallback. An MKV preview is ready only when the browser decodes a frame; a startup timeout can trigger the fallback. Other formats try direct playback, H.264/AAC remux (video only), Plex transcoding, and local FFmpeg transcoding in that order. Manual playback modes remain available. Local previews stream authenticated original media from Plex, produce fragmented MP4 (H.264/AAC) or MP3, and do not modify original files. At most two local preview processes are permitted per application process. Streaming previews may not support seeking; pipe-based input may not work for every container. FFprobe-based metadata inspection remains pending. If FFmpeg is absent, local preview modes are unavailable. Check the application terminal for preview startup and HTTP diagnostics.

## Install (Linux/macOS)

Extract ZIP. Open a terminal in the extracted plexbridge folder:

```
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
python -m unittest -v test_core
python app.py
```

Open http://127.0.0.1:8765. For a Linux server, tunnel from your desktop: `ssh -L 8765:127.0.0.1:8765 user@server` then open the same URL locally. On Windows use `py -3 -m venv .venv`, `.venv\Scripts\python.exe -m pip install -r requirements.txt`, then `.venv\Scripts\python.exe app.py`.

## Set up media access

Mount each server's movie share on the machine running PlexBridge (SMB/NFS or other OS-supported mount). For example, Plex server A sees `/volume1/movies` and your app sees `/mnt/plex-a`; enter those as Plex prefix and mounted root. Server B might see `/movies` and your app `/mnt/plex-b`. Use dedicated test folders and an unprivileged OS account. One path mapping per registration; choose roots matching the selected library. Keep source read-only whenever possible. Destination must support hard links for atomic no-overwrite publication (some SMB shares do not; transfers fail safely). Remote IP or HTTPS URL is supported for Plex metadata, but the remote storage must also be mounted separately, preferably over VPN. Avoid public HTTP with Plex tokens. Never expose the app on a public interface: it is a local single-user prototype without login. Tokens are held in memory only.

## Workflow

1. Discover local servers or enter URLs manually. Supply authorized Plex token and mapping for each.
2. Choose source/destination libraries. Compare; select Source only, Destination only, Differences or All. Exact mode reads full files; it can be slow. Quick comparisons are not proof of identical bytes.
3. Select rows, preview. Review all copies, skips, conflicts and warnings. Approve only if correct. Existing different versions are intentionally not copied automatically. Renamed duplicates are checked against same-size files reported by destination Plex for selected transfers, rather than walking the whole share. SRT files are matched by movie stem and suffix, and compared independently at the associated destination path.
4. Wait for the destination Plex scan, then merge selected collection memberships. This is a separate confirmed action. Ordinary collections only; artwork, descriptions and smart rules are not migrated. Reverse direction using Swap and compare again.

## Status / known limitations

Experimental source package, not production release. Core dependency-free tests and syntax check pass. Flask/PlexAPI installation and live integration could not be tested in the build environment because packages are absent and network access is unavailable. GDM discovery, API integration, collection operations and browser workflow need live acceptance testing. No real server was contacted. No automatic deletions or overwrites. No direct remote file protocol, persistent server configuration, persistent checksum cache or durable queue, FFprobe, scheduled sync, full collection artwork transfer, or automatic bidirectional job yet. Quick comparison includes Plex IDs, editions, sizes, resolution, codec, subtitles by suffix/size, summaries and membership. Exact comparison hashes movie and SRT contents. No automatic conflict replacement. Duplicate discovery is not indexed and can be slow. Jobs are memory-only; do not stop the process during transfer. Do not change mounts or files while a preview/job is active. Use test media first. GUI uses Flask rather than proposed FastAPI/Vue to minimize setup dependencies.

## Direct SMB transfers (development branch)

After selecting media, **Review files to copy** is also available at the
bottom-right of the page next to Back to top whenever the normal review button
has scrolled out of view. It shows how many items are selected, including
selections on other pages; it never starts copying by itself.

The connection wizard identifies the copy-from and copy-to libraries at every
step. Select **Find my shared folder** for the usual NAS/computer network-share
connection, confirm the storage address, sign in with the storage account
(not necessarily your Plex account), and choose the matching folder. If a
sign-in is rejected, correct it on the sign-in step. If no matching folder is
found, enter the share name and optional subfolder manually; PlexBridge still
verifies access before continuing to the review. **Use existing folder
connections** is only for paths already mounted on the PlexBridge computer.
The wizard stays open while looking for mounts, and Back returns to the
connection methods. Source storage is optional for extra external subtitles:
original media is normally read through Plex.


Install the updated requirements with `python -m pip install -r requirements.txt`. The `smbprotocol` package supplies `smbclient` (Python module, not the command-line utility). No CIFS mounts or sudo required. In Preview File Transfer, enter the destination SMB hostname/IP, share, optional library-relative folder and SMB credentials. The destination folder must represent the selected Plex library location. Existing sample files and a temporary write probe verify the mapping. For an empty library explicitly confirm the mapping. SMB signing is required. Credentials and connections are session-only; use a trusted local or encrypted connection to PlexBridge. Source originals are streamed from Plex, checked for expected length, written to a temporary destination file, read back for SHA-256 verification, checked against the expected path and same-size destination Plex-indexed paths, and published using no-replace SMB rename. Duplicate checks occur during execution, not during dry-run. External adjacent SRT subtitles for movies can be transferred through native SMB source read access. Destination write access is required; optional source read access can locate extra external SRT files. Plex-exposed subtitles can be copied without connecting the original share. XMP sidecars and exact-checksum comparisons still require mounted storage. Single-location libraries only. Automatic SMB mapping discovery tries bounded share/folder candidates derived from the selected library path on an owned Plex server's advertised private IPv4 address. Enter storage credentials, then select a verified mapping if several match. Advanced settings remain available for separate storage hosts, arbitrary share aliases, empty libraries and failed discovery. This does not enumerate all SMB shares or NFS exports. Live NAS testing is pending.

### Storage permissions
Grant the specific storage account or authorized group access; never grant Everyone write permissions for PlexBridge. Source: list and read. Destination: list/read, create subfolders/files, write, rename and remove temporary files. Both SMB share and filesystem ACLs must allow the required operations, including on existing subfolders. The wizard tests temporary directory/file operations at the destination root; this cannot guarantee permissions on every nested folder. If cleanup permission is denied, a uniquely named `.plexbridge-probe-*` temporary directory may remain and require administrator cleanup. The application never changes ACLs. Diagnostics distinguish recognized authentication, access, missing-path and connectivity failures; ambiguous errors remain generic. Live NAS verification pending.



## Fast comparison and live acceptance testing

Normal comparison reads Plex library records (including reported media sizes and metadata), not every movie or subtitle file on disk. An entry missing from destination Plex is a candidate for transfer, not proof that the file is absent. Storage is connected when needed; selected transfers verify existing target files by SHA-256 and check same-size Plex-indexed alternatives without walking the destination share. Unindexed files at unexpected or renamed paths cannot be discovered by this fast approach. A successfully copied or verified file whose Plex record is unresolved is marked recognition pending for the current session. Select it under All compared items to explicitly recheck. A restart clears session history. Full byte-for-byte comparison is optional.

After transfer PlexBridge requests a scan and checks verified published paths against affected Plex library records. It copies date added and watched status and fetches the destination record again to verify them. Where an exact path cannot uniquely identify an entire record (for example a merged record), automatic metadata edits are withheld rather than applied to the wrong title. The affected rows refresh without automatically re-comparing both libraries.

### Read-only live diagnostic

1. Compare libraries. Select exactly one movie with one media file (use All compared items if needed).
2. Click **Test destination**; connect destination storage if necessary.
3. Click **Check destination**. It checks live Plex access, the expected destination path, file size, library recognition, and date added/watched status. Check **Verify original file checksums** only when you want to stream both selected originals. No files or metadata are modified.

### Full live transfer acceptance test (opt-in)

Create separate movie libraries named **PlexBridge Test** on each server, in folders named **plexbridge-test** that do not overlap other Plex libraries. Use a small, legitimately owned or synthetic movie fixture (100 MiB maximum) with an accessible external SRT and a known date added and watched state. Destination test library and its SMB folder must initially be empty. Connect that dedicated SMB folder. Compare, select the fixture, open **Test destination**, expand **Full live transfer test**, and run it after confirming. It uses the real transfer job, checks the initial media/SRT copy, Plex recognition, date and watched metadata, a fresh comparison, SHA-256, and a repeat transfer that must skip every file. The test deliberately retains its fixture at the destination; clear the dedicated test folder yourself before another first-copy test. Production libraries are rejected by the preflight checks. Test execution requires a running PlexBridge instance with live server access. A test cannot pass if any required stage is missing, fails or times out. Unit tests do not replace this live test.

### Background comparisons and metadata repair

Normal **Compare libraries** now runs on the PlexBridge host in the background.
You can leave the tab or reload it; an active comparison blocks idle expiration
and sign-out until finished. The status shows actual work phases and record
counts. The next comparison still reads both fresh Plex library inventories
(including new/removed records and watched/date changes), then reuses previously
retrieved movie details whose Plex listing and change marker have not changed.
The detail cache expires after 15 minutes and is invalidated after transfers and
metadata edits. **Refresh all Plex metadata (ignore temporary cache)** in Advanced
comparison settings bypasses this cache. Neither mode opens movie files unless
you explicitly select byte-for-byte verification.

The latest completed comparison is saved per Plex account for 30 days in
`~/.local/state/plexbridge/comparisons.sqlite3` (override the dedicated directory
with `PLEXBRIDGE_STATE_DIR`). It contains library records, titles, paths and
comparison results, not Plex tokens or SMB credentials. The directory and
database are owner-only on Unix. If the session is gone or PlexBridge restarted,
sign in to the same Plex account to recover a dated read-only snapshot.
Ordinary Plex-library comparisons refresh automatically after sign-in, using
the existing metadata cache rather than reading the media files. Selection and
transfers become available when the new live comparison finishes. The results
section shows the refresh status; if it fails, use **Refresh comparison** there
to retry. Exact comparisons (including photos) require reconnecting storage
folders and explicitly refreshing, so PlexBridge does not silently start a
whole-library checksum pass. Old storage connections and authorization are not
restored. An active comparison itself cannot survive a PlexBridge process
restart.

Click a movie title in a live comparison to see its poster thumbnail, release
date, genres, film certification, viewer/critic ratings, synopsis and first five cast members
with character names when available. Details come from that movie's Plex
metadata, not a direct IMDb API. Rating sources are labeled (IMDb, Rotten
Tomatoes, TMDb or unspecified), and unavailable fields are identified as such.
Use **View on IMDb** when a valid IMDb title ID is present. Movie details load
only on demand and are briefly cached in the current browser session.

When a matched movie's date added or watched status differs, click its
**Sync metadata** link to immediately update just that movie on the destination.
No checkbox selection or file copy is required. Existing movie/file selections
are retained (except a selected file that Plex no longer reports); any already
reviewed copy plan must be reviewed again. The row refreshes and the results
area reports whether the metadata was verified. Unconfirmed or ambiguous
matches do not offer this action.

To repair movies already copied, choose **Date added / watched status differs**,
click **Select all results**, then **Copy date added & watched status only**.
PlexBridge updates matched destination records without transferring movie or
subtitle files. After copying, it verifies destination recognition against the
published file paths, retries failed date/watched edits within a bounded window,
and checks affected records again during reconciliation. It does not report a
metadata edit as verified until a fresh Plex API response contains the original
Unix timestamp and expected watched/unwatched state. If a Plex server rejects
or ignores an edit, the log identifies the field that failed verification.
Merged or ambiguous records are not automatically edited. PlexBridge does not
modify the Plex SQLite database directly; actual server acceptance and the
Plex Recently Added view still require a live test on the destination.

Run the regression suite after installing requirements:
`python -m unittest discover -v`. The background comparison, cache invalidation,
account isolation and metadata retry tests use synthetic Plex records and local
SQLite, not a live Plex server.

### Check for updates

When PlexBridge is running from a Git clone of
`https://github.com/blawson75/PlexBridge.git` using `python app.py`, open the
local application (or its local SSH-tunnel URL) and click **Check for update**
near the top. The header shows the running Git revision. The button checks the
currently checked-out branch, not an unrelated release branch. If a newer
revision is available, confirm installation. PlexBridge downloads the revision,
tests it in a temporary worktree, and uses a fast-forward-only Git merge.
The browser waits until the new process reports the expected revision and
then refreshes automatically. Sign back in to Plex after restarting.

Updates are available only at the loopback address and are blocked while
comparisons, file transfers, metadata operations, or playback previews are
active. Local edits, untracked files, a diverged branch, an unrelated Git
origin, or a failed startup test prevent installation. An installation that
changes Python requirements creates and verifies a separate virtual environment
under the ignored `.plexbridge-runtime/` directory, leaving the previous
environment unchanged. Keep this directory if it contains the active runtime.
No sudo or system package changes are made. For ZIP installations or an
externally managed Flask/WSGI launch, update/restart manually instead. The first
installation of this feature itself requires a normal Git pull and restart.

The standalone server remains loopback-only, with default port 8765; optionally
set `PLEXBRIDGE_PORT` to a different local port before launching.

### Sort your comparison results

New comparisons start sorted A–Z by movie/video title, track name, or photo
name. Click the title heading to reverse the sort. In either server column,
click **Added date** to sort newest to oldest; click it again for oldest first.
Click **Size** to sort by total reported media size. Unknown or missing added
dates appear last in either direction. Ties are automatically sorted by title.
Sorting is applied to all filtered results before pagination and does not change
which movies or versions are selected. The table starts with 10 rows per page;
choose another page size or All using the Rows per page control.

### Follow a transfer

The transfer section shows the current phase, current file and overall work
progress bars, and counts of planned media items ready at the destination.
Newly transferred items and verified identical items are counted separately.
A movie with multiple selected media files counts once, after all selected
media files are copied or verified identical; subtitles are counted separately.
The bars measure file processing, not Plex scan or metadata completion. You
can hide the progress dialog and continue to follow the same active transfer
on the main page, or reopen details using View transfer details.


### Reviewing possible incorrect movie matches

The comparison table shows each Plex server's own movie title in its server column and explains the match evidence in the Status column. Plex can assign the same movie identifier to unrelated files. If the comparison detects conflicting descriptive filenames or explicit release years without corroborating file evidence, it flags **Possible incorrect match** instead of offering file or metadata copies. This check uses the existing Plex inventory only; it does not hash or scan every movie. Renames and alternate-language titles may still require human review.

Use **Review possible matches** to find flagged rows. Preview both files or check their movie details before choosing **Same movie** or **Not the same movie**. The first confirms the pair; the second splits the row into separate source and destination movies without modifying Plex. Decisions are stored locally in the account-scoped comparison database, for those servers and libraries and the specific Plex record identities/media paths and sizes. They apply in either transfer direction and expire automatically if a record's identity or media parts change. If a file is incorrectly identified in Plex, correct its match there and refresh the comparison. Use SHA-256 verification for a selected pair when you need proof of identical bytes; different encodes of the same movie need not share a checksum.
