# FDGCast 1.0.9 candidate

Fixes a rendering regression introduced by the optional Classic Preview Dock in 1.0.8.

The earlier handoff temporarily made the OBS editor a top-level window and then moved it into an initially floating dock. The preview could lose rendering and leave black or stale UI content. The new handoff registers an already-parented custom dock first, transfers only the editor layout item, and keeps native parent widgets for the display. Disabling Classic Preview restores the editor directly to the main window.

The regression test captures actual desktop pixels with a known red scene before and after the handoff. It reproduced loss of rendering in 1.0.8 on OBS 32.2.2 and 33.0.0. The corrected build must retain rendered pixels through three docking, floating, Studio Mode and restoration cycles on both versions. It also checks that the preview native surface was not destroyed. Test screenshots are retained in CI artifacts.

Includes the 1.0.8 WebSocket recovery improvements and diagnostics. The original stream-start reconnect report still needs verification on the affected computer.

Close OBS and Companion before installing. Enable the preview with Tools → FDGCast: Classic Preview Dock. This is a test candidate; the automatic update feed is unchanged.
