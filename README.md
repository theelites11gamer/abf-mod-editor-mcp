# abf-mod-editor-mcp

An [MCP](https://modelcontextprotocol.io) server that lets an AI coding assistant (Claude Code, Codex, Cursor, anything that speaks MCP) drive the official **Abiotic Factor Mod Editor** — the free Unreal-based editor Deep Field Games ships through the Epic Games Launcher.

With it, the assistant can open a mod, read and edit item/recipe/buff rows, create new rows copied from base-game ones, build Blueprint graphs from a node list, compile and read the errors, look at the editor through per-window screenshots, click and type in it, load a map, run Play In Editor, read the player's state, and check a mod against the same Blueprint filter the upload audit enforces — all from a chat.

Pure Python, no packages, Windows only (the editor is Windows only). Not affiliated with Deep Field Games, Playstack or mod.io.

New to this? There's a step-by-step setup and usage guide on mod.io: [Use an AI assistant with the Mod Editor (MCP setup guide)](https://mod.io/g/abiotic-factor/r/use-an-ai-assistant-with-the-mod-editor-mcp-setup-guide).

## Requirements

- Windows 10/11
- The Abiotic Factor Mod Editor installed from the Epic Games Launcher
- Python 3.9 or newer on the PC (the editor's own Python is used inside the editor; this one runs the server)
- An MCP client. Claude Code is registered automatically; others get a command to paste.

## Install

```bash
git clone https://github.com/theelites11gamer/abf-mod-editor-mcp.git
cd abf-mod-editor-mcp
python install.py
```

`install.py`:

1. Finds the Mod Editor through the Epic Games Launcher's install manifests (every install has a different random folder suffix, so nothing is hardcoded). If it can't, set `ABF_EDITOR_ROOT` or put `{"editor_root": "..."}` in a `config.json` next to `server.py`.
2. Puts a small startup hook in `Documents\UnrealEngine\Python\` (`init_unreal.py` + `abf_mcp_startup.py`). Every Unreal editor runs that file at startup; the hook checks the engine build tag and does nothing outside the Mod Editor. If you already have an `init_unreal.py`, the hook is appended as a marked block and your file is backed up.
3. Registers the server with Claude Code at user scope (through the `claude` CLI when it's on PATH, otherwise by adding it to `~/.claude.json` with a backup). `--no-register` skips this and just prints the command for other clients.

Then **restart the Mod Editor** and start a **new** Claude Code session. Ask it to call `editor_status`.

Remove everything with `python install.py --uninstall`.

## What the hook does

The editor's Python plugin has a "remote execution" mode (UDP discovery on 239.0.0.1:6766, loopback only, then a TCP command channel the editor opens back to the client). It's compiled into the Mod Editor but off by default, and the setting doesn't survive in the editor's config file. The hook switches it on at runtime for that session and also starts a tiny **file bridge** (`%LOCALAPPDATA%\abf-mod-editor-mcp\bridge`) as a fallback for when a modal dialog blocks remote execution or another client holds its connection. A server started by a packaged app, such as the Claude desktop app, may be looking at another copy of that folder: see the last of the working notes.

The server uses remote execution first and the bridge second, opens a fresh connection per command (so it can share the editor with other tools), and reports a command that was sent but got no reply instead of retrying it.

## Tools (46)

| Group | Tools |
| --- | --- |
| Status and launch | `editor_status` (call first: reachability, open mod, map, unsaved packages, the Play In Editor settings the next session will use, editor version, the editor's memory, whether an upload is running, which chat drove the editor last), `launch_editor` (through the Epic Games Launcher, which signs the editor in; says so when the editor stays at its sign-in window), `open_mod` (drives the picker's Browse… dialog, since the command line can't open a mod), `close_editor` (after checking that nothing is unsaved, no upload is running and the editor answers; dismisses the exit-time crash box), `restart_editor` (close, launch, open a mod: the way to switch mods, or to check what really saved to disk) |
| Python | `run_python`, `evaluate_python`, `run_python_file` (`args` → the `ARGS` dict inside the script) |
| Mod data | `list_mods`, `list_mod_templates`, `find_assets`, `get_row`, `set_row` (plain values, Python expressions, or whole export text), `create_row_asset` (any of the 72 `*ModRowAsset` classes, optionally copied from a base-game row or another mod row), `delete_asset`, `save_assets`, `validate_assets` |
| Base-game data | `get_game_row` — list or read any row the game exposes through its `<Kind>HandleFunctionLibrary` (gear_item, weapon_item, recipe, buff_debuff, npc, pet, trait, …) |
| Blueprints | `build_graph` (node list → graph, every pin checked against the editor; `merge` links new nodes to a graph's existing ones), `discover_pins` (the real pins of any node), `paste_graph` (clipboard T3D → graph, then checks what arrived), `compile_blueprint` (reports the compiler's errors; a Blueprint with errors isn't saved), `inspect_blueprint` (parent, variables, graphs, every reference, errors, nodes and pins), `export_t3d`, `t3d_errors`, `blueprint_filter_check`, `restore_asset` (put an asset's file back from a copy and reload it: every `clear` makes one first) |
| Window | `open_asset`, `close_asset`, `editor_windows` (with the open menu and other popups on request), `editor_screenshot` (one editor window, returned as an image, works in the background), `editor_click`, `editor_keys`, `editor_menu` (open a context menu or dropdown and get its picture), `editor_drag` (wire a pin to a pin), `close_editor_window` |
| Map and play | `load_map`, `play_in_editor` start/stop, with a net mode (standalone, listen server, or a dedicated server plus clients) and client count, `pie_info` (players, pawns, locations, chosen pawn properties), `console_command` (editor or game world), `test_world` (the saved worlds Play In Editor loads: status, copy one aside, put a copy back) |
| Menus | `add_variable` (a Blueprint member variable, through the Set node's context menu), `override_function` (a parent function or event, through the Override menu), `run_asset_audit` (the editor's own Asset Audit, from the toolbar's flask menu) |
| Release | `check_upload` (offline pre-upload check, with an ignore list for references known to be fine), `read_editor_log` |

### Safety rails built in

- Refuses to edit, save, delete or T3D-export anything under `/Game` (base content). Exporting a base-game Blueprint has crashed the editor.
- Screenshots capture one editor window, never the desktop.
- Keys and text are only sent while the editor is the foreground window. A menu closes when a window is focused, so clicks and keys meant for one (`window='popup'`, `keep_menu`) are sent only when the editor is already in front.
- Select-all, Delete and Paste are sent only while the exact window they are meant for is in front, not just any editor window: the same keys in the level editor would select and delete the map's actors. `editor_keys` checks its first key the same way, and says which window is in front when it isn't the one named.
- `clear` empties one named graph (the Event Graph unless `graph` says otherwise) and only when that graph's tab is the one showing. With another tab showing, nothing is deleted. Before it deletes, the asset's file and the graph's nodes are copied to `exports/backups/`; `restore_asset` and `paste_graph` put them back.
- `close_editor` and `restart_editor` refuse while a mod.io upload is running (the Upload Mod window is open, or the log shows a submission with no end yet), while packages are unsaved, and while the editor doesn't answer. `force=true` skips the first and the last.
- `play_in_editor` copies every test world aside before a Play when it has changed since its last copy (Play saves the world as it starts). `test_world` restores one.
- One tool drives the editor at a time across every chat on the PC, and a tool's reply says when another chat drove the editor in the last five minutes.
- `delete_asset` deletes one asset per call: a delete loop crashed the editor.
- Nothing uploads to mod.io. You do that in the editor.
- Nothing signs in for you. When the editor stays at its "Logging In" window, the tools say so and leave that window alone.

### `check_upload` and `blueprint_filter_check`

The editor's **Upload Mod** zips the whole project folder and mod.io rejects some of what ends up inside (for instance any `.md` file, reported only as "Unknown ApiError"). The cloud cook then recompiles Blueprints without the editor-only assets, so a reference to something that exists only in the editor fails there. `check_upload` scans the folder for both, using the file lists in `data/` (names only, from game/editor version 1.5; see `data/make_editor_list.py`).

The upload's Asset Audit checks every function call, event, variable and event dispatcher in a mod's Blueprints against Deep Field's filter rules. `blueprint_filter_check` asks the editor for those same rules, with its `ABF.BlueprintFilter.DumpClass` console command, and names each blocked reference and the node it's on, before you find out one upload at a time. Nothing is downloaded, so the answer always matches the audit in your editor. This was compared with the real audit on test Blueprints and on a real mod, and the results were the same. The audit reads the nodes, not the compiled code, so an unconnected blocked call still fails it.

Neither replaces the editor's own checks; they catch the common failures early.

## Building graphs

Python can't create Blueprint nodes in this editor, so nodes go in as clipboard text (T3D). `build_graph` writes that text for you from a short list:

```json
{
  "asset_path": "/MyMod/Blueprints/BP_MyActor",
  "nodes": [
    {"id": "begin", "type": "event", "owner": "/Script/Engine.Actor", "function": "ReceiveBeginPlay"},
    {"id": "say", "owner": "/Script/AbioticFactor.AbioticFunctionLibrary", "function": "AbioticLog", "args": {"LogMessage": "Hello"}}
  ],
  "links": [["begin.then", "say.execute"]],
  "paste": true,
  "compile": true
}
```

`AbioticLog` writes to the game's log. `PrintString` is compiled out of this Test editor and of the game, so it shows nothing.

It never guesses a pin. Each kind of node is first pasted bare into a throwaway Blueprint outside your mod, which is never saved and is deleted straight away, and the pins the editor allocates are the ones used. Answers about game and engine classes are kept in `data/node-templates.json`, so the next request for the same node is instant. A wrong pin name is an error that lists the real ones. After pasting it reads the Blueprint back and reports any node or link that didn't arrive.

The result also lists anything the upload filter would block. For nodes `build_graph` has no type for, `raw` takes a node class and properties, as `Key=Value` lines or an object whose values are written as given (so a string property keeps its quotes). `paste_graph` does the same pasting and checking for T3D you already have.

### Adding to a graph that already has nodes

A paste can't link to nodes that are already in the graph, so `build_graph` with `merge: true` re-pastes them: it exports the graph, clears it, and pastes its existing nodes together with the new ones, links included. A link may then name an existing node by the name `inspect_blueprint` shows:

```json
{
  "asset_path": "/MyMod/Blueprints/BP_MyActor",
  "merge": true, "paste": true, "compile": true,
  "nodes": [
    {"id": "more", "owner": "/Script/AbioticFactor.AbioticFunctionLibrary", "function": "AbioticLog", "args": {"LogMessage": "and again"}}
  ],
  "links": [["K2Node_CallFunction_12.then", "more.execute"]]
}
```

Existing nodes come back under new names, reported under `merge.renamed` (the deleted originals linger until garbage collection, and a pasted node whose name is taken gets renamed), and keep their positions and links; new nodes are laid out below them. The disabled placeholder events a new Blueprint comes with (the greyed-out BeginPlay, Tick and overlap hints) are left out. Before anything is cleared, the existing nodes are written as clipboard text to `exports/merge/<prefix>-before.t3d`, which `paste_graph` with `clear` puts back. Without `paste` it's a dry run that reports what would change. `graph` picks the graph (default `EventGraph`); its tab has to be showing, and nothing is deleted until a marker paste proves it is.

Limits: a function's entry and result nodes can't be re-pasted, so links to them are lost and listed under `merge.links_to_rewire` (wire those in the editor); a graph holding a Timeline or a collapsed graph can't be merged; the emptied graph is compiled before the paste when custom events are involved, so their names survive; the whole graph lands centred on the paste point, so it may move.

### What the menus allow that Python doesn't

The editor's Python can't add a member variable or override a parent function, and the real Asset Audit (the upload's first check) only runs from the toolbar. Its menus can do all three, and a menu is a popup window of the editor's own, so the server opens it, looks at it and clicks it:

- `add_variable` pastes a Set node for a variable that doesn't exist yet, right-clicks its title and picks "Create variable" (the pin's type becomes the variable's), then removes the node and compiles. `cat` and `obj` are as for a custom event parameter; `array=true` for an array.
- `override_function` hovers the Functions header of the My Blueprint panel, which shows the Override button, opens it and types the name as the list shows it: a native function by its display name with no spaces (`CanJumpInternal` is `CanJump`), an event without its `Receive` prefix (`ActorEndOverlap`), a Blueprint parent's function with spaces (`Activate Ragdoll`). All three forms are tried, then shorter starts of the first; a single match is picked, several are reported with the menu's picture so `downs` can choose. `list_only` returns the picture of the whole list.
- `run_asset_audit` opens the flask menu, picks "Audit mod assets", waits for the completion line in the log and returns the errors, warnings and a summary. It closes the Message Log the audit opens.

These depend on the default window layout at 100% scaling (scaled by the monitor's UI scale) and on the menus the editor shows today; each reads the Blueprint or the log back to confirm, and says what it saw when it couldn't.

## Working notes

- Mod row assets are `PrimaryDataAsset`s; `row_name` defaults to the asset name and the game adds the mod prefix at runtime.
- Paste in passes: custom events must exist and be compiled before anything calls them, or the calls are dropped. `build_graph` resolves a Blueprint's own functions by building its throwaway Blueprint as a child of the one you name, so the same rule applies there.
- The editor drops every link of the last node in a paste. `paste_graph` and `build_graph` end each paste with a small comment node so that's never a real node; it's safe to delete.
- Pasted nodes can't link to nodes already in the graph. `build_graph` with `merge` re-pastes the graph's own nodes with the new ones to get round that; a function's entry and result nodes are the exception, so wire links to those in the editor, or with `editor_click` and `editor_keys`.
- A call to a function the Blueprint doesn't have, pasted as raw T3D, opens a Fix Self Context Function References dialog that blocks the editor. `paste_graph` reports it under `dialogs`; close it with `close_editor_window`. `build_graph` names the class instead, so it gets an error and no dialog. Deletes never run through the file bridge, because that can happen behind a dialog and has crashed the editor.
- A variable with an `owner` needs a target linked to its `self` pin. Leave the owner out for the Blueprint's own or inherited variables.
- A pasted copy of an event that already exists in the graph, including a greyed-out default one, turns into a custom event that nothing calls. The paste report lists these under `changed_class`; delete the old event first, or paste with `clear`.
- A pure function has no exec pins. If pasted T3D links some on one, the editor removes them and joins what led into the node to what came after it. That graph is right, so the paste report counts it as fine, with a lint warning and the details under `pure_nodes` and `joined_links`. If the joined link isn't there, it's under `missing_links` and the paste fails. An exec output can only hold one link, so a pure node's `then` joins to the first of several.
- `clear` first pastes a marker comment and reads it back, so its Ctrl+A and Delete can only happen with a graph focused, and only in the graph it was asked to empty: the marker has to land in that graph (`graph`, the Event Graph by default). On the Viewport tab the same keys would delete components, and on a function's tab they would empty the function.
- A new Blueprint opens on its Viewport tab and a widget on its Designer. `paste_graph` brings the Event Graph or Graph view forward when nothing arrives, using positions in the default window layout. For a function's graph, open its tab first.
- Where a paste clicks: the usual point past the greyed-out default events when the window shows only the grid around it, else the nearest spot of the graph panel that does (the grid is two greys; nodes and pin text boxes are lighter). A paste centres its nodes on the click, so the spot is looked for afresh before every paste; the report says where (`at`) and how (`spot`).
- T3D exports also hold deleted nodes and whole graphs the compiler generates. The tools count only live nodes in the graphs the Blueprint lists itself; `inspect_blueprint(include_deleted=true)` shows the rest.
- A T3D export is plain ASCII until the asset holds any other character, like a `°` in a text block. Then the whole file is UTF-16 with a byte-order mark. Read exports with `bpscan.read_t3d`, which handles both: read as UTF-8, a UTF-16 export parses as an empty Blueprint with no error.
- A new mod project can't be created from Python (the template system has no entry point). Do it in the picker: ITEMS tile → template → name → Create. `editor_screenshot` + `editor_click`/`editor_keys` can drive it.
- Loading a map opens the Message Log over the viewport; `close_editor_window("Message Log")` before Play In Editor.
- The editor runs commands on its game thread: keep scripts short, and never open a modal dialog from one.
- The Play In Editor settings (net mode, number of clients) are the editor's own: the editor saves them when Play starts, and they persist across restarts, so a dedicated-server test leaves the next session set up that way. `editor_status` shows them and `play_in_editor` sets them; a value set that way lasts for the session, and persists once a Play has started with it. The net mode is read from a text export of the settings object, since Python can't convert that enum.
- `close_editor` refuses while packages are unsaved, so no Save Content dialog can block the exit; the editor often shows a crash box at the very end of exiting (no data is lost), which it dismisses, then waits for the process to be gone (a process snapshot, not `tasklist`, which shows nothing from some sandboxes) before `restart_editor` launches again, so two editors never overlap.
- Starting the editor: it signs in to mod.io before it opens the Mod Browser. `launch_editor` and `restart_editor` have the Epic Games Launcher start it, with the launcher's own link (`com.epicgames.launcher://apps/<namespace>%3A<item>%3A<app>?action=launch&silent=true`, made from the ids in its install manifest). The launcher puts a sign-in code on the editor's command line, and the "Logging In" window closes by itself: within two seconds, as fast as mod.io answers, or in four when mod.io no longer accepted the saved sign-in and it had to be renewed (both seen on 1.6.0). Up to 2.7.2 the exe was started directly, without such a code. With a saved sign-in that mod.io refused (a 401 in the log) it then stayed in that window, where "Login with Epic Games Store" only logged `missing auth parameters`, and the tools still answered "started and reachable". Now a tool says so once the window has been open for 20 seconds; Cancel in it quits the editor. Without the launcher, or for an editor none of its manifests is about (a copy named by `ABF_EDITOR_ROOT`), the exe is still started directly, and the answer says that and why.
- How long a start takes here: 1 to 20 seconds until the launcher starts the process, then 8 to 11 until the Mod Browser is open. A whole `restart_editor` that opened a mod took 54 seconds, 15 of them for the old editor to exit. When no process appears within the wait, the tool says to look at the launcher (it may be signed out, updating or asking something) and doesn't start the exe instead: the launcher may still be on its way, and two editors would overlap.
- Menus (a node's context menu, a toolbar dropdown, the Override list) are untitled popup windows of the editor's own, and they close the moment another window is focused. `editor_menu` opens one and returns its picture; `editor_windows` lists them with `include_popups`; `editor_click` with `window='popup'` (image pixels of that picture) or `keep_menu=true`, and `editor_keys` with `keep_menu=true`, act without focusing first. Escape closes a menu.
- A float pin is `real` with sub-category `double` in this engine. A custom event parameter or an `element` with cat `real` (or `float`, `double`) is written that way; written as `real` alone, it compiled as the wrong type ("Array of Floats").
- A literal (`args`) on a reference pin is the path of the object or class: `/Script/Engine.Pawn`, `/Game/Folder/T_Icon.T_Icon`, a Blueprint's class as `/Game/Folder/BP_Thing.BP_Thing_C`. An object, class or interface pin holds the object itself (`DefaultObject` in the pin's text). A soft object or soft class pin holds only the path, as text (`DefaultValue`), which is how the editor exports one. Versions up to 2.7.0 wrote a soft pin's literal as an object too. When the editor found that object at paste time (always for a native class like `/Script/Engine.Pawn`), the compiler refused it: `NewDefaultObject '<path>' specified on object pin '<pin>'`. When it didn't (seen with `/Game` assets in a freshly started editor), the paste dropped the literal without a message and left the pin empty.
- A path in pasted text (a literal, or the class, struct or type a node names) is looked up only among the objects the editor has loaded, and a paste loads nothing. Before 2.7.2 a literal naming an asset nothing had loaded yet in that editor session was dropped without a message, on hard pins too: a sound, texture or class pin was left empty and the Blueprint still compiled, and a Spawn Actor or Add Component node lost its class before its pins could be read. Now `build_graph`, `discover_pins`, `paste_graph` and `add_variable` load every asset and class path they are given first (`loaded_first` in the reply; a level is never loaded this way), `build_graph` stops at a path the editor has no object at, and after a paste it checks that every literal it wrote is on its pin (`missing_literals`: the paste fails, and nothing is compiled). A Spawn Actor or Add Component node read without its class is an error and is never kept in `data/node-templates.json`.
- An `event` of a class the Blueprint's parent doesn't descend from is refused before anything is pasted: the editor would turn it into a custom event with no parameters. Earlier versions cached that result and served it to later builds; such entries are dropped from `data/node-templates.json` now, and a probe whose node came back as a different class is reported as an error and never kept.
- Probes (`build_graph`, `discover_pins`) don't run while Play In Editor is running: the throwaway Blueprint's window can't take the paste then.
- The throwaway Blueprint's asset-registry entry can outlive its object under `/Engine/Transient`; each probe sweeps stale `BP_McpProbe*` entries, so they don't pile up.
- A paste goes to the graph tab that is showing. On a function's tab the editor drops event nodes; the report names them and says to bring the Event Graph forward.
- `compile_blueprint` takes the compiler's lines for that asset by the file name in the log, so a Blueprint whose name contains another's (BP_Door, BP_DoorFrame) no longer collects the other's messages.
- A key for `editor_keys` is a letter, a digit, a punctuation character (`; = , - . / [ \ ] '` and the backquote) or a name (`enter`, `delete`, `f5`, `plus`, `numpad0`...). Before 2.7.0 a punctuation character was sent as its character code, which is another key: `.` pressed Delete, `-` Insert and `[` the Windows key.
- A custom event keeps the name the spec gives it. A node's pins are read by pasting it into a throwaway Blueprint that is a child of the one being built, and there the editor renames a custom event whose name the parent already has (to `CustomEvent`). Before 2.7.0 that name was copied into the final text, so rebuilding a graph with `clear` brought an event back as `CustomEvent` while the paste was reported as fine. Now the probe pastes a custom event under a name of its own, the spec's name always wins, and a custom event that still comes back under another name fails the paste (`renamed_events`).
- `clear` and `merge` copy first: the asset's file as it is on disk (`backup.file`, the last saved state) and, for `clear`, the graph's nodes as clipboard text (`backup.graph_text`, the graph as it is now, saved or not). `restore_asset(asset_path, backup_file)` puts the file back and reloads it in the editor, keeping the file it replaces; `paste_graph(file=<graph_text>, asset_path, clear=true, graph=...)` puts the nodes back. After Ctrl+A and Delete the graph is read back, and a delete that removed nothing stops before the paste. The newest 300 copies in `exports/backups/` are kept.
- `check_upload` and names that end in a number: a package file holds `T_Noise_1` as the text `T_Noise` plus a number, so reading its bytes for `/Game` references finds only the first part. Such a reference is matched against the packages of that name with a number: fine when the game has one, an error when only the editor has them, and a warning when the editor also has a package of exactly that name, since the bytes can't say which is meant.
- Test worlds: Play In Editor loads a saved world from `Saved\SaveGames\Editor\Worlds`, saves it again as it starts and keeps saving while it runs. Before a Play, `play_in_editor` copies each world to `%LOCALAPPDATA%\abf-mod-editor-mcp\world-backups` when no copy there has its present contents, so the first copy after someone else played holds their state. The newest 20 automatic copies per world are kept; copies made with `test_world(action='backup', label=...)` are never removed. `test_world(action='restore', backup=<name>)` copies the present world aside, swaps the folder and compares a hash of the whole folder; it refuses while Play In Editor runs.
- Memory: a Play session on a big map adds several GB that the editor keeps, and the editor dies when the PC's commit limit (RAM plus page file) is reached, which has happened in the middle of clearing a graph. `editor_status` shows what the editor holds and what the PC has left; it, `play_in_editor` and `clear` say when to restart the editor first (the editor above half the limit, or under 8 GB left).
- Several chats, one editor: every chat runs its own server process, and all of them reach the same editor. A named mutex lets one tool at a time drive it (mouse, keys, loading a map, closing); another waits up to two minutes (`ABF_MCP_LOCK_WAIT`, in seconds). `%LOCALAPPDATA%\abf-mod-editor-mcp\driver.json` records who drove last: `editor_status` shows it, and a tool's reply carries a note when another chat's server drove the editor in the last five minutes.
- `close_editor` reads mod.io's own log lines: `Beginning submission of mod ...` when a send starts and `Uploaded with status N` when it ends. A submission that began more than half an hour ago with no end logged is taken as over.
- A custom event parameter or an `element` of an enum type is cat `byte` with `obj` = the enum's path (`/Script/Engine.ECollisionChannel`).
- `run_python_file` runs the script in a copy of the console's globals, like the editor's own file mode, with `__file__` and `ARGS` set (`ARGS` is empty without `args`). Before 2.7.3 a script with `args` went through the file bridge only, so it failed with `file bridge is not running` whenever just remote execution was there.
- The file bridge and packaged apps: Windows gives a packaged app (the Claude desktop app, Python from the Microsoft Store) a copy of its own of a folder it makes in `%LOCALAPPDATA%`, and the programs it starts see that copy under the usual path. An editor started by the Epic Games Launcher runs outside that app and uses the real folder. So when a server inside the app made `abf-mod-editor-mcp` first, the two never meet there: `editor_status` shows `file_bridge: false` with a `file_bridge_note` that names the copy, and remote execution does all the work. Only the fallback is missing. To get it back, move what the copy holds into the real folder and delete the copy; from then on both sides share the real one, in both directions (checked). Do the moving from a program outside the app. The copies of the test worlds are in that folder too, and uninstalling the app deletes its copy.

## Testing

`python test_offline.py` needs no editor: filter rules, T3D parsing, paste checks, the graph builder, and starting and closing the editor (a fake one). `python test_client.py` speaks MCP to the server over stdio and exercises the read-only tools against the open editor. `--bridge` forces the file-bridge transport. `--row <mod row asset> <mod folder>` also edits and restores a row, creates and deletes a row asset, and runs the two checkers. `--graph <mod root>` builds, pastes and compiles a throwaway Blueprint, taking the mouse and keyboard for a minute. Use a throwaway copy of a mod for the last two.

## Limits

- Built against Mod Editor 1.5.0 (engine `5.4.4-1050002+++DF+ABF`, Python 3.11); starting it, signing in and opening a mod checked on 1.6.0 (33428). A future editor update may change the Python API; the file lists in `data/` are versioned and will need regenerating after a game update (`editor_status` and `check_upload` warn when the installed editor's version no longer matches them).
- Windows only.
- Bringing the graph forward clicks positions in the default window layout, tested at 100% Windows display scaling. If they miss, `paste_graph` says nothing arrived, and a click on the tab from `editor_click` does the same job.
- A mod made with these tools still has to pass the editor's Asset Audit and mod.io's cloud cook; the checkers here reduce surprises, they don't guarantee anything.

## License

MIT. Deep Field Games' Blueprint filter rules aren't shipped here: the tools ask the editor you have installed.
