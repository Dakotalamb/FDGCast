# FDGCast 1.0.11

Requires OBS Studio 32.2.2 or newer on Windows x64. The native module is built against the OBS 32.2.2 API. Native UI and rendering checks cover OBS 32.2.2 and 33.0.0.

- Update metadata now carries the minimum OBS version and tested versions.
- Companion checks the connected OBS version before enabling update download links. An older or unverified OBS version shows instructions instead.
- The OBS Control dock applies the same download decision and displays the requirement.
- Installer welcome text states the OBS requirement.
- Includes the Classic Preview Dock with native OBS editing controls, the preview rendering correction, a resizable/scrollable FDGCast Control dock, and improved WebSocket recovery and disconnect diagnostics.

Close OBS and FDGCast Companion before installing. Existing settings are preserved. Nothing installs automatically.

Earlier FDGCast updaters do not understand OBS compatibility metadata. Website publishing must retain the requirement in plain-text release notes and beside every download button. New fields cannot retrofit enforcement into an already-installed older executable. The original stream-start reconnect report still needs verification on the affected PC; recovery improvements are not a guarantee that every disconnect cause is resolved.
