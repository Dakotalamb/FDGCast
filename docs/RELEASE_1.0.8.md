# FDGCast 1.0.8 candidate

- Adds the optional **Tools → FDGCast: Classic Preview Dock**. It moves the existing OBS editor and source toolbar into a movable, floating dock, keeping OBS's interactive source editing, menus, scaling and Studio Mode. Uncheck the tool to restore the editor to the main window. OBS retains the dock layout across restarts. No extra preview renderer or capture is created.
- Serializes WebSocket connection attempts so automatic recovery and manual pairing cannot replace each other's handshakes.
- Keeps the WebSocket reader alive when an event consumer raises an exception, and subscribes only to the scene and output events FDGCast uses.
- Closes an unresponsive socket after three consecutive unanswered requests (allowing temporary encoder startup delays) so saved-connection recovery can reconnect.
- Shows a safe connection failure reason or WebSocket close code in Companion's OBS connection settings.

The reported streaming reconnect loop is not yet confirmed fixed on the affected computer. No user log has been supplied for this incident. This candidate addresses identified transport failure paths and adds diagnostic information.

The preview host relies on OBS's private widget names, checks the layout before moving it, and refuses unfamiliar layouts. It reuses OBS's editor rather than copying a historical implementation. Close OBS and Companion before installing a candidate.

Validation is tracked in GitHub Actions. Windows compilation, OBS 32.2.2 and OBS 33.0.0 frontend checks must pass before this candidate can be treated as installable. The frontend checks exercise the original preview widget, docking, floating, Studio Mode and restoration. They do not replace a hands-on check of every transform gesture or the affected streaming setup.
