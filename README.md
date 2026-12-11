# PlexBridge 0.1.0 — experimental local GUI

Single-user browser app for comparing two Plex movie libraries and copying media without overwrites. Python 3.11+; Flask and PlexAPI. No LLM required.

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
3. Select rows, preview. Review all copies, skips, conflicts and warnings. Approve only if correct. Existing different versions are intentionally not copied automatically. Renamed exact movie duplicates are searched across the destination mount for missing titles. SRT files are matched by movie stem and suffix, and compared independently at the associated destination path.
4. Wait for the destination Plex scan, then merge selected collection memberships. This is a separate confirmed action. Ordinary collections only; artwork, descriptions and smart rules are not migrated. Reverse direction using Swap and compare again.

## Status / known limitations

Experimental source package, not production release. Core dependency-free tests and syntax check pass. Flask/PlexAPI installation and live integration could not be tested in the build environment because packages are absent and network access is unavailable. GDM discovery, API integration, collection operations and browser workflow need live acceptance testing. No real server was contacted. No automatic deletions or overwrites. No direct remote file protocol, persistent server configuration, persistent checksum cache or durable queue, FFprobe, scheduled sync, full collection artwork transfer, or automatic bidirectional job yet. Quick comparison includes Plex IDs, editions, sizes, resolution, codec, subtitles by suffix/size, summaries and membership. Exact comparison hashes movie and SRT contents. No automatic conflict replacement. Duplicate discovery is not indexed and can be slow. Jobs are memory-only; do not stop the process during transfer. Do not change mounts or files while a preview/job is active. Use test media first. GUI uses Flask rather than proposed FastAPI/Vue to minimize setup dependencies.
