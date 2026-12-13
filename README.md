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

**Development status:** Local FFmpeg remuxing and transcoding are implemented on the development branch; live playback testing is pending. Auto preview tries direct playback, H.264/AAC remux (video only), Plex transcoding, and local FFmpeg transcoding. Local previews stream authenticated original media from Plex, produce fragmented MP4 (H.264/AAC) or MP3, and do not modify original files. At most two local preview processes are permitted per application process. Streaming previews may not support seeking; pipe-based input may not work for every container. FFprobe-based metadata inspection remains pending. If FFmpeg is absent, local preview modes are unavailable. Check the application terminal for preview startup and HTTP diagnostics.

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

## Direct SMB transfers (development branch)

Install the updated requirements with `python -m pip install -r requirements.txt`. The `smbprotocol` package supplies `smbclient` (Python module, not the command-line utility). No CIFS mounts or sudo required. In Preview File Transfer, enter the destination SMB hostname/IP, share, optional library-relative folder and SMB credentials. The destination folder must represent the selected Plex library location. Existing sample files and a temporary write probe verify the mapping. For an empty library explicitly confirm the mapping. SMB signing is required. Credentials and connections are session-only; use a trusted local or encrypted connection to PlexBridge. Source originals are streamed from Plex, checked for expected length, written to a temporary destination file, read back for SHA-256 verification, checked for identical files within the selected destination root, and published using no-replace SMB rename. Duplicate checks occur during execution, not during dry-run. External adjacent SRT subtitles for movies can be transferred through native SMB source read access. The connection wizard guides the user through destination write access followed by source read access; the user can explicitly opt out of external subtitles. XMP sidecars and exact-checksum comparisons still require mounted storage. Single-location libraries only. Automatic SMB mapping discovery tries bounded share/folder candidates derived from the selected library path on an owned Plex server's advertised private IPv4 address. Enter storage credentials, then select a verified mapping if several match. Advanced settings remain available for separate storage hosts, arbitrary share aliases, empty libraries and failed discovery. This does not enumerate all SMB shares or NFS exports. Live NAS testing is pending.

### Storage permissions
Grant the specific storage account or authorized group access; never grant Everyone write permissions for PlexBridge. Source: list and read. Destination: list/read, create subfolders/files, write, rename and remove temporary files. Both SMB share and filesystem ACLs must allow the required operations, including on existing subfolders. The wizard tests temporary directory/file operations at the destination root; this cannot guarantee permissions on every nested folder. If cleanup permission is denied, a uniquely named `.plexbridge-probe-*` temporary directory may remain and require administrator cleanup. The application never changes ACLs. Diagnostics distinguish recognized authentication, access, missing-path and connectivity failures; ambiguous errors remain generic. Live NAS verification pending.
