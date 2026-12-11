# PlexBridge v0.2.0 migration requirements

Status: accepted requirements; not a release or evidence of implementation.

- Official Plex hosted PIN login; never ask users to extract tokens.
- Discover authorized servers across multiple accounts; keep tokens server-side.
- Separate media-storage authorization from Plex authentication. Offer guided folder selection and validated mappings.
- Preserve existing verified-copy, subtitle, comparison and collection behavior.
- Provide independent opt-in migration switches for watched state, date added, descriptive metadata, field locks, selected posters/backgrounds, and collection metadata/artwork.
- For watched state, map explicitly authorized source and destination profiles. Default to adding watched marks only; mirroring unwatched state requires separate confirmation. Never imply that marking watched reproduces historical playback events or timestamps.
- Preserve original addedAt through PlexAPI editAddedAt when supported; reload and verify the value, report unsupported server behavior.
- Match by external IDs and edition, skip ambiguous matches, wait until destination indexing completes. Do not depend on whether a media file was copied or skipped.
- Preview all metadata changes, including existing destination values. Require explicit approval before replacing destination metadata or artwork.
- Transfer artwork bytes from the authorized source server to destination; never expose token-bearing URLs to browsers/logs.
- Do not modify Plex databases directly. Do not delete source files or overwrite destination media.
- Before LAN deployment, isolate sessions and credentials, restrict storage roots and server endpoints, and require application authentication. The existing loopback-only baseline is not a multi-user production deployment.
- Add mocked tests and live read-only smoke tests; owner approval required for live writes.
