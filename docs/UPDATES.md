# FDGCast update feed: website handoff

Companion checks its saved HTTPS Hub at startup, when pairing changes, daily after success, and hourly after a failed check. Connections → Updates offers a manual check. These are public metadata requests; pairing codes and platform credentials are not sent.

Serve `/fdgcast/releases/latest.json` directly with HTTP 200, `Content-Type: application/json` and `Cache-Control: no-cache`. No authentication or redirect is allowed. Upload and verify the installer first, then publish the manifest. Keep older release files available.

Required fields: `schema_version: 1`, `version`, `platform: windows-x64`, and `download_url`. Current releases must also declare `min_obs_version: 32.2.2` and `tested_obs_versions: [32.2.2, 33.0.0]` as strings. Use the actual minimum and tested versions for future releases. Plain-text notes may contain at most 16,000 characters; the complete JSON must remain under 64 KiB. Version strings use major.minor.patch and supported preview/beta/rc suffixes.

FDGCast 1.0.11 checks the connected OBS WebSocket server's `GetVersion` response. Download links are enabled only when OBS meets the manifest minimum. Unknown, disconnected, malformed, or older OBS versions do not receive an enabled download link. Version information is refreshed for each connection, so switching or reconnecting OBS invalidates the old compatibility decision. Missing metadata falls back to the package's OBS 32.2.2 floor; a manifest cannot lower that floor. A future release can raise its requirement.

**Older FDGCast clients ignore these new compatibility fields.** Always begin notes with “Requires OBS Studio 32.2.2 or newer on Windows x64,” and display the same requirement on the website. Do not claim that changing a JSON field blocks downloads in old executables. The updater remains informational and manual; it does not run installers or silently restart anything.

Approved links use the saved Hub hostname or the official `https://github.com/Dakotalamb/FDGCast/releases/` and legacy `ForgeCast/releases/` paths. A website on another hostname should link to the Hub's public download endpoint. Signed external storage URLs are not supported. SHA-256 and file size belong in published metadata for independent verification; Companion does not itself download or verify installer binaries.

Generate the website handoff from a successful installer build:

```sh
python packaging/build-website-handoff.py --installer /absolute/path/FDGCast-1.0.11-win-x64-setup.exe --out /absolute/path/handoff
```

The archive contains an upload tree with the exact installer, a checksum file, ready-to-serve metadata, website instructions, and release copy. Its URLs are planned publication paths, not a claim that those files are already live. Do not invent a public GitHub release URL for a candidate that has only been built as an Actions artifact.

Acceptance checks: the download and manifest must return 200 without login; byte count and checksum must match; an older FDGCast version must show the new notice and explicit OBS requirement; a current updater connected to older OBS or with OBS unverified must hide download links; a compatible connected OBS must enable them. Recheck after OBS reconnects. Review release notes before public promotion.
