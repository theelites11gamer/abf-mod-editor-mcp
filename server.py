"""Abiotic Factor Mod Editor MCP server (stdio).

Drives the official Abiotic Factor Mod Editor (cooked Unreal 5.4.4 editor). Two transports:

1. Python remote execution (preferred): UDP multicast discovery on 239.0.0.1:6766
   (loopback only), then a TCP command channel the editor connects back to.
2. File bridge (fallback): the editor-side hook runs a tick callback that executes
   request.json and writes response.json in %LOCALAPPDATA%/abf-mod-editor-mcp/bridge.

Both are switched on inside the editor at every launch by the hook that install.py puts in
Documents/UnrealEngine/Python, so nothing has to be typed into the editor.

No third-party packages. Run with any Python 3.9+:  python -I server.py
"""

import base64
import calendar
import gzip
import hashlib
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
import traceback
import uuid
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import wininput  # noqa: E402
import bpscan    # noqa: E402
import graphbuild  # noqa: E402
import paths     # noqa: E402

SERVER_NAME = "abiotic-mod-editor"
SERVER_VERSION = "2.7.3"

EDITOR_ROOT = paths.find_editor_root()          # None when no Mod Editor install was found
EDITOR_EXE = paths.editor_exe(EDITOR_ROOT)
SAVED_DIR = paths.saved_dir()
EXPECTED_PROJECT = os.environ.get("ABF_EDITOR_PROJECT", "AbioticFactor")
BRIDGE = paths.bridge_dir()
DATA = HERE / "data"
SHOTS = HERE / "screenshots"
BACKUPS = HERE / "exports" / "backups"          # copies of asset files and graphs, made before a graph is cleared
WORLDS = paths.worlds_dir()                     # the worlds Play In Editor loads and saves
WORLD_BACKUPS = paths.world_backup_dir()
DRIVER = paths.driver_file()
NOT_FOUND = ("No Mod Editor install found. Install it from the Epic Games Launcher, or set ABF_EDITOR_ROOT "
             "(or editor_root in config.json next to server.py) to its folder.")

MULTICAST_GROUP = ("239.0.0.1", 6766)
BIND_ADDRESS = "127.0.0.1"
MULTICAST_TTL = 0

OUTPUT_LIMIT = 60000          # characters of editor output returned per call
JSON_MARKER = "<<ABF_MCP_JSON>>"


def log(*args):
    print("[abiotic-mod-editor]", *args, file=sys.stderr, flush=True)


class RemoteError(RuntimeError):
    pass


class NotSent(RemoteError):
    """The command never reached the editor, so another transport may safely try it."""


# ---------------------------------------------------------------------------
# Transport 1: Python remote execution
# ---------------------------------------------------------------------------

class RemoteExecution:
    """Minimal client for Unreal's Python remote execution protocol (version 1).

    Each command opens its own command connection and releases it afterwards: the editor
    accepts one command connection at a time, and another remote-execution client (another
    MCP server, say) may hold it between our commands. The editor finishes a command before
    it handles anyone's open_connection, so a takeover can't cut a command off halfway.
    """

    def __init__(self):
        self.node_id = str(uuid.uuid4())
        self._nodes = {}            # node_id -> (data, last_seen)
        self._lock = threading.Lock()
        self._sock = None

    def _message(self, type_, dest=None, data=None):
        msg = {"version": 1, "magic": "ue_py", "type": type_, "source": self.node_id}
        if dest:
            msg["dest"] = dest
        if data:
            msg["data"] = data
        return json.dumps(msg, ensure_ascii=False).encode("utf-8")

    def _accepts(self, msg):
        return (isinstance(msg, dict) and msg.get("magic") == "ue_py"
                and msg.get("source") != self.node_id
                and (not msg.get("dest") or msg.get("dest") == self.node_id))

    def start(self):
        if self._sock:
            return
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind((BIND_ADDRESS, MULTICAST_GROUP[1]))
        s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_LOOP, 1)
        s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, MULTICAST_TTL)
        s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, socket.inet_aton(BIND_ADDRESS))
        s.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP,
                     socket.inet_aton(MULTICAST_GROUP[0]) + socket.inet_aton(BIND_ADDRESS))
        s.settimeout(0.1)
        self._sock = s
        threading.Thread(target=self._listen, daemon=True).start()

    def _listen(self):
        last_ping = 0.0
        while True:
            try:
                data = self._sock.recv(65535)
            except socket.timeout:
                data = None
            except OSError:
                time.sleep(0.2)
                continue
            if data:
                try:
                    msg = json.loads(data.decode("utf-8"))
                except ValueError:
                    msg = None
                if self._accepts(msg) and msg.get("type") == "pong":
                    with self._lock:
                        self._nodes[msg["source"]] = (msg.get("data") or {}, time.time())
                continue
            now = time.time()
            if now - last_ping >= 1.0:
                last_ping = now
                try:
                    self._sock.sendto(self._message("ping"), MULTICAST_GROUP)
                except OSError:
                    pass
            with self._lock:
                for nid in [n for n, (_, seen) in self._nodes.items() if now - seen > 5.0]:
                    del self._nodes[nid]

    def nodes(self):
        with self._lock:
            return [dict(data, node_id=nid) for nid, (data, _) in self._nodes.items()]

    def find_node(self, wait=2.0):
        try:
            self.start()
        except OSError as e:
            log("remote execution discovery unavailable:", e)
            return None, []
        deadline = time.time() + wait
        while True:
            nodes = self.nodes()
            matching = [n for n in nodes if (n.get("project_name") or "").lower() == EXPECTED_PROJECT.lower()]
            if matching or time.time() >= deadline:
                return (matching[0] if matching else None), nodes
            time.sleep(0.1)

    def run(self, command, exec_mode, timeout):
        node, _ = self.find_node()
        if node is None:
            raise NotSent("no editor answered remote-execution discovery")
        remote_id = node["node_id"]
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP)
        listener.bind((BIND_ADDRESS, 0))
        listener.listen(1)
        listener.settimeout(1.0)
        port = listener.getsockname()[1]
        conn = None
        try:
            deadline = time.time() + 6.0
            while conn is None:
                self._sock.sendto(self._message("open_connection", remote_id, {
                    "command_ip": BIND_ADDRESS, "command_port": port}), MULTICAST_GROUP)
                try:
                    conn, _ = listener.accept()
                except socket.timeout:
                    if time.time() > deadline:
                        raise NotSent("editor did not open a command connection (busy or a modal dialog is open)")
            conn.setblocking(True)
            conn.sendall(self._message("command", remote_id, {
                "command": command, "unattended": True, "exec_mode": exec_mode}))
            return self._receive_result(conn, timeout)
        finally:
            if conn is not None:
                try:
                    conn.close()
                except OSError:
                    pass
            listener.close()
            try:
                self._sock.sendto(self._message("close_connection", remote_id), MULTICAST_GROUP)
            except OSError:
                pass

    def _receive_result(self, conn, timeout):
        conn.settimeout(1.0)
        buf = b""
        deadline = time.time() + timeout
        decoder = json.JSONDecoder()
        while True:
            try:
                chunk = conn.recv(1 << 20)
            except socket.timeout:
                if time.time() > deadline:
                    raise RemoteError(f"No result after {timeout:.0f} s. The command may still be running in the editor.")
                continue
            except OSError as e:
                raise RemoteError(f"Command connection failed after sending ({e}); the command may or may not have run.")
            if not chunk:
                raise RemoteError("The editor closed the command connection before replying "
                                  "(another remote-execution client may have taken it); the command may or may not have run.")
            buf += chunk
            try:
                msg, _ = decoder.raw_decode(buf.decode("utf-8").lstrip())
            except (UnicodeDecodeError, ValueError):
                continue
            if self._accepts(msg) and msg.get("type") == "command_result":
                data = msg.get("data") or {}
                lines = [(e.get("output") or "").rstrip("\r\n") if e.get("type", "Info") == "Info"
                         else f"[{e.get('type')}] " + (e.get("output") or "").rstrip("\r\n")
                         for e in data.get("output") or []]
                return {"success": bool(data.get("success")), "result": _clean(data.get("result")),
                        "output": "\n".join(lines), "transport": "remote-execution"}
            buf = b""


def _clean(text):
    if text in (None, "None"):
        return None
    return re.sub(r"\r?\n(\r?\n)+", "\n", str(text)).strip()


# ---------------------------------------------------------------------------
# Transport 2: file bridge
# ---------------------------------------------------------------------------

def bridge_alive():
    try:
        beat = json.loads((BRIDGE / "heartbeat.json").read_text())
        if time.time() - beat["time"] >= 10:
            return False
        pid = beat.get("pid")
        return pid is None or int(pid) in wininput.editor_pids()     # an exiting editor's last beats mustn't pass for a new one's
    except Exception:
        return False


def bridge_down():
    """Why there is no live file bridge to use, for messages."""
    mine = paths.private_copy(BRIDGE / "heartbeat.json")
    if mine is None:
        return "file bridge is not running"
    return (f"no live file bridge in {mine.parent}, a private copy of the bridge folder that Windows gives this server because a packaged app "
            "started it; an editor started outside that app, as the Epic Games Launcher does, uses the real folder, so its bridge can't be seen from here")


def bridge_run(payload, timeout):
    if not bridge_alive():
        raise NotSent(bridge_down())
    rid = str(uuid.uuid4())
    payload = dict(payload, id=rid)
    tmp = BRIDGE / "request.tmp"
    tmp.write_text(json.dumps(payload), encoding="utf-8")
    os.replace(tmp, BRIDGE / "request.json")
    deadline = time.time() + timeout
    while time.time() < deadline:
        time.sleep(0.1)
        try:
            r = json.loads((BRIDGE / "response.json").read_text(encoding="utf-8"))
        except Exception:
            continue
        if r.get("id") == rid:
            return {"success": bool(r.get("ok")), "result": r.get("result") or _clean(r.get("error")),
                    "output": (r.get("output") or "").rstrip(), "transport": "file-bridge"}
    if (BRIDGE / "request.json").exists():
        (BRIDGE / "request.json").unlink(missing_ok=True)
        raise NotSent("bridge did not pick the request up (editor busy or closed)")
    raise RemoteError(f"No bridge result after {timeout:.0f} s. The command may still be running in the editor.")


REMOTE = RemoteExecution()


def script_code(script, script_args=None):
    """Python that runs a script file in the editor the way its own file mode does (in a copy of the console's globals, with
    __file__ set), and with its arguments in ARGS. File mode itself only takes command-line words, not a dict."""
    given = json.dumps({"path": str(script), "args": script_args or {}})
    return (
        "import json\n"
        f"_abf_args = json.loads({json.dumps(given)})\n"
        "with open(_abf_args['path'], 'rb') as _abf_file:\n"
        "    _abf_code = compile(_abf_file.read(), _abf_args['path'], 'exec')\n"
        "exec(_abf_code, dict(globals(), __file__=_abf_args['path'], ARGS=_abf_args['args']))\n"
    )


def execute(code=None, mode="exec", timeout=120.0, script=None, script_args=None, remote_only=False):
    """Run Python in the editor via remote execution, falling back to the file bridge.

    remote_only: no fallback. Remote execution stops answering while a modal dialog is open, but the bridge keeps
    running behind the dialog, and deleting an asset there has crashed the editor.
    """
    reasons = []
    if os.environ.get("ABF_MCP_TRANSPORT") != "bridge":
        try:
            return REMOTE.run(code if script is None else script_code(script, script_args),
                              "EvaluateStatement" if mode == "eval" else "ExecuteFile", timeout)
        except NotSent as e:
            reasons.append(f"remote execution: {e}")
            if remote_only:
                raise RemoteError("The editor isn't answering, so this was not run. A dialog is probably open: close it and try again. "
                                  f"Windows: {[w['title'] for w in wininput.editor_windows()]}")
    payload = {"mode": mode, "args": script_args or {}}
    payload.update({"code": code} if script is None else {"script": str(script)})
    try:
        return bridge_run(payload, timeout)
    except NotSent as e:
        reasons.append(f"bridge: {e}")
    running = bool(wininput.editor_windows()) if sys.platform == "win32" else False
    raise RemoteError(
        "Could not reach the Mod Editor (" + "; ".join(reasons) + "). "
        + ("The editor is open but neither transport answered: a modal dialog may be blocking it, "
           "or the startup hook isn't installed (run install.py, then restart the editor)."
           if running else "The editor is not running: use launch_editor."))


def format_result(r):
    parts = [f"success: {r['success']}  (via {r['transport']})"]
    if r.get("result"):
        parts.append(f"result: {r['result']}")
    out = r.get("output") or ""
    if len(out) > OUTPUT_LIMIT:
        out = out[:OUTPUT_LIMIT] + f"\n... (output truncated, {len(out)} chars total)"
    if out:
        parts.append("output:\n" + out)
    return "\n".join(parts), not r["success"]          # (text, is_error)


def run_json(body, args=None, timeout=120.0, remote_only=False):
    """Run a snippet that defines `def _abf(args): ...` in the editor and return its JSON result."""
    code = (
        "import unreal, json\n"
        f"{body}\n"
        f"_abf_args = json.loads({json.dumps(json.dumps(args or {}))})\n"
        f"print({JSON_MARKER!r} + json.dumps(_abf(_abf_args), default=str))\n"
    )
    r = execute(code, timeout=timeout, remote_only=remote_only)
    for line in (r.get("output") or "").splitlines():
        idx = line.find(JSON_MARKER)
        if idx >= 0:
            return json.loads(line[idx + len(JSON_MARKER):].strip())
    text, _ = format_result(r)
    raise RemoteError("Editor snippet failed:\n" + text)


# ---------------------------------------------------------------------------
# Python run inside the editor (each defines _abf(args))
# ---------------------------------------------------------------------------

PY_MOD_ROOTS = r'''
def _mod_roots():
    reg = unreal.AssetRegistryHelpers.get_asset_registry()
    return [r for r in (str(p) for p in reg.get_sub_paths("/", False))
            if unreal.EditorAssetLibrary.does_asset_exist(r + "/AbioticModConfig")]

def _plugin_dir(root):
    try:
        return unreal.Paths.convert_relative_path_to_full(unreal.PluginBlueprintLibrary.get_plugin_base_dir(root.strip("/")))
    except Exception:
        return None
'''

# The play settings' net mode is a byte of an enum Python can't convert, but a text export of the settings object shows it.
PY_PLAY_SETTINGS = r'''
def _play_settings(path):
    ps = unreal.find_object(None, "/Script/UnrealEd.Default__LevelEditorPlaySettings")
    task = unreal.AssetExportTask()
    for k, v in dict(object=ps, exporter=unreal.ObjectExporterT3D(), filename=path, automated=True, prompt=False, replace_identical=True).items():
        setattr(task, k, v)
    if not unreal.Exporter.run_asset_export_task(task):
        return None
    with open(path, "r", encoding="utf-8", errors="replace") as f:
        return f.read()
'''

PY_STATUS = PY_MOD_ROOTS + PY_PLAY_SETTINGS + r'''
def _abf(args):
    sub = unreal.get_editor_subsystem(unreal.UnrealEditorSubsystem)
    world = sub.get_editor_world()
    out = {
        "engine_version": unreal.SystemLibrary.get_engine_version(),
        "open_mods": [{"root": r, "dir": _plugin_dir(r)} for r in _mod_roots()],
        "editor_map": world.get_path_name() if world else None,
        "play_in_editor": sub.get_game_world() is not None,
    }
    if args.get("full"):
        lib = unreal.EditorLoadingAndSavingUtils
        out["dirty_packages"] = {"content": [str(p.get_name()) for p in lib.get_dirty_content_packages()],
                                 "maps": [str(p.get_name()) for p in lib.get_dirty_map_packages()]}
        out["play_settings_text"] = _play_settings(args["settings_file"])
    return out
'''

PY_SET_PLAY = PY_PLAY_SETTINGS + r'''
def _abf(args):
    ps = unreal.find_object(None, "/Script/UnrealEd.Default__LevelEditorPlaySettings")
    out = {}
    if args.get("net_mode") is not None:
        unreal.get_default_object(unreal.SystemLibrary).call_method("SetBytePropertyByName", (ps, "PlayNetMode", int(args["net_mode"])))
    if args.get("clients") is not None:
        ps.set_editor_property("PlayNumberOfClients", int(args["clients"]))
    out["play_settings_text"] = _play_settings(args["settings_file"])
    return out
'''

PY_LIST_MODS = PY_MOD_ROOTS + r'''
def _abf(args):
    out = []
    for root in _mod_roots():
        cfg = unreal.load_asset(root + "/AbioticModConfig")
        info = {"root": root, "dir": _plugin_dir(root)}
        for prop in ("mod_prefix", "local_only", "load_after"):
            try:
                v = cfg.get_editor_property(prop)
                info[prop] = list(v) if prop == "load_after" else v
            except Exception as e:
                info[prop] = "<" + str(e) + ">"
        assets = unreal.EditorAssetLibrary.list_assets(root, recursive=True, include_folder=False)
        info["asset_count"] = len(assets)
        if args.get("include_assets"):
            reg = unreal.AssetRegistryHelpers.get_asset_registry()
            info["assets"] = []
            for a in assets:
                ad = reg.get_asset_by_object_path(str(a))
                info["assets"].append({"path": str(a).split(".")[0],
                                       "class": str(ad.asset_class_path.asset_name) if ad.is_valid() else "?"})
        out.append(info)
    return out
'''

PY_FIND_ASSETS = r'''
def _abf(args):
    reg = unreal.AssetRegistryHelpers.get_asset_registry()
    path = args.get("path") or "/Game"
    name = (args.get("name_contains") or "").lower()
    cls = (args.get("class_name") or "").lower()
    limit = int(args.get("limit") or 200)
    found, total = [], 0
    for ad in reg.get_assets_by_path(path, recursive=True):
        aname = str(ad.asset_name)
        acls = str(ad.asset_class_path.asset_name)
        if name and name not in aname.lower():
            continue
        if cls and cls != acls.lower():
            continue
        total += 1
        if len(found) < limit:
            found.append({"path": str(ad.package_name), "class": acls})
    return {"total_matches": total, "returned": len(found), "assets": found}
'''

PY_GET_ROW = r'''
def _fields(st):
    names = []
    for n in dir(st):
        if n.startswith("_"):
            continue
        try:
            v = getattr(st, n)
        except Exception:
            continue
        if callable(v) and not isinstance(v, (unreal.StructBase, unreal.Object)):
            continue
        names.append(n)
    return names

def _abf(args):
    path = args["asset_path"]
    asset = unreal.load_asset(path)
    if asset is None:
        return {"error": "asset not found: " + path}
    info = {"asset": asset.get_path_name(), "class": asset.get_class().get_name()}
    if isinstance(asset, unreal.DataTable):
        names = [str(n) for n in unreal.DataTableFunctionLibrary.get_data_table_row_names(asset)]
        info["row_count"] = len(names)
        want = args.get("row_name")
        if want:
            rows = json.loads(unreal.DataTableFunctionLibrary.export_data_table_to_json_string(asset))
            info["row"] = next((r for r in rows if str(r.get("Name")) == want), None)
        else:
            info["row_names"] = names[: int(args.get("limit") or 500)]
        return info
    try:
        row = asset.get_editor_property("row")
    except Exception:
        row = None
    if row is None:
        info["note"] = "asset has no 'row' property; use run_python to inspect it"
        return info
    info["row_struct"] = type(row).__name__
    info["fields"] = _fields(row)
    info["export_text"] = row.export_text()
    return info
'''

PY_SET_ROW = r'''
def _set_path(obj, parts, value):
    if len(parts) == 1:
        obj.set_editor_property(parts[0], value)
        return
    child = obj.get_editor_property(parts[0])
    _set_path(child, parts[1:], value)
    obj.set_editor_property(parts[0], child)

def _abf(args):
    path = args["asset_path"]
    if path.startswith("/Game/"):
        return {"error": "refusing to edit base-game content under /Game"}
    asset = unreal.load_asset(path)
    if asset is None:
        return {"error": "asset not found: " + path}
    row = asset.get_editor_property("row")
    changed = []
    if args.get("import_text"):
        row.import_text(args["import_text"])
        changed.append("<import_text>")
    for key, value in (args.get("values") or {}).items():
        _set_path(row, key.split("."), value)
        changed.append(key)
    scope = {"unreal": unreal}
    for key, expr in (args.get("expressions") or {}).items():
        _set_path(row, key.split("."), eval(expr, scope))
        changed.append(key)
    asset.set_editor_property("row", row)
    saved = None
    if args.get("save", True):
        saved = unreal.EditorAssetLibrary.save_loaded_asset(asset, only_if_is_dirty=False)
    return {"asset": asset.get_path_name(), "changed": changed, "saved": saved,
            "export_text": asset.get_editor_property("row").export_text()}
'''

PY_SAVE = r'''
def _abf(args):
    paths = args.get("asset_paths") or []
    if not paths:
        return {"saved_all_dirty": unreal.EditorLoadingAndSavingUtils.save_dirty_packages(True, True)}
    out = {}
    for p in paths:
        a = unreal.load_asset(p)
        out[p] = bool(a) and unreal.EditorAssetLibrary.save_loaded_asset(a, only_if_is_dirty=False)
    return out
'''

PY_COMPILE = r'''
def _abf(args):
    bp = unreal.load_asset(args["asset_path"])
    if bp is None:
        return {"error": "asset not found: " + args["asset_path"]}
    unreal.BlueprintEditorLibrary.compile_blueprint(bp)
    return {"blueprint": bp.get_path_name()}
'''

PY_VALIDATE = r'''
def _abf(args):
    paths = []
    for p in args.get("paths") or []:
        if unreal.EditorAssetLibrary.does_directory_exist(p):
            paths += [str(a).split(".")[0] for a in unreal.EditorAssetLibrary.list_assets(p, recursive=True, include_folder=False)]
        else:
            paths.append(p)
    reg = unreal.AssetRegistryHelpers.get_asset_registry()
    datas = [reg.get_asset_by_object_path(p + "." + p.rsplit("/", 1)[-1]) for p in paths]
    sub = unreal.get_editor_subsystem(unreal.EditorValidatorSubsystem)
    failures, _settings, results = sub.validate_assets_with_settings(datas)
    report = {k: getattr(results, "num_" + k, None) for k in ("requested", "checked", "valid", "invalid", "warnings", "skipped")}
    report["failures"] = failures
    return report
'''

PY_EXPORT_T3D = r'''
def _abf(args):
    path = args["asset_path"]
    asset = unreal.load_asset(path)
    if asset is None:
        return {"error": "asset not found: " + path}
    task = unreal.AssetExportTask()
    for k, v in dict(object=asset, exporter=unreal.ObjectExporterT3D(), filename=args["out_file"],
                     automated=True, prompt=False, replace_identical=True).items():
        setattr(task, k, v)
    ok = unreal.Exporter.run_asset_export_task(task)
    return {"ok": bool(ok), "file": args["out_file"]}
'''

PY_PIE_STOP = r'''
def _abf(args):
    sub = unreal.get_editor_subsystem(unreal.UnrealEditorSubsystem)
    was = sub.get_game_world() is not None
    if was:
        unreal.EditorLevelLibrary.editor_end_play()
    return {"was_playing": was}
'''

# Row "kinds" map to the game's <Kind>HandleFunctionLibrary: conv_name_to_<kind>, get_<kind>_row, get_all_<kind>_row_names.
PY_ROW_LIB = r'''
def _camel(kind):
    return "".join(p.capitalize() if not p.isupper() else p for p in kind.split("_"))

def _lib(kind):
    name = _camel(kind) + "HandleFunctionLibrary"
    lib = getattr(unreal, name, None)
    if lib is None:
        kinds = sorted(n[:-len("HandleFunctionLibrary")] for n in dir(unreal) if n.endswith("HandleFunctionLibrary"))
        raise ValueError("unknown row kind %r; libraries: %s" % (kind, kinds))
    return lib

def _snake(kind):
    return kind.lower()

def _get_row(kind, name):
    lib = _lib(kind)
    conv = getattr(lib, "conv_name_to_" + _snake(kind))
    getter = getattr(lib, "get_" + _snake(kind) + "_row")
    r = getter(conv(name))
    if isinstance(r, tuple):
        data, valid = r[0], r[1]
        if str(valid).endswith("INVALID") or "NOT" in str(valid).upper():
            return None
        return data
    return r
'''

PY_GET_GAME_ROW = PY_ROW_LIB + r'''
def _abf(args):
    kind = args["kind"]
    if args.get("name") is None:
        lib = _lib(kind)
        names = [str(n) for n in getattr(lib, "get_all_" + _snake(kind) + "_row_names")()]
        q = (args.get("name_contains") or "").lower()
        hits = [n for n in names if q in n.lower()]
        return {"kind": kind, "total": len(names), "matches": hits[: int(args.get("limit") or 300)]}
    data = _get_row(kind, args["name"])
    if data is None:
        return {"error": "no %s row named %r" % (kind, args["name"])}
    return {"kind": kind, "name": args["name"], "struct": type(data).__name__, "export_text": data.export_text()}
'''

PY_CREATE_ROW_ASSET = PY_ROW_LIB + r'''
def _abf(args):
    path = args["asset_path"].rstrip("/")
    if path.startswith("/Game/"):
        return {"error": "refusing to create assets under /Game"}
    cls = getattr(unreal, args["class_name"], None)
    if cls is None or not issubclass(cls, unreal.AbioticModRowAsset):
        return {"error": "class_name must be a *ModRowAsset class, e.g. GearItemModRowAsset, RecipeModRowAsset"}
    folder, name = path.rsplit("/", 1)
    # Resolve what to copy BEFORE creating anything, so a bad request leaves no half-made asset behind.
    want = type(cls().get_editor_property("row")).__name__
    data, copied = None, None
    if args.get("copy_from_asset"):
        src = unreal.load_asset(args["copy_from_asset"])
        if src is None:
            return {"error": "copy_from_asset not found"}
        data = src.get_editor_property("row")
        copied = args["copy_from_asset"]
    elif args.get("copy_from_kind"):
        data = _get_row(args["copy_from_kind"], args["copy_from_name"])
        if data is None:
            return {"error": "no %s row named %r" % (args["copy_from_kind"], args["copy_from_name"])}
        copied = args["copy_from_kind"] + "/" + args["copy_from_name"]
    if data is not None and type(data).__name__ != want:
        return {"error": "%s holds a %s row, but %s is a %s" % (args["class_name"], want, copied, type(data).__name__)}
    if unreal.EditorAssetLibrary.does_asset_exist(path):
        if not args.get("overwrite"):
            return {"error": "asset already exists: " + path + " (pass overwrite=true to replace its row)"}
        asset = unreal.load_asset(path)
    else:
        f = unreal.DataAssetFactory()
        f.set_editor_property("data_asset_class", cls)
        asset = unreal.AssetToolsHelpers.get_asset_tools().create_asset(name, folder, cls, f)
        if asset is None:
            return {"error": "create_asset failed (see read_editor_log)"}
    if data is not None:
        asset.set_editor_property("row", data)
    asset.set_editor_property("row_name", args.get("row_name") or name)
    saved = unreal.EditorAssetLibrary.save_loaded_asset(asset, only_if_is_dirty=False)
    return {"asset": asset.get_path_name(), "class": asset.get_class().get_name(), "row_name": str(asset.get_editor_property("row_name")),
            "copied_from": copied, "saved": saved, "export_text": asset.get_editor_property("row").export_text()}
'''

PY_LOAD_MAP = r'''
def _abf(args):
    sub = unreal.get_editor_subsystem(unreal.LevelEditorSubsystem)
    ok = sub.load_level(args["map_path"])
    world = unreal.get_editor_subsystem(unreal.UnrealEditorSubsystem).get_editor_world()
    return {"loaded": bool(ok), "editor_map": world.get_path_name() if world else None}
'''

PY_CONSOLE = r'''
def _abf(args):
    sub = unreal.get_editor_subsystem(unreal.UnrealEditorSubsystem)
    world = sub.get_game_world() if args.get("world") == "pie" else sub.get_editor_world()
    if world is None:
        return {"error": "no %s world" % args.get("world", "editor")}
    unreal.SystemLibrary.execute_console_command(world, args["command"])
    return {"ran": args["command"], "world": world.get_name()}
'''

PY_PIE_INFO = r'''
def _abf(args):
    sub = unreal.get_editor_subsystem(unreal.UnrealEditorSubsystem)
    world = sub.get_game_world()
    if world is None:
        return {"playing": False}
    out = {"playing": True, "map": world.get_name(), "players": []}
    for i in range(4):
        pc = unreal.GameplayStatics.get_player_controller(world, i)
        if pc is None:
            break
        pawn = unreal.GameplayStatics.get_player_pawn(world, i)
        p = {"index": i, "controller": pc.get_class().get_name(), "pawn": pawn.get_class().get_name() if pawn else None}
        if pawn:
            loc = pawn.get_actor_location()
            p["location"] = [round(loc.x), round(loc.y), round(loc.z)]
            for prop in args.get("pawn_properties") or []:
                try:
                    p[prop] = str(pawn.get_editor_property(prop))[:200]
                except Exception as e:
                    p[prop] = "<" + str(e)[:80] + ">"
        out["players"].append(p)
    return out
'''

PY_DELETE_ASSET = r'''
def _abf(args):
    path = args["asset_path"]
    if path.startswith("/Game/"):
        return {"error": "refusing to delete base-game content"}
    if not unreal.EditorAssetLibrary.does_asset_exist(path):
        return {"error": "no asset at " + path}
    return {"deleted": unreal.EditorAssetLibrary.delete_asset(path), "asset": path}
'''

PY_OPEN_ASSET = r'''
def _abf(args):
    asset = unreal.load_asset(args["asset_path"])
    if asset is None:
        return {"error": "asset not found: " + args["asset_path"]}
    unreal.get_editor_subsystem(unreal.AssetEditorSubsystem).open_editor_for_assets([asset])
    return {"asset": asset.get_path_name(), "name": asset.get_name(), "class": asset.get_class().get_name(),
            "widget": isinstance(asset, unreal.WidgetBlueprint)}
'''

PY_CLOSE_ASSET = r'''
def _abf(args):
    asset = unreal.load_asset(args["asset_path"])
    if asset is None:
        return {"error": "asset not found: " + args["asset_path"]}
    unreal.get_editor_subsystem(unreal.AssetEditorSubsystem).close_all_editors_for_asset(asset)
    return {"closed": asset.get_path_name()}
'''

# Where an asset's file is on disk, and whether the editor holds changes to it that the file doesn't have yet.
PY_ASSET_FILE = PY_MOD_ROOTS + r'''
def _abf(args):
    path = args["asset_path"].split(".")[0]
    asset = unreal.load_asset(path)
    if asset is None:
        return {"error": "asset not found: " + path}
    package = asset.get_outermost().get_name()
    parts = package.strip("/").split("/")
    base = _plugin_dir("/" + parts[0])
    dirty = [str(p.get_name()) for p in unreal.EditorLoadingAndSavingUtils.get_dirty_content_packages()]
    out = {"package": package, "class": asset.get_class().get_name(), "unsaved": package in dirty, "file": None}
    if base and len(parts) > 1:
        ext = ".umap" if isinstance(asset, unreal.World) else ".uasset"
        out["file"] = base.replace("\\", "/").rstrip("/") + "/Content/" + "/".join(parts[1:]) + ext
    return out
'''

PY_RELOAD_PACKAGE = r'''
def _abf(args):
    package = unreal.find_package(args["package"])
    if package is None:
        return {"reloaded": None, "reload_note": "the package wasn't loaded: the file on disk is what opens next"}
    r = unreal.EditorLoadingAndSavingUtils.reload_packages([package], unreal.ReloadPackagesInteractionMode.ASSUME_POSITIVE)
    parts = list(r) if isinstance(r, tuple) else [r]          # (reloaded?, the editor's message when it couldn't)
    out = {"reloaded": bool(parts[0])}
    if len(parts) > 1 and str(parts[-1]).strip():
        out["reload_message"] = str(parts[-1])[:300]
    return out
'''

PY_ASSET_BY_NAME = PY_MOD_ROOTS + r'''
def _abf(args):
    reg = unreal.AssetRegistryHelpers.get_asset_registry()
    hits = []
    for root in _mod_roots():
        for ad in reg.get_assets_by_path(root, recursive=True):
            if str(ad.asset_name) == args["name"]:
                hits.append(str(ad.package_name))
    return {"assets": hits}
'''

# The editor's filter says what it blocks, per class. It prints to the log.
PY_FILTER_DUMP = r'''
def _abf(args):
    world = unreal.get_editor_subsystem(unreal.UnrealEditorSubsystem).get_editor_world()
    for path in args["classes"]:
        unreal.SystemLibrary.execute_console_command(world, "ABF.BlueprintFilter.DumpClass " + path)
    return {"asked": len(args["classes"])}
'''

# The probe's parent class: the named Blueprint's class, else the named class, else Actor. The event check resolves it
# the same way, so the two agree.
PY_PARENT = r'''
def _parent(args):
    parent = None
    if args.get("parent_asset"):
        bp = unreal.load_asset(args["parent_asset"])
        if bp is not None:
            parent = unreal.BlueprintEditorLibrary.generated_class(bp)
    if parent is None and args.get("parent_class"):
        parent = unreal.load_class(None, args["parent_class"])
    return parent if parent is not None else unreal.Actor.static_class()
'''

# An event of a class the parent doesn't descend from is pasted as a custom event with no parameters, so ask first.
PY_EVENT_CHECK = PY_PARENT + r'''
def _abf(args):
    parent = _parent(args)
    out = {"parent": parent.get_path_name(), "events": {}}
    for e in args["events"]:
        info = {}
        try:
            owner = unreal.load_class(None, e["owner"])
            info["owner_found"] = owner is not None
            if owner is not None:
                info["interface"] = bool(unreal.MathLibrary.class_is_child_of(owner, unreal.Interface.static_class()))
                info["is_ancestor"] = bool(unreal.MathLibrary.class_is_child_of(parent, owner))
        except Exception as ex:
            info["error"] = str(ex)[:200]
        out["events"][e["id"]] = info
    return out
'''

# The editor looks a path in pasted text up only among loaded objects, and a paste loads nothing (see graphbuild), so the
# paths a probe or a paste names are loaded first. A level is never loaded this way: slow, and never what a pin needs.
PY_PRELOAD = r'''
def _abf(args):
    import time
    start = time.time()
    registry = unreal.AssetRegistryHelpers.get_asset_registry()
    out = {"loaded": [], "already": 0, "missing": [], "skipped": []}
    for path in args["paths"]:
        if unreal.find_object(None, path) is not None:
            out["already"] += 1
            continue
        if any(str(d.asset_class_path.asset_name) == "World" for d in registry.get_assets_by_package_name(path.split(".", 1)[0])):
            out["skipped"].append(path)
            continue
        first = (lambda p: unreal.load_class(None, p)) if path.endswith("_C") else (lambda p: unreal.load_asset(p))
        obj = None
        for load in (first, lambda p: unreal.load_object(None, p)):
            try:
                obj = load(path)
            except Exception:
                obj = None
            if obj is not None:
                break
        (out["loaded"] if obj is not None else out["missing"]).append(path)
    out["seconds"] = round(time.time() - start, 2)
    return out
'''

PY_PIE_RUNNING = r'''
def _abf(args):
    return {"playing": unreal.get_editor_subsystem(unreal.UnrealEditorSubsystem).get_game_world() is not None}
'''

# delete_asset can leave the asset-registry entry of a transient asset behind once its object is gone; it then shows in
# list_assets and the probes pile up. A second delete clears it, so both probe steps sweep the stale ones.
PY_SWEEP = r'''
def _sweep():
    lib = unreal.EditorAssetLibrary
    swept = []
    for path in [str(x).split(".")[0] for x in lib.list_assets("/Engine/Transient", recursive=True, include_folder=False)]:
        name = path.rsplit("/", 1)[-1]
        if name.startswith("BP_McpProbe") and unreal.find_object(None, path + "." + name) is None and len(swept) < 8:
            swept.append([path, bool(lib.delete_asset(path))])
    return swept
'''

# A throwaway Blueprint: never saved and outside the mod, so it can't ship. /Temp is refused as an asset path here.
PY_PROBE_CREATE = PY_PARENT + PY_SWEEP + r'''
def _abf(args):
    swept = _sweep()
    parent = _parent(args)
    tools = unreal.AssetToolsHelpers.get_asset_tools()
    widget = unreal.MathLibrary.class_is_child_of(parent, unreal.UserWidget.static_class())
    factory = unreal.WidgetBlueprintFactory() if widget else unreal.BlueprintFactory()
    factory.set_editor_property("parent_class", parent)
    asset = tools.create_asset(args["name"], "/Engine/Transient", unreal.WidgetBlueprint if widget else unreal.Blueprint, factory)
    if asset is None:
        return {"error": "could not create a probe Blueprint with parent " + parent.get_path_name()}
    unreal.get_editor_subsystem(unreal.AssetEditorSubsystem).open_editor_for_assets([asset])
    return {"asset": asset.get_outermost().get_name(), "parent": parent.get_path_name(), "widget": widget, "swept": swept}
'''

PY_PROBE_REMOVE = PY_SWEEP + r'''
def _abf(args):
    asset = unreal.load_asset(args["asset_path"])
    removed = False
    if asset is not None:
        unreal.get_editor_subsystem(unreal.AssetEditorSubsystem).close_all_editors_for_asset(asset)
        removed = bool(unreal.EditorAssetLibrary.delete_asset(args["asset_path"]))
    return {"removed": removed, "swept": _sweep()}
'''


# ---------------------------------------------------------------------------
# Offline helpers
# ---------------------------------------------------------------------------

_LISTS = {}


def asset_list(name):
    """File list of the retail game / the editor install: data/<name>-<version>-files.json(.gz), newest version."""
    if name not in _LISTS:
        found = sorted(DATA.glob(f"{name}-*-files.json*"), key=lambda p: p.name)
        if not found:
            _LISTS[name] = None
        else:
            p = found[-1]
            raw = gzip.decompress(p.read_bytes()) if p.suffix == ".gz" else p.read_bytes()
            _LISTS[name] = set(json.loads(raw.decode("utf-8")))
    return _LISTS[name]


NUMBER_SUFFIX = re.compile(r"_(0|[1-9]\d{0,9})$")       # the part of a name Unreal keeps as a number, not as text
_NUMBERED = {}


def numbered_packages(name):
    """{path without the number: [the list's files]} for the packages of a file list whose names end in _<number>.
    A package file holds such a name (T_Noise_1) as the text T_Noise plus a number, so reading a file's bytes for
    /Game references finds only the part before the number."""
    if name not in _NUMBERED:
        index = {}
        for f in asset_list(name) or ():
            stem, _, ext = f.rpartition(".")
            if ext in ("uasset", "umap") and NUMBER_SUFFIX.search(stem):
                index.setdefault(NUMBER_SUFFIX.sub("", stem), []).append(f)
        _NUMBERED[name] = index
    return _NUMBERED[name]


# Files the official templates themselves contain; anything else in the folder ships too.
SHIPPABLE = {".uasset", ".umap", ".uexp", ".ubulk", ".uplugin", ".abfmod", ".ini", ".png"}
GAME_REF = re.compile(rb"/Game/[A-Za-z0-9_\-/]+(?:\.[A-Za-z0-9_\-]+)?")


def check_upload(mod_dir, ignore=()):
    """ignore: package paths, or parts of them, whose /Game references are known to be fine (the report lists them as ignored)."""
    root = Path(mod_dir)
    if not root.is_dir():
        raise RemoteError(f"Not a folder: {root}")
    report = {"folder": str(root), "errors": [], "warnings": [], "ignored": [], "files": 0, "size_mb": 0}
    ignore = [i for i in (ignore or ()) if i]
    uplugins = list(root.glob("*.uplugin"))
    if not uplugins:
        report["errors"].append("No .uplugin in the folder root (point this at the mod project folder).")
    else:
        try:
            up = json.loads(uplugins[0].read_text(encoding="utf-8-sig"))
            report["uplugin"] = {k: up.get(k) for k in ("FriendlyName", "Version", "VersionName", "EngineVersion")}
        except ValueError as e:
            report["errors"].append(f"{uplugins[0].name} is not valid JSON: {e}")
    retail, editor = asset_list("retail"), asset_list("editor")
    retail_numbered, editor_numbered = numbered_packages("retail"), numbered_packages("editor")
    missing, editor_only, numbered_only, either = {}, {}, {}, {}
    total = 0
    for f in root.rglob("*"):
        if not f.is_file():
            continue
        rel = str(f.relative_to(root)).replace("\\", "/")
        report["files"] += 1
        total += f.stat().st_size
        top = rel.split("/")[0]
        if top in ("Saved", "Intermediate", "Binaries", "DerivedDataCache"):
            report["warnings"].append(f"{rel}: editor working folder; it is zipped and uploaded too")
            continue
        ext = f.suffix.lower()
        if ext == ".md":
            report["errors"].append(f"{rel}: mod.io rejects .md files (error 29200, shown as 'Unknown ApiError'). Move it out.")
        elif ext not in SHIPPABLE:
            report["warnings"].append(f"{rel}: not a file type the templates contain; it would ship inside the mod zip")
        if ext in (".uasset", ".umap") and retail is not None:
            data = f.read_bytes()
            for m in set(GAME_REF.findall(data)):
                pkg = m.decode("ascii", "replace").split(".")[0]
                rel_game = "AbioticFactor/Content/" + pkg[len("/Game/"):]
                if rel_game + ".uasset" in retail or rel_game + ".umap" in retail:
                    continue
                in_editor = bool(editor) and (rel_game + ".uasset" in editor or rel_game + ".umap" in editor)
                if rel_game in retail_numbered:
                    # T_Noise here is T_Noise_1 (or _2...) in the game: the file holds the number apart. Unless the
                    # editor has a package of exactly this name, and then the bytes can't say which of the two is meant.
                    if in_editor:
                        either.setdefault(pkg, []).append(rel)
                    continue
                if in_editor:
                    editor_only.setdefault(pkg, []).append(rel)
                elif rel_game in editor_numbered:
                    numbered_only.setdefault(pkg, []).append(rel)
                else:
                    missing.setdefault(pkg, []).append(rel)
    report["size_mb"] = round(total / 1048576, 2)
    for pkg, users in sorted(editor_only.items()):
        line = f"{pkg}: exists only in the editor, not the retail game (cloud cook / runtime will fail); used by {sorted(set(users))[:5]}"
        (report["ignored"] if any(i in pkg for i in ignore) else report["errors"]).append(line)
    for pkg, users in sorted(numbered_only.items()):
        names = sorted("/Game/" + f[len("AbioticFactor/Content/"):].rpartition(".")[0]
                       for f in editor_numbered["AbioticFactor/Content/" + pkg[len("/Game/"):]])
        line = (f"{pkg}: the packages with this name and a number ({', '.join(names[:4])}) exist only in the editor, not the retail game "
                f"(cloud cook / runtime will fail); used by {sorted(set(users))[:5]}")
        (report["ignored"] if any(i in pkg for i in ignore) else report["errors"]).append(line)
    for pkg, users in sorted(either.items()):
        names = sorted("/Game/" + f[len("AbioticFactor/Content/"):].rpartition(".")[0]
                       for f in retail_numbered["AbioticFactor/Content/" + pkg[len("/Game/"):]])
        line = (f"{pkg}: either the editor-only package of exactly that name (cloud cook would fail) or {', '.join(names[:4])}, which the "
                f"game has; the file doesn't say which, so look at the asset; used by {sorted(set(users))[:5]}")
        (report["ignored"] if any(i in pkg for i in ignore) else report["warnings"]).append(line)
    for pkg, users in sorted(missing.items()):
        line = f"{pkg}: not in the retail or editor asset list (may be a name, not a package); used by {sorted(set(users))[:5]}"
        (report["ignored"] if any(i in pkg for i in ignore) else report["warnings"]).append(line)
    if retail is None:
        report["warnings"].append("data/retail-1.5-files.json missing: /Game reference check skipped")
    note = version_mismatch(paths.editor_version(), lists_version())
    if note:
        report["warnings"].append(note)
    report["verdict"] = "FAIL" if report["errors"] else ("CHECK WARNINGS" if report["warnings"] else "OK")
    report["note"] = ("Offline pre-check only. The editor's own upload Asset Audit (Blueprint filter) "
                      "and mod.io's cloud cook still decide; a file list match is not proof.")
    return report


def t3d_errors(text, prefix=None):
    parsed = bpscan.parse_t3d(text)
    nodes = [n for n in parsed["nodes"] if not prefix or n["name"].startswith(prefix)]
    problems = [{"node": n["name"], "class": n["class"], "graph": n.get("graph"), "error": n.get("error"),
                 "orphaned_pins": n.get("orphaned_pins", [])}
                for n in nodes if n.get("error") or n.get("orphaned_pins")]
    warnings = [{"node": n["name"], "graph": n.get("graph"), "warning": n["warning"]} for n in nodes if n.get("warning")]
    return {"nodes_checked": len(nodes), "deleted_or_generated_nodes_ignored": parsed["dead_nodes"], "problems": problems, "warnings": warnings}


# ---- editor log -------------------------------------------------------------
# The log grows past 100 MB in a long session, so it's read from the end, a block at a time.

LOG_STAMP = re.compile(r"^\[(\d{4})\.(\d\d)\.(\d\d)-(\d\d)\.(\d\d)\.(\d\d):")


def log_file(name=None):
    """The named log, or the one the running editor writes: a second editor instance uses AbioticFactor_2.log."""
    folder = SAVED_DIR / "Logs"
    if name:
        return folder / name
    current = [p for p in folder.glob("AbioticFactor*.log") if "-backup-" not in p.name]
    return max(current, key=lambda p: p.stat().st_mtime) if current else folder / "AbioticFactor.log"


def log_mark():
    """(file, size): where the log ends now, for log_since."""
    path = log_file()
    return path, path.stat().st_size if path.is_file() else 0


def log_since(mark):
    """Complete lines written after log_mark()."""
    path, offset = mark
    if not path.is_file():
        return []
    with open(path, "rb") as f:
        f.seek(offset)
        data = f.read()
    return data.decode("utf-8", "replace").splitlines()


def tail_log(path, want, rx=None, since=None, max_bytes=64 << 20):
    """Newest `want` matching lines, oldest first. Returns (lines, whole file searched?). since: a UTC epoch."""
    out = []
    with open(path, "rb") as f:
        f.seek(0, 2)
        pos, scanned, partial = f.tell(), 0, b""
        while pos > 0 and len(out) < want and scanned < max_bytes:
            step = min(1 << 20, pos)
            pos -= step
            scanned += step
            f.seek(pos)
            lines = (f.read(step) + partial).split(b"\n")
            partial = lines.pop(0) if pos > 0 else b""
            for raw in reversed(lines):
                line = raw.decode("utf-8", "replace").rstrip("\r")
                if since is not None:
                    m = LOG_STAMP.match(line)
                    if m and calendar.timegm(tuple(int(v) for v in m.groups())) < since:
                        return list(reversed(out)), True
                if line and (rx is None or rx.search(line)):
                    out.append(line)
                    if len(out) >= want:
                        break
    return list(reversed(out)), pos == 0 or len(out) >= want


# ---------------------------------------------------------------------------
# Guards: things worth knowing before a tool does something that can't be taken back
# ---------------------------------------------------------------------------

# ---- an upload in progress ------------------------------------------------------
# mod.io's log lines: "Beginning submission of mod source <id>" when the send starts, and
# "ModManagementEvent Uploaded with status <n>" when it has ended, well or badly.

UPLOAD_BEGIN = re.compile(r"Beginning submission of mod")
UPLOAD_END = re.compile(r"Uploaded with status|Mod upload (?:has completed|canceled)")
UPLOAD_EITHER = re.compile(UPLOAD_BEGIN.pattern + "|" + UPLOAD_END.pattern)
UPLOAD_WINDOW = 30 * 60         # a submission that began longer ago than this with no end logged is taken as over


def upload_in_progress(windows=None, now=None):
    """Why the editor shouldn't be closed right now, or None: its Upload Mod window is open, or its log shows a mod.io
    submission that began and has no end yet. Closing the editor then cuts the upload off."""
    wins = wininput.editor_windows() if windows is None else windows
    if any(w["title"].strip().lower().startswith("upload mod") for w in wins):
        return "The editor's Upload Mod window is open: an upload is running, or about to start."
    path = log_file()
    if not path.is_file():
        return None
    now = time.time() if now is None else now
    # Only the last half hour of the log is read: an older submission is taken as over, and the log can be very long.
    lines, _ = tail_log(path, 1, UPLOAD_EITHER, since=now - UPLOAD_WINDOW, max_bytes=16 << 20)
    if not lines or not UPLOAD_BEGIN.search(lines[-1]):
        return None
    m = LOG_STAMP.match(lines[-1])
    age = now - calendar.timegm(tuple(int(v) for v in m.groups())) if m else 0
    if age > UPLOAD_WINDOW:
        return None
    return f"The editor's log shows a mod.io upload that began {int(max(0, age))} s ago and has not finished."


# ---- memory ------------------------------------------------------------------------
# A Play In Editor session on a big map adds several GB that the editor never gives back. When the PC's commit limit
# (RAM plus page file) is reached the editor dies where it stands, and that has been in the middle of clearing a graph.

MEMORY_LOW_GB = 8.0             # warn when the PC has less than this left to commit...
MEMORY_SHARE = 0.5              # ...or when one editor holds more than this share of the PC's commit limit


def memory_note(committed_gb, free_gb, limit_gb):
    """A warning to restart the editor before anything heavy, or None."""
    if not committed_gb:
        return None
    if committed_gb > MEMORY_SHARE * limit_gb:
        return (f"The editor holds {committed_gb:.1f} GB of the PC's {limit_gb:.1f} GB commit limit ({free_gb:.1f} GB left): restart it "
                "(restart_editor) before another Play In Editor session or a big paste. It grows with every Play and crashes when the limit is reached.")
    if free_gb < MEMORY_LOW_GB:
        return (f"The PC has {free_gb:.1f} GB left to commit (the editor holds {committed_gb:.1f} GB): close other programs or restart the editor "
                "before a Play In Editor session or a big paste, or the editor can run out of memory part-way.")
    return None


def editor_memory():
    """{'editor': [{pid, in_ram_gb, committed_gb}], 'pc': {...}, 'note'?}: what each Mod Editor process holds and what
    the PC has left."""
    procs = []
    for pid in wininput.editor_pids():
        m = wininput.process_memory(pid)
        if m:
            procs.append({"pid": pid, "in_ram_gb": round(m[0] / 2 ** 30, 1), "committed_gb": round(m[1] / 2 ** 30, 1)})
    out = {"editor": procs}
    pc = wininput.system_memory()
    if pc:
        limit, free, ram = (v / 2 ** 30 for v in pc)
        out["pc"] = {"ram_gb": round(ram, 1), "commit_limit_gb": round(limit, 1), "commit_free_gb": round(free, 1)}
        note = memory_note(max((p["committed_gb"] for p in procs), default=0.0), free, limit)
        if note:
            out["note"] = note
    return out


# ---- which chat is driving ------------------------------------------------------------
# Every chat has its own server process, and they can all reach the one editor. A lock lets one tool drive at a time, and a
# small file says who drove last, so a chat can tell that another one is at work in the same editor.

LOCK = wininput.InputLock()
LOCK_WAIT = float(os.environ.get("ABF_MCP_LOCK_WAIT", "120"))
OTHER_CHAT_WINDOW = 300         # seconds after another chat's tool for which this one is told about it


def write_driver(tool, started, finished=None):
    try:
        DRIVER.parent.mkdir(parents=True, exist_ok=True)
        tmp = DRIVER.with_name(DRIVER.name + f".{os.getpid()}.tmp")
        tmp.write_text(json.dumps({"pid": os.getpid(), "tool": tool, "started": started, "finished": finished}), encoding="utf-8")
        os.replace(tmp, DRIVER)
    except OSError:
        pass                    # the record is a courtesy; a tool never fails over it


def read_driver(now=None):
    """Who drove the editor last: {server_pid, tool, seconds_ago, this_chat, server_alive}, or None."""
    try:
        d = json.loads(DRIVER.read_text(encoding="utf-8"))
        pid = int(d["pid"])
    except (OSError, ValueError, KeyError, TypeError):
        return None
    when = d.get("finished") or d.get("started") or 0
    mine = pid == os.getpid()
    return {"server_pid": pid, "tool": d.get("tool"), "seconds_ago": int(max(0, (time.time() if now is None else now) - when)),
            "this_chat": mine, "server_alive": mine or wininput.pid_alive(pid)}


def other_chat_note(driver):
    """A line for a tool's reply when another chat's server drove the editor a moment ago, else None."""
    if not driver or driver["this_chat"] or not driver["server_alive"] or driver["seconds_ago"] > OTHER_CHAT_WINDOW:
        return None
    return (f"Note: another chat's server (process {driver['server_pid']}) drove the editor {driver['seconds_ago']} s ago with {driver['tool']}. "
            "Two chats sharing one editor undo each other's work: check editor_status (the open mod, unsaved packages, Play In Editor) before going on.")


# ---- copies of the test worlds ------------------------------------------------------
# Play In Editor loads a saved world, saves it again as it starts and keeps saving while it runs, so every test changes
# it. Whoever tested in it last may want that state back.

WORLD_AUTO_KEEP = 20            # automatic copies kept per world; copies made on request are never removed
WORLD_AUTO_MAX_MB = 500         # a bigger world isn't copied automatically


def folder_hash(folder):
    """One hash for everything in a folder, file names and contents: equal hashes mean equal folders."""
    folder = Path(folder)
    names = sorted(str(p.relative_to(folder)).replace("\\", "/") for p in folder.rglob("*") if p.is_file())
    h = hashlib.sha256()
    for name in names:
        h.update(name.encode("utf-8") + b"\0")
        h.update(hashlib.sha256((folder / name).read_bytes()).digest())
    return h.hexdigest()


def folder_size(folder):
    files = [p for p in Path(folder).rglob("*") if p.is_file()]
    return len(files), sum(p.stat().st_size for p in files)


def world_names():
    return sorted(d.name for d in WORLDS.iterdir() if d.is_dir()) if WORLDS.is_dir() else []


def world_backups(world):
    """This server's copies of one test world, newest first: [{name, folder, hash, made, made_text, label, auto, files, mb}]."""
    root, out = WORLD_BACKUPS / world, []
    for d in (root.iterdir() if root.is_dir() else ()):
        try:
            info = json.loads((d / "backup.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(info, dict) and (d / "world").is_dir():
            out.append(dict(info, name=d.name, folder=str(d / "world")))
    return sorted(out, key=lambda b: b.get("made") or 0, reverse=True)


def backup_world(world, label=None, auto=False):
    """Copy a test world aside. With no label, a copy that already has the same contents is returned instead (new=False)."""
    src = WORLDS / world
    if not src.is_dir():
        raise RemoteError(f"No test world named {world!r} in {WORLDS}. Worlds: {world_names()}")
    digest = folder_hash(src)
    same = next((b for b in world_backups(world) if b.get("hash") == digest), None)
    if same and not label:
        return dict(same, new=False)
    safe = re.sub(r"[^A-Za-z0-9_.-]+", "-", label).strip("-.")[:40] if label else ""
    name = time.strftime("%Y%m%d-%H%M%S") + ("-" + safe if safe else "")
    dest, n = WORLD_BACKUPS / world / name, 1
    while dest.exists():
        n += 1
        dest = WORLD_BACKUPS / world / f"{name}-{n}"
    shutil.copytree(src, dest / "world")
    copied = folder_hash(dest / "world")
    if copied != digest:                        # the world was saved while it was being copied: once more
        shutil.rmtree(dest / "world")
        shutil.copytree(src, dest / "world")
        copied = folder_hash(dest / "world")
    files, size = folder_size(dest / "world")
    info = {"world": world, "hash": copied, "made": time.time(), "made_text": time.strftime("%Y-%m-%d %H:%M:%S"),
            "label": label or None, "auto": bool(auto), "files": files, "mb": round(size / 1048576, 1)}
    (dest / "backup.json").write_text(json.dumps(info, indent=1), encoding="utf-8")
    if auto:
        for old in [b for b in world_backups(world) if b.get("auto")][WORLD_AUTO_KEEP:]:
            shutil.rmtree(Path(old["folder"]).parent, ignore_errors=True)
    return dict(info, name=dest.name, folder=str(dest / "world"), new=True)


def auto_backup_worlds():
    """Before a Play In Editor session: copy every test world that has no copy with its present contents."""
    out = []
    for world in world_names():
        try:
            _, size = folder_size(WORLDS / world)
            if size > WORLD_AUTO_MAX_MB << 20:
                out.append({"world": world, "skipped": f"{size >> 20} MB is too big to copy before every Play; use test_world(action='backup')"})
                continue
            earlier = bool(world_backups(world))
            b = backup_world(world, auto=True)
            entry = {"world": world, "backup": b["name"], "new": b["new"]}
            if b["new"]:
                entry["note"] = ("The world had changed since the last copy, so someone has played in it. This copy is the world as it was just now."
                                 if earlier else "First copy of this world.")
            out.append(entry)
        except (OSError, RemoteError) as e:
            out.append({"world": world, "error": f"not copied: {str(e)[:200]}"})
    return out


def restore_world(world, name):
    """Put a test world back from one of this server's copies, after copying the present one aside, and check the result."""
    backups = world_backups(world)
    pick = next((b for b in backups if b["name"] == name), None)
    if pick is None:
        raise RemoteError(f"No backup named {name!r} of {world}. Backups, newest first: {[b['name'] for b in backups][:15]}")
    if editor_process_running():
        try:
            playing = run_json(PY_PIE_RUNNING, timeout=30).get("playing")
        except RemoteError:
            raise RemoteError("The editor is running but not answering, so it can't be asked whether a Play is running: nothing was restored.")
        if playing:
            raise RemoteError("Play In Editor is running, and it saves the world while it runs and as it stops: stop it first "
                              "(play_in_editor(action='stop')), then restore.")
    src, live = Path(pick["folder"]), WORLDS / world
    if folder_hash(src) != pick["hash"]:
        raise RemoteError(f"The backup {name} no longer matches the hash recorded for it; not restoring from it.")
    report = {"world": world, "restored": pick["name"]}
    tmp, old = WORLDS.parent / f"{world}.mcp-restore", WORLDS.parent / f"{world}.mcp-old"
    if old.is_dir() and not live.exists():      # an earlier restore stopped half-way: the world is the folder it set aside
        os.replace(old, live)
    if live.is_dir():
        if folder_hash(live) == pick["hash"]:
            return dict(report, note="The world already equals that backup; nothing was copied.", hash_checked=True)
        report["replaced_state_kept_as"] = backup_world(world, auto=True)["name"]
    for d in (tmp, old):
        if d.exists():
            shutil.rmtree(d)
    shutil.copytree(src, tmp)
    try:
        if folder_hash(tmp) != pick["hash"]:
            raise RemoteError("The copy of the backup didn't match it; the world was left as it was.")
        if live.is_dir():
            os.replace(live, old)
        os.replace(tmp, live)
    except OSError as e:
        if old.is_dir() and not live.exists():
            os.replace(old, live)
        raise RemoteError(f"Couldn't swap the world's folder ({e}); is something using its files? The world was left as it was.")
    finally:
        if tmp.exists():
            shutil.rmtree(tmp, ignore_errors=True)
    shutil.rmtree(old, ignore_errors=True)
    report["hash_checked"] = folder_hash(live) == pick["hash"]
    return report


def world_status(world=None):
    out = {"worlds_folder": str(WORLDS), "backup_folder": str(WORLD_BACKUPS), "worlds": []}
    for name in ([world] if world else world_names()):
        live = WORLDS / name
        if not live.is_dir():
            out["worlds"].append({"world": name, "error": "no such world"})
            continue
        files, size = folder_size(live)
        newest = max((p.stat().st_mtime for p in live.rglob("*") if p.is_file()), default=0)
        digest, backups = folder_hash(live), world_backups(name)
        out["worlds"].append({
            "world": name, "files": files, "mb": round(size / 1048576, 1),
            "last_saved": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(newest)) if newest else None,
            "same_as_backup": next((b["name"] for b in backups if b.get("hash") == digest), None),
            "backups_total": len(backups),
            "backups": [{k: b.get(k) for k in ("name", "made_text", "label", "auto", "mb")} for b in backups[:15]]})
    return out


# ---- copies of an asset before its graph is cleared -----------------------------------

def asset_file_info(asset):
    """{'file': where the asset is on disk, 'unsaved': whether the editor holds changes the file lacks}, or {'error'}."""
    try:
        return run_json(PY_ASSET_FILE, {"asset_path": asset}, timeout=60)
    except RemoteError as e:
        return {"error": str(e)[:160]}


def backup_before_clear(asset, graph, export_text=None, text_copy=True, info=None):
    """Before Ctrl+A and Delete in a graph: copy the asset's file aside, and write the graph's nodes as clipboard text.
    The file is the last saved state; the text is the graph as it is now, saved or not, and paste_graph puts it back.
    info: asset_file_info from before the marker paste, which itself counts as an unsaved change."""
    out, stamp = {}, time.strftime("%Y%m%d-%H%M%S")
    BACKUPS.mkdir(parents=True, exist_ok=True)
    unsaved = False
    try:
        info = info or asset_file_info(asset)
        if info.get("error"):
            raise RemoteError(info["error"])
        src = Path(info["file"]) if info.get("file") else None
        if src and src.is_file():
            dest = BACKUPS / f"{src.stem}-{stamp}{src.suffix}"
            shutil.copy2(src, dest)
            out["file"] = str(dest)
            unsaved = bool(info.get("unsaved"))
        else:
            out["file_note"] = "the asset has no file on disk yet (never saved), so there was no file to copy"
    except (RemoteError, OSError) as e:
        out["file_note"] = f"file not copied: {str(e)[:160]}"
    try:
        parsed = bpscan.parse_t3d(export_text if export_text is not None else export_mod_t3d(asset), keep_body=True) if text_copy else None
        existing = graphbuild.existing_nodes(parsed, graph) if parsed else {"paste": []}
        if existing["paste"]:
            text = graphbuild.assemble([], [], {}, "B" + format(int(time.time()) % 36 ** 6, "x").upper(), existing=existing)["text"]
            dest = BACKUPS / f"{asset.rstrip('/').rsplit('/', 1)[-1]}-{graph}-{stamp}.t3d"
            dest.write_text(text, encoding="utf-8")
            out["graph_text"] = str(dest)
            out["graph_nodes"] = len(existing["paste"])
    except graphbuild.SpecError as e:
        out["graph_text_note"] = f"no text copy of the graph: {e}"
    except (RemoteError, OSError) as e:
        out["graph_text_note"] = f"no text copy of the graph: {str(e)[:160]}"
    if unsaved:
        out["file_note"] = ("the asset had unsaved changes, which the file copy doesn't hold"
                            + ("; graph_text holds this graph as it was" if out.get("graph_text") else ""))
    how = []
    if out.get("file"):
        how.append("restore_asset(asset_path, backup_file=<file>) puts the saved file back")
    if out.get("graph_text"):
        how.append(f"paste_graph(file=<graph_text>, asset_path, clear=true, graph='{graph}') puts this graph's nodes back")
    if how:
        out["restore"] = "; ".join(how)
    prune_backups()
    return out


BACKUPS_KEEP = 300              # copies kept in exports/backups; the oldest beyond that go when a new one is made


def prune_backups(keep=None):
    """Keep the newest copies in exports/backups and remove the rest, so the folder doesn't grow for ever."""
    try:
        files = sorted((p for p in BACKUPS.iterdir() if p.is_file()), key=lambda p: p.stat().st_mtime, reverse=True)
        for old in files[BACKUPS_KEEP if keep is None else keep:]:
            old.unlink()
    except OSError:
        pass


def restore_asset(asset, backup):
    """Put an asset's file back from a copy of it and reload it in the editor. The file being replaced is kept."""
    if asset.startswith("/Game/"):
        raise RemoteError("Refusing: /Game is base-game content.")
    src = Path(backup)
    if not src.is_file():
        raise RemoteError(f"No such backup file: {src}")
    if run_json(PY_PIE_RUNNING, timeout=30).get("playing"):
        raise RemoteError("Play In Editor is running: stop it first (play_in_editor(action='stop')), then restore.")
    info = run_json(PY_ASSET_FILE, {"asset_path": asset}, timeout=60)
    if info.get("error"):
        raise RemoteError(info["error"])
    if not info.get("file"):
        raise RemoteError(f"Couldn't work out where {asset} is on disk.")
    dest = Path(info["file"])
    if dest.suffix.lower() != src.suffix.lower():
        raise RemoteError(f"{src.name} is not a {dest.suffix} file, so it can't be a copy of {dest.name}.")
    report = {"asset": info["package"], "file": str(dest), "restored_from": str(src)}
    BACKUPS.mkdir(parents=True, exist_ok=True)
    if dest.is_file():
        kept = BACKUPS / f"{dest.stem}-replaced-{time.strftime('%Y%m%d-%H%M%S')}{dest.suffix}"
        shutil.copy2(dest, kept)
        report["replaced_file_kept_as"] = str(kept)
    run_json(PY_CLOSE_ASSET, {"asset_path": asset}, timeout=60, remote_only=True)
    shutil.copy2(src, dest)
    report.update(run_json(PY_RELOAD_PACKAGE, {"package": info["package"]}, timeout=300, remote_only=True))
    report["note"] = ("The file on disk is the copy now and the editor has reloaded it, so changes to this asset since that copy are gone. "
                      "Compile the Blueprints that use it.")
    return report


# ---------------------------------------------------------------------------
# Tools
# ---------------------------------------------------------------------------

_LAST_SCALE = {}


def _json(r):
    """JSON text for a tool result; a dict with an 'error' key is reported as a tool error."""
    return json.dumps(r, indent=2, default=str), isinstance(r, dict) and bool(r.get("error"))


def _window(args):
    return wininput.find_window(args.get("window"))


PLAY_NET_MODES = {"standalone": 0, "listen_server": 1, "client": 2}      # EPlayNetMode: PIE_Standalone, PIE_ListenServer, PIE_Client


def parse_play_settings(text):
    """{net_mode, clients, separate_server, one_process} from the play settings object's text export."""
    if not text:
        return None
    def field(name, default=None):
        m = re.search(r"^\s*" + name + r"=(.*)$", text, re.M)
        return m.group(1).strip() if m else default
    return {"net_mode": field("PlayNetMode", "PIE_Standalone"), "clients": int(field("PlayNumberOfClients", "1") or 1),
            "separate_server": field("bLaunchSeparateServer", "False") == "True", "one_process": field("RunUnderOneProcess", "True") == "True"}


def lists_version():
    """The game version the data/ file lists were made from, from their names (retail-1.5-files...)."""
    names = sorted(p.name for p in DATA.glob("retail-*-files.json*"))
    m = re.match(r"retail-([\d.]+)-files", names[-1]) if names else None
    return m.group(1) if m else None


def version_mismatch(editor_version, lists):
    """A warning when the installed editor's major.minor isn't the one the file lists were made from, else None."""
    if not editor_version or not lists:
        return None
    short = ".".join(editor_version.split(".")[:2])
    if short == ".".join(lists.split(".")[:2]):
        return None
    return (f"The installed editor is {editor_version} and the file lists in data/ are from {lists}: the editor-only reference "
            "check may be out of date (see data/make_editor_list.py).")


def t_editor_status(args):
    node, nodes = REMOTE.find_node(wait=float(args.get("wait_seconds", 2)))
    wins = wininput.editor_windows()
    report = {"remote_execution": node is not None, "file_bridge": bridge_alive(),
              "windows": [w["title"] for w in wins],
              "hook_installed": paths.hook_installed(),
              "editor_install": str(EDITOR_ROOT) if EDITOR_ROOT else None,
              "editor_version": paths.editor_version()}
    note = version_mismatch(report["editor_version"], lists_version())
    if note:
        report["version_note"] = note
    if node is not None and not report["file_bridge"]:
        report["file_bridge_note"] = bridge_down() + ". Only the fallback for when a dialog blocks remote execution is missing."
    if report["windows"] or editor_process_running():
        report["memory"] = editor_memory()
        busy = upload_in_progress()
        if busy:
            report["upload"] = busy + " Don't close or restart the editor until it is done."
    driver = read_driver()
    if driver:
        report["last_driver"] = driver
        other = other_chat_note(driver)
        if other:
            report["last_driver"]["note"] = other[len("Note: "):]
    if node is not None or report["file_bridge"]:
        (HERE / "exports").mkdir(exist_ok=True)
        report.update(run_json(PY_STATUS, {"full": True, "settings_file": str(HERE / "exports" / "play_settings.t3d").replace("\\", "/")}, timeout=30))
        report["pie_settings"] = parse_play_settings(report.pop("play_settings_text", None))
        if report["pie_settings"]:
            report["pie_settings"]["note"] = ("what the next Play In Editor uses. The editor saves these when Play starts, so a value set by "
                                              "play_in_editor lasts for this session and persists across restarts once a Play has started with it.")
        if not report["open_mods"] and any("Mod Browser" in t for t in report["windows"]):
            report["hint"] = "The Mod Browser picker is open and no mod is loaded: use open_mod, or create one in the picker."
    elif not report["windows"]:
        report["hint"] = NOT_FOUND if EDITOR_ROOT is None else "The Mod Editor is not running: use launch_editor."
    elif not report["hook_installed"]:
        report["hint"] = "Editor is open but the startup hook isn't installed: run install.py, then restart the editor."
    else:
        report["hint"] = "Editor is open but not reachable: close any modal dialog, or restart it if the hook was installed after it started."
    if at_sign_in(wins):
        report["hint"] = (f"The editor is at its '{SIGN_IN}' window; the Mod Browser opens after that. launch_editor waits for it to sign in by itself, "
                          "and says what to do when it doesn't.")
    return json.dumps(report, indent=2, default=str)


# ---- starting the editor ------------------------------------------------------------
# The editor signs in to mod.io before it opens the Mod Browser. The Epic Games Launcher starts it with a sign-in code, and
# its "Logging In" window then closes by itself: within 2 s, as fast as mod.io answers, or in 4 when the saved sign-in was no
# longer good (seen on 1.6.0). Started directly it has no code, and with a sign-in that is no longer good it stays in that
# window until someone signs in by hand.

SIGN_IN = "Logging In"          # the sign-in window's title
SIGN_IN_WAIT = 20.0             # seconds it may be open before it is taken to be waiting for the user
SPLASH = "Unreal Editor - "     # how the splash screen's title starts; the main window's ends in "- Unreal Editor"


def started_windows(wins):
    """The windows that mean the editor is past its start: any but the splash screen and the sign-in window."""
    return [w for w in wins if w["title"].strip() != SIGN_IN and not w["title"].startswith(SPLASH)]


def at_sign_in(wins):
    """Whether the sign-in window is up, with nothing after it yet."""
    return any(w["title"].strip() == SIGN_IN for w in wins) and not started_windows(wins)


def start_editor():
    """Start the editor, through the Epic Games Launcher when it can be. Returns (whether it was, how in words)."""
    uri = paths.launch_uri(EDITOR_ROOT)
    if uri is None:
        why = "none of its install manifests is about this editor"
    elif paths.launcher_exe() is None:
        why = "it isn't installed"
    else:
        try:
            os.startfile(uri)
            return True, "through the Epic Games Launcher"
        except OSError as e:
            why = f"Windows couldn't open its link: {e}"
    subprocess.Popen([str(EDITOR_EXE)], cwd=str(EDITOR_EXE.parent), creationflags=0x00000008 | 0x00000200)  # DETACHED, NEW_GROUP
    return False, f"directly, not through the Epic Games Launcher ({why})"


def sign_in_text(started=None):
    """A tool's answer when the editor stays at its sign-in window. started: what start_editor returned, if this server started it."""
    text = (f"The editor is waiting at its '{SIGN_IN}' window: it did not sign in by itself, and the Mod Browser only opens after that. "
            "Signing in is for the user to do; this server clicks and types nothing there. ")
    if started and not started[0]:
        text += (f"It was started {started[1]}, so it has no Epic sign-in, and 'Login with Epic Games Store' does nothing. Ask the user to use "
                 "'Login with Mod.io' there, or to press Cancel (that quits the editor) and start the Mod Editor from the Epic Games Launcher.")
    elif started:
        text += ("It was started through the Epic Games Launcher, which normally signs it in: ask the user to sign in there, and to check that "
                 "the launcher itself is signed in. Cancel quits the editor.")
    else:
        text += ("If it was started any other way than by the Epic Games Launcher, 'Login with Epic Games Store' does nothing there: "
                 "restart_editor closes it and starts it through the launcher, which normally signs it in. Otherwise ask the user to sign in there.")
    return text + " When the Mod Browser shows, go on with open_mod."


def wait_until_started(wait, started=None):
    """Wait until the editor shows its Mod Browser (or an open mod) and answers; (text, is_error) for the tool. Stops early when
    it stays at its sign-in window, or when its process ends again. started: what start_editor returned, if this server started it."""
    how = " " + started[1] if started else ""
    began, signing_in, seen = time.time(), None, False
    while time.time() - began < wait:
        time.sleep(1.0)
        wins = wininput.editor_windows()
        if started_windows(wins) and (bridge_alive() or REMOTE.find_node(wait=0.5)[0]):
            return f"Editor started{how} and reachable. Windows: " + ", ".join(w["title"] for w in wins), False
        signing_in = (signing_in or time.time()) if at_sign_in(wins) else None
        if signing_in and time.time() - signing_in >= SIGN_IN_WAIT:
            return sign_in_text(started), True
        running = bool(wins) or editor_process_running()
        if seen and not running:
            return f"The editor was started{how} but closed again before it was ready. Cancel in its '{SIGN_IN}' window does that; else see read_editor_log.", True
        seen = seen or running
    if not seen:
        return (f"The editor was started{how}, but no editor process appeared in {wait:.0f} s."
                + (" Ask the user to look at the launcher: it may be signed out, updating, or asking something. The editor can still come up, so "
                   "check editor_status before starting it again." if started and started[0] else "")), True
    return (f"The editor is running but not ready after {wait:.0f} s; windows: {[w['title'] for w in wininput.editor_windows()]}. It may still be "
            "loading, a dialog may be open, or the startup hook isn't installed (run install.py, then restart the editor)."), True


def t_launch_editor(args):
    wait = float(args.get("wait_seconds", 180))
    wins = wininput.editor_windows()
    if started_windows(wins):
        return "Already running: " + ", ".join(w["title"] for w in wins)
    waited = time.time()
    while not wins and wininput.editor_pids() and time.time() - waited < 90:   # a process with no window: still exiting, or just starting
        time.sleep(1.0)
        wins = wininput.editor_windows()
    if wins:
        return wait_until_started(wait)             # already starting, or at its sign-in window: no second one
    if wininput.editor_pids():
        return ("An editor process is running with no window (exiting, or still starting): not launching a second one. "
                "Wait, or end it, then try again."), True
    if EDITOR_EXE is None or not EDITOR_EXE.is_file():
        return NOT_FOUND, True
    return wait_until_started(wait, start_editor())


def editor_process_running():
    """Whether the editor's process exists, windows or not (it keeps running for a while after its windows close)."""
    return bool(wininput.editor_pids())


def close_editor(wait=180.0, force=False):
    """Close the editor as the title bar's X would, and wait until its process is gone. Refuses while an upload is
    running, while packages are unsaved, and while the editor doesn't answer (its unsaved state can't be checked then);
    force skips the first and the last of those. The crash box the editor often shows at the very end of exit is
    dismissed. Returns the report dict."""
    wins = wininput.editor_windows()
    if not wins and not editor_process_running():
        return {"closed": False, "note": "The Mod Editor is not running."}
    report = {"windows_before": [w["title"] for w in wins]}
    if wins and not force:
        busy = upload_in_progress(wins)
        if busy:
            report.update(closed=False, error=busy + " Closing the editor now would cut it off, so it was left open. Wait until it is done "
                                                     "(read_editor_log(contains='LogModio')); force=true closes it anyway.")
            return report
    try:
        status = run_json(PY_STATUS, {"full": True, "settings_file": str(HERE / "exports" / "play_settings.t3d").replace("\\", "/")}, timeout=30)
        dirty = status.get("dirty_packages") or {}
        if dirty.get("content") or dirty.get("maps"):
            report.update(closed=False, dirty_packages=dirty,
                          error="Unsaved packages: save them (save_assets) or discard the changes in the editor first, so no Save Content dialog blocks the exit.")
            return report
        report["open_mods"] = [m["root"] for m in status.get("open_mods") or []]
    except RemoteError as e:
        if wins and not force:              # with no window left it is already on its way out, and there is nothing to ask
            report.update(closed=False, error=f"The editor isn't answering ({str(e)[:160]}), so its unsaved packages can't be checked and it was "
                                              "left open. A dialog may be open, or it is busy: look with editor_windows and editor_screenshot. "
                                              "force=true closes it anyway.")
            return report
        report["note"] = f"couldn't ask the editor about unsaved packages ({str(e)[:120]}); closing anyway"
    main = next((w for w in wins if "Unreal Editor" in w["title"] or "Mod Browser" in w["title"]), wins[0] if wins else None)
    before = {w["hwnd"] for w in wins}
    if main is not None:
        wininput.close_main_window(main)
    t0, deadline, dismissed = time.time(), time.time() + wait, []
    while time.time() < deadline:
        time.sleep(1.0)
        now = wininput.editor_windows()
        for w in now:
            if "crash" in w["title"].lower():                     # the exit-time crash box: no data is lost, it just needs closing
                wininput.close_window(w)
                dismissed.append(w["title"])
            elif w["hwnd"] not in before and w["title"].strip().lower().startswith("save"):
                # A window that opened because of the close and asks about saving. One that was already there and merely
                # has "save" in its name (an asset editor on BP_SaveStation) is not a dialog.
                report.update(closed=False, dialog=w["title"], error="A save dialog is open: answer it in the editor, then call close_editor again.")
                return report
        if not now and not editor_process_running():
            report.update(closed=True, seconds=round(time.time() - t0), dismissed=dismissed)
            return report
    report.update(closed=False, error=f"The editor is still running after {wait:.0f} s; windows: {[w['title'] for w in wininput.editor_windows()]}", dismissed=dismissed)
    return report


def t_close_editor(args):
    r = close_editor(float(args.get("wait_seconds", 180)), bool(args.get("force")))
    return json.dumps(r, indent=2), bool(r.get("error"))


def t_restart_editor(args):
    report = {"close": close_editor(float(args.get("wait_seconds", 180)), bool(args.get("force")))}
    if report["close"].get("error"):
        return json.dumps(report, indent=2), True
    launched = t_launch_editor({"wait_seconds": args.get("launch_seconds", 300)})
    report["launch"] = launched[0] if isinstance(launched, tuple) else launched
    if isinstance(launched, tuple) and launched[1]:
        return json.dumps(report, indent=2), True
    if args.get("mod_file"):
        opened = t_open_mod({"mod_file": args["mod_file"], "wait_seconds": args.get("open_seconds", 240)})
        report["open"] = opened[0] if isinstance(opened, tuple) else opened
        if isinstance(opened, tuple) and opened[1]:
            return json.dumps(report, indent=2), True
    return json.dumps(report, indent=2), False


def t_open_mod(args):
    mod_file = Path(args["mod_file"])
    if mod_file.is_dir():
        mod_file = next(iter(mod_file.glob("*.abfmod")), mod_file)
    if mod_file.suffix.lower() != ".abfmod" or not mod_file.is_file():
        return f"Not an .abfmod file: {mod_file}", True
    root = "/" + mod_file.stem
    try:
        if any(m["root"].lower() == root.lower() for m in run_json(PY_STATUS, timeout=20)["open_mods"]):
            return f"{root} is already open."
    except RemoteError:
        pass
    wins = wininput.editor_windows()
    if not started_windows(wins) and (wins or editor_process_running()):       # still starting: the picker comes after the sign-in
        text, failed = wait_until_started(float(args.get("wait_seconds", 240)))
        if failed:
            return text, True
        wins = wininput.editor_windows()
    picker = [w for w in wins if "Mod Browser" in w["title"]]
    if not picker:
        return ("The Mod Browser picker isn't open (another mod is loaded). Save your work, close the editor, "
                "then launch_editor and open_mod again." if wins else "The Mod Editor is not running: use launch_editor first."), True
    win = picker[0]
    l, t, r, b = win["rect"]
    wininput.click(win, (r - l) - 228, (b - t) - 30)               # "Browse..." (anchored bottom-right)
    deadline = time.time() + 10
    dialog = None
    while time.time() < deadline and dialog is None:
        time.sleep(0.5)
        dialog = next((w for w in wininput.editor_windows() if w["title"] == "Open Project"), None)
    if dialog is None:
        return "Clicked Browse... but no 'Open Project' dialog appeared; take an editor_screenshot to see why.", True
    def dialogs():
        # The file dialog and its "file name is not valid" message box share the title; the box is the smaller one.
        return sorted((w for w in wininput.editor_windows() if w["title"] == "Open Project"),
                      key=lambda w: -(w["rect"][2] - w["rect"][0]) * (w["rect"][3] - w["rect"][1]))

    for attempt in range(3):
        wininput.focus(dialog)
        time.sleep(0.8)                      # the file-name box takes focus a moment after the dialog shows
        wininput.set_clipboard(str(mod_file))
        wininput.keys("ctrl+a")
        time.sleep(0.2)
        wininput.keys("ctrl+v")              # one keystroke: typed characters get dropped while the dialog settles
        time.sleep(0.5)
        wininput.keys("enter")
        deadline = time.time() + float(args.get("wait_seconds", 240))
        outcome = "timeout"
        while time.time() < deadline:
            time.sleep(2)
            try:
                mods = run_json(PY_STATUS, timeout=20)["open_mods"]
            except RemoteError:
                continue                                             # editor may restart while opening
            if any(m["root"].lower() == root.lower() for m in mods):
                return f"Opened {root} from {mod_file.parent}"
            open_now = dialogs()
            if len(open_now) >= 2:                                   # the dialog rejected the path
                wininput.focus(open_now[-1])
                wininput.keys("enter")                               # OK on the message box
                time.sleep(0.6)
                outcome = "rejected"
                break
        if outcome == "timeout":
            return f"Sent the path, but {root} didn't open in time; take an editor_screenshot.", True
        remaining = dialogs()
        if not remaining:
            return f"The Open Project dialog closed without opening {root}; take an editor_screenshot.", True
        dialog = remaining[0]
    return f"The dialog rejected the path three times; take an editor_screenshot. Path sent: {mod_file}", True


def t_run_python(args):
    return format_result(execute(args["code"], timeout=float(args.get("timeout_seconds", 120))))


def t_evaluate_python(args):
    return format_result(execute(args["expression"], mode="eval", timeout=float(args.get("timeout_seconds", 60))))


def t_run_python_file(args):
    path = Path(args["path"]).resolve()
    if not path.is_file():
        return f"File not found: {path}", True
    return format_result(execute(script=path, script_args=args.get("args"),
                                 timeout=float(args.get("timeout_seconds", 300))))


def t_list_mods(args):
    return json.dumps(run_json(PY_LIST_MODS, {"include_assets": bool(args.get("include_assets"))}), indent=2, default=str)


def t_list_mod_templates(args):
    if EDITOR_ROOT is None:
        return NOT_FOUND, True
    out = []
    for d in sorted((EDITOR_ROOT / "ModTemplates").glob("TP_*")):
        defs = next(iter(d.rglob("TemplateDefs.ini")), None)
        name = desc = cats = None
        if defs:
            txt = defs.read_text(encoding="utf-8-sig", errors="replace")
            m = re.search(r'LocalizedDisplayNames=\(Language="en",Text="([^"]*)"', txt)
            name = m and m.group(1)
            m = re.search(r'LocalizedDescriptions=\(Language="en",Text="([^"]*)"', txt)
            desc = m and m.group(1)
            m = re.search(r"^Categories=(.*)$", txt, re.M)
            cats = m and m.group(1).strip()
        entry = {"template": d.name, "display_name": name, "category": cats, "description": desc}
        if args.get("include_files"):
            entry["assets"] = [str(p.relative_to(d)).replace("\\", "/") for p in d.rglob("*.uasset")]
        out.append(entry)
    return json.dumps(out, indent=2)


def t_find_assets(args):
    return json.dumps(run_json(PY_FIND_ASSETS, args, timeout=120), indent=2)


def t_get_row(args):
    return _json(run_json(PY_GET_ROW, args))


def t_set_row(args):
    return _json(run_json(PY_SET_ROW, args))


def t_save_assets(args):
    return _json(run_json(PY_SAVE, args))


def compile_blueprint(path, save=True, save_on_error=False):
    """Compile and report what the compiler said. A Blueprint with errors isn't saved unless asked."""
    mark = log_mark()
    r = run_json(PY_COMPILE, {"asset_path": path}, timeout=300)
    if r.get("error"):
        return r
    time.sleep(0.8)                 # the log file is written a moment after the compile
    name = path.rsplit("/", 1)[-1]
    errors, warnings = [], []
    for line in log_since(mark):
        msg = bpscan.compiler_message(line, name)        # this asset's lines only, by the file name in the log
        if msg:
            (errors if msg[1] == "error" else warnings).append(msg[2])
    r.update(ok=not errors, errors=errors, warnings=warnings)
    if save and (r["ok"] or save_on_error):
        r["saved"] = bool(run_json(PY_SAVE, {"asset_paths": [path]}).get(path))
    else:
        r["saved"] = False
    return r


def t_compile_blueprint(args):
    r = compile_blueprint(args["asset_path"], args.get("save", True), bool(args.get("save_on_error")))
    return json.dumps(r, indent=2), not r.get("ok")


def t_validate_assets(args):
    mark = log_mark()
    r = run_json(PY_VALIDATE, args, timeout=300)
    time.sleep(0.5)
    r["messages"] = [l for l in log_since(mark) if re.search(r"(LogContentValidation|AssetCheck|DataValidation): (Error|Warning)", l)][-40:]
    return json.dumps(r, indent=2, default=str), bool(r.get("invalid"))


def t_export_t3d(args):
    path = args["asset_path"]
    if path.startswith("/Game/"):
        return "Refusing: T3D-exporting a /Game Blueprint crashed this editor before. Export mod assets only.", True
    out = Path(args.get("out_file") or (HERE / "exports" / (path.strip("/").replace("/", "_") + ".t3d")))
    out.parent.mkdir(parents=True, exist_ok=True)
    r = run_json(PY_EXPORT_T3D, {"asset_path": path, "out_file": str(out).replace("\\", "/")}, timeout=120)
    if not r.get("ok"):
        return json.dumps(r), True
    r.update(t3d_errors(bpscan.read_t3d(out), args.get("node_prefix")))
    r["bytes"] = out.stat().st_size
    return json.dumps(r, indent=2)


def t_t3d_errors(args):
    text = args.get("text") or bpscan.read_t3d(args["file"])
    return json.dumps(t3d_errors(text, args.get("node_prefix")), indent=2)


def t_check_upload(args):
    d = args.get("mod_dir")
    if not d and args.get("mod_root"):
        mods = run_json(PY_LIST_MODS, {})
        d = next((m["dir"] for m in mods if m["root"].strip("/").lower() == args["mod_root"].strip("/").lower()), None)
        if not d:
            return f"Mod root {args['mod_root']} is not open in the editor; pass mod_dir instead.", True
    if not d:
        return "Pass mod_dir (the project folder holding the .uplugin) or mod_root.", True
    r = check_upload(d, args.get("ignore") or ())
    return json.dumps(r, indent=2), r["verdict"] == "FAIL"


def t_editor_windows(args):
    return json.dumps(wininput.editor_windows(bool(args.get("include_popups"))), indent=2)


def _point(win, args, xk, yk):
    f = 1 if args.get("window_pixels") else _LAST_SCALE.get(win["hwnd"], 1)
    return int(round(float(args[xk]) * f)), int(round(float(args[yk]) * f))


def _popup_note(pop):
    """Where a popup sits, in the main window's pixels and on screen."""
    try:
        main = wininput.find_window()
    except wininput.WinError:
        return ""
    l, t = main["rect"][:2]
    pl, pt, pr, pb = pop["rect"]
    return f"{pr - pl}x{pb - pt} at ({pl - l}, {pt - t}) in '{main['title']}' (screen {pl}, {pt})"


def t_editor_menu(args):
    """Open a menu with a click and return its picture: the popup is an untitled editor window of its own."""
    win = _window(args)
    x, y = _point(win, args, "x", "y")
    button = args.get("button", "right")
    before = {w["hwnd"] for w in wininput.editor_windows(True)}
    if args.get("hover_x") is not None and args.get("hover_y") is not None:
        wininput.focus(win)
        wininput.hover(win, *_point(win, args, "hover_x", "hover_y"))
        time.sleep(0.3)
        wininput.click(win, x, y, button, focus_first=False)
    else:
        wininput.click(win, x, y, button)
    deadline = time.time() + float(args.get("wait_seconds", 3))
    new = []
    while time.time() < deadline and not new:
        time.sleep(0.2)
        new = [w for w in wininput.popups() if w["hwnd"] not in before and wininput.menu_like(w)]   # not the button's tooltip
    if not new:
        return (f"Clicked {button} at window ({x}, {y}) in '{win['title']}', but no menu opened. "
                f"Popups open: {[_popup_note(p) for p in wininput.popups()]}"), True
    pop = wininput.largest_menu(new)
    time.sleep(0.3)                                             # let it finish drawing
    png, f, (w, h) = wininput.capture(pop, int(args.get("max_width", 1600)))
    _LAST_SCALE[pop["hwnd"]] = f
    SHOTS.mkdir(exist_ok=True)
    (SHOTS / "menu.png").write_bytes(png)
    note = (f"Menu open: popup '{pop['title']}', {_popup_note(pop)}; image scaled 1/{f}. Pick an item with "
            f"editor_click(window='{pop['title']}', x, y) in this image's pixels, or editor_keys(keep_menu=true, keys=[...]) "
            "(type-to-search menus take text); Escape closes it. Any click or key that focuses the window first closes the menu.")
    return {"content": [{"type": "image", "data": base64.b64encode(png).decode(), "mimeType": "image/png"},
                        {"type": "text", "text": note}], "isError": False}


def t_editor_drag(args):
    win = _window(args)
    x1, y1 = _point(win, args, "x1", "y1")
    x2, y2 = _point(win, args, "x2", "y2")
    wininput.drag(win, x1, y1, x2, y2, args.get("button", "left"), focus_first=not args.get("keep_menu"))
    return f"Dragged {args.get('button', 'left')} from window ({x1}, {y1}) to ({x2}, {y2}) in '{win['title']}'"


def t_screenshot(args):
    win = _window(args)
    png, f, (w, h) = wininput.capture(win, int(args.get("max_width", 1600)))
    _LAST_SCALE[win["hwnd"]] = f
    SHOTS.mkdir(exist_ok=True)
    path = SHOTS / ("latest.png" if not args.get("save_as") else Path(args["save_as"]).name)
    path.write_bytes(png)
    note = (f"Window '{win['title']}' {w}x{h}, image scaled 1/{f}. Click coordinates are image pixels "
            f"(editor_click scales them by {f}). Saved: {path}")
    if win.get("popup"):
        note += f" This is a popup (menu): {_popup_note(win)}."
    return {"content": [{"type": "image", "data": base64.b64encode(png).decode(), "mimeType": "image/png"},
                        {"type": "text", "text": note}], "isError": False}


def _scaled(win, args):
    f = 1 if args.get("window_pixels") else _LAST_SCALE.get(win["hwnd"], 1)
    return int(round(args["x"] * f)), int(round(args["y"] * f))


def t_click(args):
    win = _window(args)
    x, y = _scaled(win, args)
    keep = bool(args.get("keep_menu")) or bool(win.get("popup"))
    wininput.click(win, x, y, args.get("button", "left"), bool(args.get("double")), focus_first=not keep)
    return f"Clicked {args.get('button', 'left')}{' double' if args.get('double') else ''} at window ({x}, {y}) in '{win['title']}'"


def t_keys(args):
    win = _window(args)
    keep = bool(args.get("keep_menu")) or bool(win.get("popup"))
    if "x" in args and "y" in args:
        wininput.click(win, *_scaled(win, args), focus_first=not keep)
        time.sleep(0.3)
    elif keep:
        if not wininput.foreground_is_editor():
            return "The Mod Editor is not in front, and focusing it would close the menu; not sending keys.", True
    else:
        wininput.focus(win)
    # The first thing sent has to find this very window in front: if a dialog opened over it, or the focus didn't take,
    # the keys would act on another editor window. What follows may be meant for a window the first key opened.
    first = None if keep else win
    done = []
    for combo in args.get("keys") or []:
        wininput.keys(combo, int(args.get("hold_ms", 50)), expect=first)
        first = None
        done.append(combo)
        time.sleep(0.15)
    if args.get("text"):
        wininput.type_text(args["text"], expect=first)
        first = None
        done.append(f"typed {len(args['text'])} chars")
    if args.get("press_enter"):
        wininput.keys("enter", expect=first)
        done.append("enter")
    return f"Sent to '{win['title']}': {done}"


def asset_window(name):
    """The asset editor window for this asset name, if it has its own."""
    wins = [w for w in wininput.editor_windows() if name.lower() in w["title"].lower() and "Unreal Editor" not in w["title"]]
    exact = [w for w in wins if w["title"].rstrip("*").strip().lower() == name.lower()]
    return (exact or wins or [None])[0]


def open_asset_window(path, wait=20.0):
    """Open an asset's editor; returns (window, info). A user setting can dock editors in the main window instead."""
    info = run_json(PY_OPEN_ASSET, {"asset_path": path}, timeout=120)
    if info.get("error"):
        raise RemoteError(info["error"])
    deadline = time.time() + wait
    while time.time() < deadline:
        win = asset_window(info["name"])
        if win:
            return win, info
        time.sleep(0.3)
    return wininput.find_window(), info


def graph_point(win, widget=False):
    """A window pixel on empty graph: past the greyed-out default events in the middle of the panel, because a click on
    one of their comment bubbles would paste the text into the comment. A widget's graph panel is wider."""
    l, t, r, b = win["rect"]
    return int((r - l) * (0.80 if widget else 0.68)), int((b - t) * 0.40)


GRAPH_GREYS = ((34, 40), (49, 55))      # the graph's base and grid-line greys; the panels around it are darker, nodes and text boxes lighter


def is_graph_background(rgb):
    r, g, b = rgb
    return r == g == b and any(lo <= r <= hi for lo, hi in GRAPH_GREYS)


def empty_graph_point(win, widget=False, radius=20):
    """(x, y, how): a window pixel on empty graph, found by looking at the window. The usual point when only the grid
    is drawn around it, else the nearest spot in the graph panel that shows only the grid. A paste centres its nodes
    on the click, so after one the usual point is often under a node, or under a pin's text box, which would take the
    next paste as text. how: 'usual', 'found', or 'none' (nothing empty seen: the usual point, and the read-back decides)."""
    x0, y0 = graph_point(win, widget)
    try:
        raw, w, h = wininput.pixels(win)
    except wininput.WinError:
        return x0, y0, "unchecked"

    def empty(x, y):
        if not (radius <= x < w - radius and radius <= y < h - radius):
            return False
        return all(is_graph_background(wininput.pixel(raw, w, xx, yy))
                   for yy in range(y - radius, y + radius + 1, 4) for xx in range(x - radius, x + radius + 1, 4))

    if empty(x0, y0):
        return x0, y0, "usual"
    spots = [(int(w * fx / 100), int(h * fy / 100)) for fy in range(24, 81, 7) for fx in range(22, 75, 4)]
    spots.sort(key=lambda p: (p[0] - x0) ** 2 + (p[1] - y0) ** 2)
    for x, y in spots:
        if empty(x, y):
            return x, y, "found"
    return x0, y0, "none"


def show_event_graph(win, widget=False):
    """A new Blueprint opens on its Viewport tab and a widget on its Designer, so bring the graph forward. These are
    positions in the default layout. A click up there can't change anything, and callers check by reading the Blueprint back."""
    s = wininput.ui_scale(win)
    width = win["rect"][2] - win["rect"][0]
    if widget:
        wininput.click(win, int(width - 62 * s), int(80 * s))         # the Graph button, top right
    else:
        wininput.click(win, int(width * 0.15 + 394 * s), int(118 * s))  # the Event Graph tab, right of the left column
    time.sleep(0.8)


def keys_in(win, combo):
    """Press a combo only while this exact window is in front. Select-all, Delete and Paste go through here: the same
    keys in another editor window would act on what is there, and in the level editor that is the map's actors."""
    wininput.keys(combo, expect=win)


def clear_showing_graph(win):
    """Ctrl+A and Delete in the graph that has focus in this window."""
    keys_in(win, "ctrl+a")
    time.sleep(0.6)
    keys_in(win, "delete")
    time.sleep(0.8)


def paste_into(win, text, x, y, clear=False, settle=3.0):
    # One process for click, select-all, delete and paste, so the graph keeps keyboard focus.
    wininput.set_clipboard(text)
    wininput.click(win, x, y)
    time.sleep(0.5)
    if clear:
        clear_showing_graph(win)
        wininput.click(win, x, y)
        time.sleep(0.4)
    keys_in(win, "ctrl+v")
    time.sleep(settle)


def window_titles():
    return {w["title"] for w in wininput.editor_windows()}


def new_dialogs(before):
    """Windows that appeared since `before`: a paste can open one, like Fix Self Context Function References for a call
    to a function the Blueprint doesn't have. It blocks the editor until someone answers it."""
    return sorted(window_titles() - before - {"Message Log"})


HAS_CUSTOM_EVENT = re.compile(r"Class=\S*K2Node_CustomEvent ")

DIALOG_OPEN = ("The paste opened a dialog, which blocks the editor until it's answered. Read it with editor_screenshot, then close it with "
               "close_editor_window. A call to a function the Blueprint doesn't have does this: paste and compile the function first.")
NOTHING_ARRIVED = ("None of the nodes arrived, even with the Event Graph brought forward. Check the window with editor_screenshot: a graph has to be "
                   "showing (a data-only Blueprint needs 'Open Full Blueprint Editor' first), then pass x/y on empty graph.")


def paste_checked(text, asset=None, win=None, xy=None, clear=False, settle=3.0, end_comment=True, compile_it=False, save=True, graph=None,
                  literals=None):
    """Paste clipboard text, then read the Blueprint back and report what actually arrived. (report, is_error)
    graph: the graph the paste is meant for. clear only empties that graph (the Event Graph when none is named), and
    refuses when another one is showing; a paste with a graph named is an error when it lands elsewhere.
    literals (graphbuild.assemble's): each has to be on its pin afterwards, or the paste isn't ok."""
    if end_comment:
        text, _ = graphbuild.ensure_end_comment(text)
    check = graphbuild.lint(text)
    report = {"lint_warnings": check["warnings"]}
    if check["errors"]:
        report.update(ok=False, pasted=False, lint_errors=check["errors"])
        return report, True
    if asset is None and win is not None and "Unreal Editor" not in win["title"]:
        hits = run_json(PY_ASSET_BY_NAME, {"name": win["title"].rstrip("*").strip()}, timeout=60)["assets"]
        asset = hits[0] if len(hits) == 1 else None
    widget = False
    if asset:
        opened, info = open_asset_window(asset)
        win, widget = win or opened, info["widget"]
    elif win is None:
        win = wininput.find_window()
    def spot():
        """Where to click: the given point, else empty graph found by looking at the window, looked for afresh each
        time (the graph may have been brought forward, or cleared, since the last look)."""
        if xy:
            return xy
        px, py, how = empty_graph_point(win, widget)
        report["at"], report["spot"] = [px, py], how
        return px, py

    report.update(window=win["title"], at=list(xy) if xy else None)
    if not asset:
        if clear:
            report.update(ok=False, pasted=False, note="clear needs asset_path: without it, nothing can confirm a graph has focus before Ctrl+A and Delete.")
            return report, True
        paste_into(win, text, *spot(), settle=settle)
        report.update(ok=None, pasted=True, verified=False, note="Pasted but not checked: pass asset_path so the result can be read back.")
        return report, False

    def attempt(body, wait, lits=None):
        """Paste and read back. If nothing arrived the graph wasn't showing, so bring it forward once and try again."""
        titles = window_titles()
        paste_into(win, body, *spot(), settle=wait)
        dialogs = new_dialogs(titles)
        if dialogs:
            return {"nodes_found": 0, "ok": False, "dialogs": dialogs}
        result = graphbuild.verify(body, export_mod_t3d(asset), lits)
        if not result["nodes_found"] and not xy:
            show_event_graph(win, widget)
            paste_into(win, body, *spot(), settle=wait)
            result = graphbuild.verify(body, export_mod_t3d(asset), lits)
            result["brought_graph_forward"] = True
        return result

    before_text = export_mod_t3d(asset)
    before = bpscan.parse_t3d(before_text)
    if clear:
        want = graph or "EventGraph"
        on_disk = asset_file_info(asset)            # before the marker, which is itself an unsaved change
        marker = attempt(graphbuild.comment_block(), 1.0)
        if not marker["nodes_found"]:
            report.update(ok=False, pasted=False, hint=DIALOG_OPEN if marker.get("dialogs") else NOTHING_ARRIVED, dialogs=marker.get("dialogs", []))
            return report, True
        showing = next(iter(marker["landed_in"]), None)
        if showing != want:
            report.update(ok=False, pasted=False, showing=showing,
                          note=f"{showing} is showing, not {want}, so nothing was deleted or pasted. clear empties one whole graph: bring the "
                               f"{want} tab forward (open_asset with show_graph=true shows the Event Graph; for a function, open its tab), or "
                               f"pass graph='{showing}' if that is the graph to empty. The marker comment that landed in {showing} can be deleted.")
            return report, True
        # The marker landed in the graph asked for, so that graph has the focus: Ctrl+A and Delete act on it, not on
        # another graph's tab and not on the components of the Viewport tab.
        low = editor_memory().get("note")
        if low:
            report["memory_note"] = low
        report["backup"] = backup_before_clear(asset, want, before_text, info=on_disk)
        there = {n["name"] for n in before["nodes"] if n.get("graph") == want and n["class"] not in graphbuild.KEPT_NODES}
        clear_showing_graph(win)
        left = sorted(there & {n["name"] for n in bpscan.parse_t3d(export_mod_t3d(asset))["nodes"] if n.get("graph") == want})
        if left and len(left) == len(there):
            report.update(ok=False, pasted=False, not_cleared=left[:20],
                          note=f"Ctrl+A and Delete removed nothing from {want} (the graph may have lost the keyboard focus), so nothing was "
                               "pasted over it. Look at the window with editor_screenshot and try again.")
            return report, True
        if left:
            report["left_after_clear"] = left[:20]
        report["cleared"] = want
        if HAS_CUSTOM_EVENT.search(text):
            # The deleted custom events' functions stay in the compiled class until a compile, and a pasted custom event
            # whose name is taken gets renamed. Compile the emptied graph first; errors are expected and nothing is saved.
            report["compile_after_clear"] = compile_blueprint(asset, save=False)
    result = attempt(text, settle, literals)
    report.update(result, pasted=True, chars=len(text))
    if result.get("dialogs"):
        report.update(verified=False, hint=DIALOG_OPEN)
        return report, True
    report["verified"] = True
    if result["pure_nodes"]:
        report["lint_warnings"] = check["warnings"] + [
            f"{', '.join(result['pure_nodes'])}: a pure node has no exec pins, so the editor took off the ones in this text and joined the chain "
            "around it (joined_links). That graph is right. Leave those pins out next time."]
    sent = {n["name"] for n in bpscan.parse_t3d(text)["nodes"]}
    reused = sorted({n["name"] for n in before["nodes"]} & sent)
    if reused and not clear:
        report["note"] = (f"{len(reused)} node names were already in the Blueprint, so the editor renamed the new copies and they read as "
                          "missing. Use a new node-name prefix for each paste (build_graph does).")
    is_error = not result["ok"]
    elsewhere = sorted(str(g) for g in result["landed_in"] if g != graph) if graph and not clear else []
    dropped, renamed = graphbuild.dropped_event_hint(text, result), graphbuild.renamed_event_hint(result)
    lost = graphbuild.missing_literal_hint(result)
    if not result["nodes_found"]:
        report["hint"] = NOTHING_ARRIVED
    elif dropped:
        report["hint"] = dropped
    elif elsewhere:
        report["hint"] = (f"The nodes landed in {', '.join(elsewhere)}, not {graph}: that was the graph tab showing. Ctrl+Z in that window "
                          f"takes the paste back (editor_keys); then bring the {graph} tab forward and paste again.")
        report["ok"] = False
        is_error = True
    elif renamed:
        report["hint"] = renamed
    elif lost:
        report["hint"] = lost
    if compile_it and result["ok"] and not elsewhere:
        c = compile_blueprint(asset, save)
        report["compile"] = c
        is_error = not c.get("ok")
        if not c.get("ok"):
            report["compile_node_problems"] = t3d_errors(export_mod_t3d(asset))["problems"]
    return report, is_error


def merge_checked(text, asset, graph, settle=3.0, compile_it=False, save=True, literals=None):
    """Clear one graph of a Blueprint and paste text that holds its existing nodes plus new ones. Nothing is deleted
    until a marker paste proves that graph has focus. literals: the new nodes' (see paste_checked). (report, is_error)"""
    text, _ = graphbuild.ensure_end_comment(text)
    check = graphbuild.lint(text)
    report = {"graph": graph, "lint_warnings": check["warnings"]}
    if check["errors"]:
        report.update(ok=False, pasted=False, lint_errors=check["errors"])
        return report, True
    win, info = open_asset_window(asset)
    widget = info["widget"]
    report.update(window=win["title"])

    def land(body, wait, lits=None):
        titles = window_titles()
        px, py, how = empty_graph_point(win, widget)
        report["at"], report["spot"] = [px, py], how
        paste_into(win, body, px, py, settle=wait)
        dialogs = new_dialogs(titles)
        if dialogs:
            return {"nodes_found": 0, "landed_in": {}, "dialogs": dialogs, "ok": False}
        return graphbuild.verify(body, export_mod_t3d(asset), lits)

    on_disk = asset_file_info(asset)                # before the marker, which is itself an unsaved change
    marker = land(graphbuild.comment_block(), 1.0)
    if not marker["nodes_found"] and not marker.get("dialogs") and graph == "EventGraph":
        show_event_graph(win, widget)
        marker = land(graphbuild.comment_block(), 1.0)
        report["brought_graph_forward"] = True
    if marker.get("dialogs"):
        report.update(ok=False, pasted=False, dialogs=marker["dialogs"], hint=DIALOG_OPEN)
        return report, True
    showing = next(iter(marker["landed_in"]), None)
    if not showing:
        report.update(ok=False, pasted=False, hint=NOTHING_ARRIVED)
        return report, True
    if showing != graph:
        report.update(ok=False, pasted=False, showing=showing,
                      note=f"{showing} is showing, not {graph}, so nothing was changed. Open the {graph} tab and try again "
                           f"(the marker comment that landed in {showing} can be deleted).")
        return report, True
    # The marker landed in the graph asked for, so Ctrl+A and Delete act on it, not on components.
    low = editor_memory().get("note")
    if low:
        report["memory_note"] = low
    report["backup"] = backup_before_clear(asset, graph, text_copy=False, info=on_disk)     # build_graph wrote the graph's text already
    clear_showing_graph(win)
    report["cleared"] = graph
    if HAS_CUSTOM_EVENT.search(text):
        # The functions of the custom events just deleted stay in the compiled class until a compile, and a pasted custom
        # event whose name is taken gets renamed. Compile the emptied graph first; its errors are expected and nothing is saved.
        report["compile_after_clear"] = compile_blueprint(asset, save=False)
    count = len(re.findall(r"^\s*Begin Object ", text, re.M))
    result = land(text, max(settle, 1.0 + 0.02 * count), literals)
    report.update(result, pasted=True, chars=len(text))
    if result.get("dialogs"):
        report.update(verified=False, hint=DIALOG_OPEN)
        return report, True
    report["verified"] = True
    if result["pure_nodes"]:
        report["lint_warnings"] = check["warnings"] + [
            f"{', '.join(result['pure_nodes'])}: a pure node has no exec pins, so the editor took off the ones in this text and joined the chain "
            "around it (joined_links). That graph is right. Leave those pins out next time."]
    is_error = not result["ok"]
    if not result["ok"]:
        why = graphbuild.renamed_event_hint(result) or graphbuild.missing_literal_hint(result)
        report["hint"] = ((why + " " if why else "Part of the graph didn't come back. ")
                          + "The backup named in the build_graph report holds the old nodes as clipboard "
                          "text: paste_graph with that file, asset_path and clear=true restores them.")
    if compile_it and result["ok"]:
        c = compile_blueprint(asset, save)
        report["compile"] = c
        is_error = not c.get("ok")
        if not c.get("ok"):
            report["compile_node_problems"] = t3d_errors(export_mod_t3d(asset))["problems"]
    return report, is_error


def t_paste_graph(args):
    text = args.get("text") or bpscan.read_t3d(args["file"], errors="strict")
    win = _window(args) if args.get("window") else None
    xy = None
    if "x" in args and "y" in args:
        win = win or (open_asset_window(args["asset_path"])[0] if args.get("asset_path") else wininput.find_window())
        xy = _scaled(win, args)
    loaded = preload_paths(graphbuild.text_paths(text))       # a path the editor hasn't loaded is dropped by the paste
    report, is_error = paste_checked(text, args.get("asset_path"), win, xy, bool(args.get("clear")), float(args.get("settle_seconds", 3)),
                                     args.get("end_comment", True), bool(args.get("compile")), args.get("save", True), args.get("graph"))
    if loaded:
        report["loaded_first"] = loaded
    return json.dumps(report, indent=2), is_error


def t_open_asset(args):
    win, info = open_asset_window(args["asset_path"], float(args.get("wait_seconds", 20)))
    if args.get("show_graph"):
        show_event_graph(win, info["widget"])
    return json.dumps({"asset": info["asset"], "class": info["class"], "window": win["title"],
                       "docked_in_main_window": "Unreal Editor" in win["title"], "graph_point": graph_point(win, info["widget"])}, indent=2)


def t_close_asset(args):
    return _json(run_json(PY_CLOSE_ASSET, args, timeout=60))


# ---- building graphs from a node list ------------------------------------------

def editor_build():
    """Identifies the installed editor, so templates from an older build aren't reused."""
    try:
        bv = json.loads((EDITOR_ROOT / "Engine" / "Build" / "Build.version").read_text(encoding="utf-8-sig"))
        return f"{bv.get('MajorVersion')}.{bv.get('MinorVersion')}.{bv.get('PatchVersion')}-{bv.get('Changelist')}"
    except (OSError, ValueError, TypeError):
        return "unknown"


TEMPLATES = DATA / "node-templates.json"


def load_templates():
    build = editor_build()
    try:
        saved = json.loads(TEMPLATES.read_text(encoding="utf-8"))
        if saved.get("build") == build:
            # Versions before 2.3.3 kept what a wrong parent turned an event into (a custom event with no parameters)
            # and nodes the editor flagged, and before 2.7.2 a Spawn Actor or Add Component read while its class wasn't
            # loaded (no class, the bare node's pins); none is worth building from.
            return {k: v for k, v in saved["nodes"].items()
                    if graphbuild.usable_template(v) and v.get("class") != "K2Node_CustomEvent" and not graphbuild.lost_class(v)}
    except (OSError, ValueError, KeyError):
        pass
    return {}


def save_templates(nodes):
    TEMPLATES.parent.mkdir(exist_ok=True)
    TEMPLATES.write_text(json.dumps({"build": editor_build(), "nodes": nodes}), encoding="utf-8")


def probe_nodes(nodes, parent_asset=None, parent_class=None):
    """Paste nodes bare into a throwaway Blueprint and read back what the editor allocated: {template key: template}."""
    if run_json(PY_PIE_RUNNING, timeout=30).get("playing"):
        raise RemoteError("Play In Editor is running, and the throwaway Blueprint's window can't take a paste while it does. "
                          "Stop it with play_in_editor(action='stop'), then try again.")
    run = "McpProbe" + uuid.uuid4().hex[:8]
    items, keys = [], {}
    for n in nodes:
        key = graphbuild.template_key(n)
        if key not in keys:
            keys[key] = f"{run}_{len(items)}"
            items.append((keys[key], n))
    info = run_json(PY_PROBE_CREATE, {"name": "BP_" + run, "parent_asset": parent_asset, "parent_class": parent_class}, timeout=120)
    if info.get("error"):
        raise RemoteError(info["error"])
    removable = True
    try:
        deadline = time.time() + 20
        win = None
        while win is None and time.time() < deadline:
            win = asset_window("BP_" + run)
            time.sleep(0.3)
        if win is None:
            raise RemoteError("The throwaway Blueprint's window didn't appear.")
        show_event_graph(win, info["widget"])
        text, _ = graphbuild.ensure_end_comment(graphbuild.bare_text(items))
        titles = window_titles()
        # Clearing removes the default events: a pasted copy of one would turn into a custom event.
        paste_into(win, text, *empty_graph_point(win, info["widget"])[:2], clear=True, settle=1.5 + len(items) * 0.03)
        dialogs = new_dialogs(titles)
        if dialogs:
            removable = False       # deleting behind a dialog crashes the editor; the probe isn't saved, so it can stay
            raise RemoteError(f"Reading these nodes opened a dialog: {dialogs}. {DIALOG_OPEN}")
        export = export_mod_t3d(info["asset"])
        arrived = [n for n in bpscan.parse_t3d(export)["nodes"] if n["class"] == "EdGraphNode_Comment" and n.get("graph") == "EventGraph"]
        if not arrived:         # the end comment always pastes, so this is the window and not the nodes
            raise RemoteError("Couldn't paste into the throwaway Blueprint's Event Graph: its window may not use the default layout. "
                              "Reset it with Window > Load Layout > Default Editor Layout, or pass full pins with type 'raw'.")
        found = graphbuild.templates_from_export(export, [name for name, _ in items])
        for name, n in items:
            # The editor pasted something else: an event the parent doesn't have comes back as a custom event with no
            # parameters. Those pins are the wrong node's, so this is an error, and templates_for never keeps it.
            tpl, want = found.get(name), graphbuild.node_class(n)
            if tpl and tpl["class"] != want:
                why = ("that class has no event by this name; pass the asset_path or parent_class of a Blueprint whose parent has it"
                       if want == "K2Node_Event" else "the node as specified isn't valid there")
                found[name] = {"class": tpl["class"], "props": [], "pins": [],
                               "error": f"the editor turned this {want} into a {tpl['class']} when pasted under parent {info['parent']}: {why}."}
            elif graphbuild.lost_class(tpl):
                # Its pins are the bare node's, and the class would not reach the paste either. Never kept.
                found[name] = dict(tpl, error=f"the editor had no class {n.get('class')} when it read this node, so the node came back "
                                              "without it. Check the path: a Blueprint class is /Game/Folder/BP_Name.BP_Name_C.")
    finally:
        if removable:
            run_json(PY_PROBE_REMOVE, {"asset_path": info["asset"]}, timeout=60, remote_only=True)
    return {key: found.get(name) for key, name in keys.items()}


def event_check(nodes, parent_asset=None, parent_class=None):
    """{node id: error template} for `event` nodes whose owner the parent class doesn't descend from. The editor pastes
    such an event as a custom event with no parameters; a template of that once got cached and served to every later build.
    Interface events are left to the probe, and an unreachable editor skips the check (the probe will say so)."""
    events = [n for n in nodes if n.get("type") == "event" and n.get("owner")]
    if not events:
        return {}
    try:
        r = run_json(PY_EVENT_CHECK, {"parent_asset": parent_asset, "parent_class": parent_class,
                                      "events": [{"id": n["id"], "owner": n["owner"]} for n in events]}, timeout=60)
    except RemoteError:
        return {}
    out = {}
    for n in events:
        info = r.get("events", {}).get(n["id"]) or {}
        if info.get("owner_found") and not info.get("interface") and info.get("is_ancestor") is False:
            out[n["id"]] = {"class": "K2Node_Event", "props": [], "pins": [], "error": (
                f"event {n['function']} belongs to {n['owner']}, and the Blueprint's parent {r.get('parent')} doesn't descend from it, "
                "so the editor would paste it as a custom event with no parameters. Pass the asset_path or parent_class of a "
                "Blueprint whose parent has this event.")}
    return out


def preload_paths(paths):
    """Load the objects at these paths in the editor before a probe or a paste (PY_PRELOAD says why). Returns a summary
    for the reply: {} with nothing to load, a note when the editor couldn't be asked; 'missing' lists every path the editor
    has no object at."""
    unique, seen = [], set()
    for p in paths:
        p = graphbuild.load_path(p)
        if graphbuild.is_object_path(p) and p.lower() not in seen:
            seen.add(p.lower())
            unique.append(p)
    if not unique:
        return {}
    try:
        r = run_json(PY_PRELOAD, {"paths": unique}, timeout=600)
    except RemoteError as e:
        return {"asked": len(unique), "note": f"couldn't ask the editor to load them first: {str(e)[:200]}"}
    r = r if isinstance(r, dict) else {}
    loaded = list(r.get("loaded") or [])
    out = {"asked": len(unique), "already_loaded": r.get("already", 0), "loaded": loaded[:20]}
    if len(loaded) > 20:
        out["loaded_more"] = len(loaded) - 20
    for key in ("missing", "skipped", "seconds"):
        if r.get(key):
            out[key] = r[key]
    return out


def templates_for(nodes, parent_asset=None, parent_class=None):
    """({node id: template}, how many nodes needed the editor). A template with an error is returned, so the caller can
    say what's wrong, but never kept for later."""
    saved = load_templates()
    refused = event_check(nodes, parent_asset, parent_class)
    need = [n for n in nodes if n["id"] not in refused and not (graphbuild.is_stable(n) and graphbuild.template_key(n) in saved)]
    fresh = probe_nodes(need, parent_asset, parent_class) if need else {}
    keep = {graphbuild.template_key(n): fresh[graphbuild.template_key(n)] for n in need
            if graphbuild.is_stable(n) and graphbuild.usable_template(fresh.get(graphbuild.template_key(n)))}
    if keep:
        saved.update(keep)
        save_templates(saved)
    out = {}
    for n in nodes:
        key = graphbuild.template_key(n)
        out[n["id"]] = refused.get(n["id"]) or fresh.get(key) or saved.get(key)
    return out, len(need)


def named_nodes(nodes, asset=None):
    """Copies of the spec nodes, with an id on each. A call with no owner means the Blueprint's own function, and names
    that class outright: a self-context call to a function that isn't there opens a dialog that blocks the editor."""
    out = []
    for i, n in enumerate(nodes):
        n = dict(n, id=n.get("id") or f"n{i}")
        if not n.get("owner") and n.get("function") and n.get("type", "call") == "call":
            if not asset:
                raise graphbuild.SpecError(f"node {n['id']!r}: a call with no owner is the Blueprint's own function: pass asset_path, or give an owner.")
            name = asset.rstrip("/").rsplit("/", 1)[-1]
            n["owner"] = f"{asset}.{name}_C"
        out.append(n)
    return out


def t_discover_pins(args):
    try:
        nodes = named_nodes(args["nodes"], args.get("asset_path"))
        for n in nodes:
            graphbuild.describe(n)
    except graphbuild.SpecError as e:
        return str(e), True
    loaded = preload_paths([p for _, _, p in graphbuild.spec_paths(nodes)])     # a class or type not loaded is lost to the probe
    templates, probed = templates_for(nodes, args.get("asset_path"), args.get("parent_class"))
    out = []
    for n in nodes:
        t = templates.get(n["id"])
        if t is None:
            out.append({"id": n["id"], "error": "The editor refused this node: wrong class for that function, or it doesn't exist."})
        else:
            e = {"id": n["id"], "class": t["class"], "pins": graphbuild.pin_table(t)}
            if t.get("error"):
                e["error"] = t["error"]
            out.append(e)
    reply = {"nodes": out, "asked_editor_for": probed}
    if loaded:
        reply["loaded_first"] = loaded
    return json.dumps(reply, indent=2), any("pins" not in e for e in out)


def blocked_calls(text):
    """What the editor's Blueprint filter would block in this clipboard text."""
    nodes = bpscan.parse_t3d(text)["nodes"]
    result = bpscan.check_nodes(nodes, filter_dumps(bpscan.classes_used(nodes)))
    return [{"class": b["parent"], "member": b["member"], "kind": b["kind"]} for b in result["blocked"]]


def t_build_graph(args):
    spec = {}
    if args.get("spec_file"):
        spec = json.loads(Path(args["spec_file"]).read_text(encoding="utf-8-sig"))
    links = args.get("links") or spec.get("links") or []
    spec_nodes = args.get("nodes") or spec.get("nodes") or []
    merge = bool(args.get("merge", spec.get("merge")))
    graph_named = args.get("graph") or spec.get("graph")
    graph = graph_named or "EventGraph"
    asset = args.get("asset_path") or spec.get("asset_path")
    if not spec_nodes and not merge:
        return "Pass nodes (and links), or spec_file: a JSON file holding both.", True
    if (args.get("paste") or merge) and not asset:
        return "paste=true and merge=true need asset_path, the Blueprint to paste into.", True
    prefix = args.get("prefix") or "G" + format(int(time.time()) % 36 ** 6, "x").upper()
    try:
        nodes = named_nodes(spec_nodes, asset)
        for n in nodes:
            graphbuild.describe(n)
        existing = graphbuild.existing_nodes(bpscan.parse_t3d(export_mod_t3d(asset), keep_body=True), graph) if merge else None
    except graphbuild.SpecError as e:
        return str(e), True
    # Every object path of the list goes in loaded first: the editor looks a pasted path up only among loaded objects.
    paths = graphbuild.spec_paths(nodes)
    loaded = preload_paths([p for _, _, p in paths])
    templates, probed = templates_for(nodes, asset, args.get("parent_class"))
    built = graphbuild.assemble(nodes, links, templates, prefix, existing=existing)
    problems = built["problems"] + graphbuild.missing_path_problems(paths, built["literals"], loaded.get("missing"))
    report = {"prefix": prefix, "nodes": len(nodes), "links": built["links"], "asked_editor_for": probed,
              "problems": problems, "warnings": built["warnings"]}
    if loaded:
        report["loaded_first"] = loaded
    if merge:
        report["merge"] = {"graph": graph, "existing_nodes": len(existing["paste"]), "kept_nodes": [n["name"] for n in existing["kept"]],
                           "renamed": built["renamed"], "links_to_rewire": built["rewire"]}
    if problems:
        report["ok"] = False
        return json.dumps(report, indent=2), True
    out = Path(args.get("out_file") or (HERE / "exports" / "graphs" / f"{prefix}.t3d"))
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(built["text"], encoding="utf-8")
    report.update(file=str(out), node_names=built["names"])
    if merge and existing["paste"]:
        # The old nodes as clipboard text, under names of their own: what paste_graph with clear puts back if the merge goes wrong.
        backup = HERE / "exports" / "merge" / f"{prefix}-before.t3d"
        backup.parent.mkdir(parents=True, exist_ok=True)
        backup.write_text(graphbuild.assemble([], [], {}, prefix + "B", existing=existing)["text"], encoding="utf-8")
        report["merge"]["backup"] = str(backup)
        report["merge"]["restore"] = f"paste_graph(file=<backup>, asset_path='{asset}', clear=true) with the {graph} tab showing"
    try:
        report["blocked_by_upload_filter"] = blocked_calls(built["text"])
    except RemoteError as e:                 # the graph is still good; only this check is missing
        report["blocked_by_upload_filter"] = None
        report["filter_note"] = f"Couldn't ask the editor about the upload filter: {e}"
    if not args.get("paste"):
        report["ok"] = True
        if merge:
            report["merge"]["dry_run"] = "Nothing in the editor was changed. Pass paste=true to clear the graph and paste this text."
        return json.dumps(report, indent=2), False
    settle = float(args.get("settle_seconds", 3))
    if merge:
        pasted, is_error = merge_checked(built["text"], asset, graph, settle, bool(args.get("compile")), args.get("save", True),
                                         literals=built["literals"])
    else:
        pasted, is_error = paste_checked(built["text"], asset, clear=bool(args.get("clear")), settle=settle,
                                         compile_it=bool(args.get("compile")), save=args.get("save", True), graph=graph_named,
                                         literals=built["literals"])
    report["paste"] = pasted
    report["ok"] = not is_error
    return json.dumps(report, indent=2), is_error


# ---- workflows through the editor's menus -------------------------------------------
# Python can't add a Blueprint variable or a function override in this editor, but its menus can, and a menu is a popup
# window this server can open, picture and click. Positions are the default layout's, at 100% scaling, times the UI scale.

HEADER_GREYS = ((47, 47, 47), (56, 56, 56))     # a My Blueprint section header's band down the panel's left edge, plain and hovered


def section_headers(win):
    """y centres of the My Blueprint panel's section headers (Graphs, Functions, Macros, ...) from the window's pixels."""
    raw, w, h = wininput.pixels(win)
    s = wininput.ui_scale(win)
    x, out, start = int(8 * s), [], None
    for y in range(int(240 * s), h):
        band = wininput.pixel(raw, w, x, y) in HEADER_GREYS
        if band and start is None:
            start = y
        elif not band and start is not None:
            if y - start >= 24 * s:
                out.append((start + y) // 2)
            start = None
    return out


def open_menu_at(win, x, y, button="left", hover=None, wait=3.0):
    """Click, wait for a popup to appear, return it (the largest new one) or None."""
    before = {p["hwnd"] for p in wininput.popups()}
    wininput.focus(win)
    if hover:
        wininput.hover(win, *hover)
        time.sleep(0.3)
    wininput.click(win, x, y, button, focus_first=False)
    deadline = time.time() + wait
    while time.time() < deadline:
        time.sleep(0.2)
        new = [p for p in wininput.popups() if p["hwnd"] not in before and wininput.menu_like(p)]   # not the button's tooltip
        if new:
            time.sleep(0.3)
            return wininput.largest_menu(new)
    return None


def save_popup(pop, name):
    png, f, _ = wininput.capture(pop, 1600)
    SHOTS.mkdir(exist_ok=True)
    (SHOTS / name).write_bytes(png)
    return str(SHOTS / name)


def t_add_variable(args):
    """A Blueprint member variable, the way the editor allows: paste a Set node for a variable that doesn't exist yet,
    then pick "Create variable" from the node's context menu. The pin's type becomes the variable's."""
    asset, name = args["asset_path"], args["name"]
    before = bpscan.parse_t3d(export_mod_t3d(asset))["blueprint"].get("variables") or []
    if name in before:
        return json.dumps({"created": False, "note": f"{name} already exists", "variables": before}, indent=2)
    # The pin's type names its class or struct by path, and a paste drops a path the editor hasn't loaded: the variable
    # would get no type. So it goes in loaded first, and a path the editor has no object at stops here.
    loaded = preload_paths([args["obj"]]) if graphbuild.is_object_path(args.get("obj")) else {}
    if loaded.get("missing"):
        return json.dumps({"created": False, "loaded_first": loaded,
                           "error": f"the editor has no object at {args['obj']}: a Blueprint class is /Game/Folder/BP_Name.BP_Name_C, "
                                    "a struct /Game/Folder/S_Name.S_Name"}, indent=2), True
    pins = graphbuild.pin_type_fields(args.get("cat") or "int", args.get("obj"), bool(args.get("array")))
    node = {"id": "set", "type": "raw", "kind": "K2Node_VariableSet",
            "props": [f'VariableReference=(MemberName="{name}",bSelfContext=True)'],
            "pins": [f'CustomProperties Pin (PinId={graphbuild.new_id()},PinName="execute",PinType.PinCategory="exec",)',
                     f'CustomProperties Pin (PinId={graphbuild.new_id()},PinName="then",Direction="EGPD_Output",PinType.PinCategory="exec",)',
                     f'CustomProperties Pin (PinId={graphbuild.new_id()},PinName="{name}",{pins})']}
    node_name = "McpVar_" + uuid.uuid4().hex[:6]
    rep, err = paste_checked(graphbuild.bare_text([(node_name, node)]), asset, end_comment=False, settle=1.5)
    report = {"name": name, "paste": {k: rep.get(k) for k in ("ok", "at", "spot", "landed_in", "missing_nodes", "hint")}}
    if err or not rep.get("ok"):
        report.update(created=False, error="the Set node didn't arrive, so there was nothing to right-click")
        return json.dumps(report, indent=2), True
    ax, ay = rep["at"]
    win = wininput.find_window(rep["window"])
    s = wininput.ui_scale(win)
    title = (ax + int(50 * s), ay + int(6 * s))           # the pasted node's top-left is the paste click; its title bar runs right of it
    wininput.click(win, *title)
    time.sleep(0.3)
    pop = open_menu_at(win, *title, button="right")
    if pop is None:
        report.update(created=False, error="right-clicking the node's title opened no menu", node=node_name)
        return json.dumps(report, indent=2), True
    report["menu"] = save_popup(pop, "add_variable_menu.png")
    wininput.click(pop, int(100 * s), int(42 * s), focus_first=False)      # "Create variable 'X'", the first item
    time.sleep(0.8)
    after = bpscan.parse_t3d(export_mod_t3d(asset))["blueprint"].get("variables") or []
    report.update(created=name in after, variables=after)
    if not report["created"]:
        report["error"] = "the menu item didn't create the variable; look at the menu picture"
        return json.dumps(report, indent=2), True
    if not args.get("keep_node"):
        wininput.click(win, *title)
        time.sleep(0.3)
        keys_in(win, "delete")
        time.sleep(0.8)
        still = [n["name"] for n in bpscan.parse_t3d(export_mod_t3d(asset))["nodes"] if n["name"] == node_name]
        report["node_removed"] = not still
    else:
        report["node"] = node_name
    if args.get("compile", True):
        report["compile"] = compile_blueprint(asset, args.get("save", True))
    return json.dumps(report, indent=2), False


def display_name(fn):
    """How the editor shows a function name: words split at capitals and underscores (CanJump -> Can Jump, InteractWith_A ->
    Interact With A). A function with its own display name (meta DisplayName) differs; the menu picture shows those."""
    words = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", fn.replace("_", " "))
    return re.sub(r"\s+", " ", words).strip()


def t_override_function(args):
    """Override a parent function or event through My Blueprint's Override menu: hover the Functions header, open the
    dropdown that appears, type the name, pick the match."""
    asset, fn = args["asset_path"], args.get("function") or ""
    list_only = bool(args.get("list_only"))
    export = export_mod_t3d(asset)

    def present(text):
        return bool(re.search(r"(?:FunctionGraphs|UbergraphPages)\(\d+\)=\"[^\"]*'" + re.escape(fn) + "'\"", text)
                    or re.search(r'EventReference=\([^\n]*MemberName="' + re.escape(fn) + '"', text))

    if fn and present(export):
        return json.dumps({"overridden": False, "note": f"{fn} is already a graph or event of this Blueprint"}, indent=2)
    if not fn and not list_only:
        return "Pass function (the parent's function or event name), or list_only=true to see the menu.", True
    win, info = open_asset_window(asset)
    index = 1 if "UbergraphPages(0)=" in export else 0        # Functions is the second section when there is a Graphs section
    headers = []
    wininput.focus(win)
    wininput.hover(win, 400, 10)                               # off the panel: a hovered header is drawn in another grey
    for _ in range(12):                                        # a window that has just opened takes a moment to paint its panels
        headers = section_headers(win)
        if len(headers) > index:
            break
        time.sleep(0.5)
    report = {"function": fn, "window": win["title"], "section_headers_y": headers}
    if len(headers) <= index:
        report.update(overridden=False, error="couldn't find the Functions header in the My Blueprint panel (is the panel in its default place, on the left?)")
        return json.dumps(report, indent=2), True
    s = wininput.ui_scale(win)
    hy = headers[index]
    wininput.focus(win)
    wininput.hover(win, int(200 * s), hy)
    time.sleep(0.5)
    raw, w, h = wininput.pixels(win)
    # The button is a dark box (about x 269..345 at 100%) with light text in it, so count its dark pixels rather than read one.
    dark = sum(1 for x in range(int(266 * s), int(346 * s)) if wininput.pixel(raw, w, x, hy)[0] <= 20)
    report["override_button_dark_pixels"] = dark
    if dark < 15 * s:
        report.update(overridden=False, error=f"no Override button appeared on the header at y={hy} (hovering shows it when the parent has overridable functions)")
        return json.dumps(report, indent=2), True
    pop = open_menu_at(win, int(300 * s), hy, hover=(int(200 * s), hy))
    if pop is None:
        report.update(overridden=False, error="the Override button opened no menu")
        return json.dumps(report, indent=2), True
    def refresh(pop):
        return next((p for p in wininput.popups() if p["hwnd"] == pop["hwnd"]), None) or wininput.find_window("popup")

    def rows_of(pop):
        """Matching entries, from the popup's height: the search box alone is about 36 px, each row about 26, at 100%."""
        return max(0, round(((pop["rect"][3] - pop["rect"][1]) - 36 * s) / (26 * s)))

    # The list shows a native function by its display name with no spaces added (CanJump, ActorEndOverlap, End Play) and a
    # Blueprint parent's function with spaces (Activate Ragdoll), and the box matches a substring. So try the name's forms at
    # full length first, an exact single match preferred, and only then shorten the first form until something matches.
    def show(text):
        nonlocal pop
        wininput.keys("ctrl+a")
        if text:
            wininput.type_text(text)
        else:
            wininput.keys("delete")
        time.sleep(0.6)
        pop = refresh(pop)
        return rows_of(pop)

    stripped = re.sub(r"^(Receive|K2_)", "", fn)
    candidates = [args["search"]] if args.get("search") is not None else [c for c in dict.fromkeys((stripped, fn, display_name(stripped))) if c]
    typed, rows, first_hit = None, rows_of(pop), None
    for cand in candidates:
        rows = show(cand)
        if rows == 1:
            typed = cand
            break
        if rows and first_hit is None:
            first_hit = (cand, rows)
    if typed is None and first_hit is None and candidates and candidates[0]:
        text = candidates[0]
        while len(text) > 3:
            text = text[:-1]
            rows = show(text)
            if rows:
                typed = text
                break
    if typed is None and first_hit is not None:
        typed, rows = first_hit
        if show(typed) != rows:
            rows = rows_of(pop)
    report.update(typed=typed, rows=rows)
    report["menu"] = save_popup(pop, "override_menu.png")
    if list_only or typed is None or (rows > 1 and args.get("downs") is None):
        wininput.keys("esc")
        time.sleep(0.3)
        report["overridden"] = False
        if list_only:
            report["note"] = "list_only: the menu picture shows the parent's overridable functions" + (f" matching '{typed}'" if typed else "") + "; nothing was changed."
            return json.dumps(report, indent=2), False
        if typed is None:
            report["error"] = (f"no entry matched '{candidates[0]}' or any shorter start of it. The menu lists the parent's overridable functions by "
                               "the name the editor shows: pass search=<that text>, or list_only=true with search='' to see them all.")
        else:
            report["error"] = (f"{rows} entries match '{typed}' (see the menu picture, top to bottom; the list is sorted by name, so an exact "
                               "name usually comes first): pass downs=N to pick the Nth, with function=<its internal name>, or a longer search.")
        return json.dumps(report, indent=2), True
    for _ in range(int(args.get("downs") or 1)):
        wininput.keys("down")
        time.sleep(0.15)
    wininput.keys("enter")
    time.sleep(1.5)
    after = export_mod_t3d(asset)
    report["overridden"] = present(after)
    if not report["overridden"]:
        report["error"] = (f"a row was picked but nothing named {fn} appeared; the menu picture shows the rows matching '{typed}': "
                           "pass downs=N to pick the Nth row, and function=<the internal name> of that row")
        return json.dumps(report, indent=2), True
    report["kind"] = "function graph" if re.search(r"FunctionGraphs\(\d+\)=\"[^\"]*'" + re.escape(fn) + "'\"", after) else "event"
    if args.get("compile", True):
        report["compile"] = compile_blueprint(asset, args.get("save", True))
    return json.dumps(report, indent=2), False


AUDIT_LINE = re.compile(r"AssetAudit|AuditModAssets", re.I)
AUDIT_DONE = re.compile(r"Asset audit complete: (\d+) Error\(s\), (\d+) Warning\(s\), took ([\d.]+ ?m?s)")


def t_run_asset_audit(args):
    """The editor's own Asset Audit of the open mod, from the toolbar's flask menu; the result is read from the log."""
    main = wininput.find_window()
    s = wininput.ui_scale(main)
    width = main["rect"][2] - main["rect"][0]
    if width < 1150 * s:
        return f"The main window is {width} px wide; below about 1150 the flask button is behind the toolbar's >> overflow. Widen it.", True
    mark = log_mark()
    before_windows = window_titles()
    pop = open_menu_at(main, int(934 * s), int(78 * s), hover=(int(700 * s), int(78 * s)))
    if pop is None:
        return "The toolbar's flask menu didn't open at (934, 78); take an editor_screenshot of the main window to see the toolbar.", True
    menu = save_popup(pop, "audit_menu.png")
    wininput.click(pop, int(100 * s), int(106 * s), focus_first=False)   # "Audit mod assets"
    deadline = time.time() + float(args.get("timeout_seconds", 900))
    lines, changed, done = [], time.time(), None
    while time.time() < deadline:
        time.sleep(1.0)
        now = [l for l in log_since(mark) if AUDIT_LINE.search(l)]
        if len(now) != len(lines):
            lines, changed = now, time.time()
        done = next((m for l in lines for m in [AUDIT_DONE.search(l)] if m), None)
        if done or (lines and time.time() - changed > float(args.get("quiet_seconds", 6))):
            break
    strip = re.compile(r"^\[[^\]]*\]\[\s*\d+\]")
    report = {"menu": menu, "lines": len(lines),
              "errors": [l.split("AssetAudit:", 1)[-1].strip() for l in lines if re.search(r"AssetAudit: Error", l)],
              "warnings": [l.split("AssetAudit:", 1)[-1].strip() for l in lines if re.search(r"AssetAudit: Warning", l)],
              "other": [strip.sub("", l).strip() for l in lines if not re.search(r"AssetAudit: (Error|Warning)", l)][-30:],
              "new_windows": sorted(window_titles() - before_windows)}
    report["ran"] = bool(lines)
    if done:
        report["summary"] = {"errors": int(done.group(1)), "warnings": int(done.group(2)), "took": done.group(3)}
        found = next((re.search(r"Found (\d+) assets", l) for l in lines if "Found" in l), None)
        if found:
            report["summary"]["assets"] = int(found.group(1))
    elif lines:
        report["note"] = "No completion line within the wait: the audit may still be running; read_editor_log(contains='AssetAudit') later."
    else:
        report["note"] = "No audit lines reached the log: the menu item may have missed. See the menu picture; the item is the fourth row."
    if "Message Log" in report["new_windows"] and args.get("close_message_log", True):
        try:
            wininput.close_window(wininput.find_window("Message Log"))      # it opens to show the same lines; the log already has them
            report["message_log"] = "closed"
        except wininput.WinError:
            pass
    return json.dumps(report, indent=2), not lines or bool(report["errors"])


def set_play_settings(net_mode=None, clients=None):
    """Set the editor's PIE net mode ('standalone', 'listen_server', 'client' = a dedicated server plus the clients) and client
    count, and read them back. Returns the report dict."""
    if net_mode is not None and net_mode not in PLAY_NET_MODES:
        raise RemoteError(f"net_mode must be one of {sorted(PLAY_NET_MODES)}")
    (HERE / "exports").mkdir(exist_ok=True)
    r = run_json(PY_SET_PLAY, {"net_mode": PLAY_NET_MODES[net_mode] if net_mode is not None else None, "clients": clients,
                               "settings_file": str(HERE / "exports" / "play_settings.t3d").replace("\\", "/")}, timeout=30)
    r["pie_settings"] = parse_play_settings(r.pop("play_settings_text", None))
    r["note"] = "set for this editor session; the editor writes it to its ini when Play starts, and then it persists across restarts"
    return r


def t_play_in_editor(args):
    action = args.get("action", "start")
    if action == "stop":
        return json.dumps(run_json(PY_PIE_STOP, timeout=30))
    status = run_json(PY_STATUS, timeout=30)
    if status.get("play_in_editor"):
        return "Already playing."
    report = {}
    if args.get("net_mode") is not None or args.get("clients") is not None:
        report["settings"] = set_play_settings(args.get("net_mode"), args.get("clients"))
    if action == "settings":
        if not report:
            report["settings"] = set_play_settings()
        return json.dumps(report, indent=2)
    if args.get("backup_world", True):
        # Play saves the test world as it starts, so this is the last moment the world is still as someone left it.
        report["world_backup"] = auto_backup_worlds()
    low = editor_memory().get("note")
    if low:
        report["memory_note"] = low
    win = wininput.find_window()
    wininput.focus(win)
    wininput.keys("alt+p", 80, expect=win)
    deadline = time.time() + float(args.get("wait_seconds", 60))
    while time.time() < deadline:
        time.sleep(1.5)
        if run_json(PY_STATUS, timeout=30).get("play_in_editor"):
            report["started"] = "Play In Editor started (Alt+P). Stop with play_in_editor(action='stop')."
            return json.dumps(report, indent=2)
    report["error"] = "Sent Alt+P but no game world appeared. Is a map loaded (not 'Empty')? Is a dialog or the Message Log in the way?"
    return json.dumps(report, indent=2), True


def export_mod_t3d(path):
    if path.startswith("/Game/"):
        raise RemoteError("Refusing: T3D-exporting a /Game Blueprint crashed this editor before. Export mod assets only.")
    out = HERE / "exports" / (path.strip("/").replace("/", "_") + ".t3d")
    out.parent.mkdir(parents=True, exist_ok=True)
    r = run_json(PY_EXPORT_T3D, {"asset_path": path, "out_file": str(out).replace("\\", "/")}, timeout=120)
    if not r.get("ok"):
        raise RemoteError("export failed: " + json.dumps(r))
    return bpscan.read_t3d(out)


def t_inspect_blueprint(args):
    parsed = bpscan.parse_t3d(export_mod_t3d(args["asset_path"]), include_dead=bool(args.get("include_deleted")))
    nodes = parsed["nodes"]
    if args.get("graph"):
        nodes = [n for n in nodes if n.get("graph") == args["graph"]]
    if args.get("node_prefix"):
        nodes = [n for n in nodes if n["name"].startswith(args["node_prefix"])]
    out = {"blueprint": parsed["blueprint"], "graphs": parsed["graphs"], "node_count": len(nodes), "deleted_or_generated_nodes_not_counted": parsed["dead_nodes"]}
    calls = {}
    for n in nodes:
        for key in ("function", "event", "variable", "macro"):
            r = n.get(key)
            if r:
                calls.setdefault(key, set()).add((r.get("parent") or "self") + "." + r["name"])
    out["references"] = {k: sorted(v) for k, v in calls.items()}
    out["problems"] = [{"node": n["name"], "error": n.get("error"), "orphaned_pins": n.get("orphaned_pins")} for n in nodes if n.get("error") or n.get("orphaned_pins")]
    out["warnings"] = [{"node": n["name"], "warning": n["warning"]} for n in nodes if n.get("warning")]
    if args.get("include_nodes", True):
        slim = []
        for n in nodes[: int(args.get("limit") or 400)]:
            e = {"name": n["name"], "class": n["class"], "graph": n.get("graph")}
            if "live" in n:
                e["live"] = n["live"]
            for key in ("function", "event", "variable", "macro", "customFunctionName", "inputKey", "structType"):
                if n.get(key):
                    e[key] = n[key]
            if args.get("include_pins"):
                e["pins"] = n["pins"]
            slim.append(e)
        out["nodes"] = slim
    return json.dumps(out, indent=2)


_FILTER_DUMPS = {}


def filter_dumps(classes):
    """{class: what the editor's Blueprint filter says about it}, or None for a class it can't find.
    Game and engine classes are remembered: the rules only change when the editor restarts."""
    todo = [c for c in classes if c not in _FILTER_DUMPS]
    found = {}
    if todo:
        mark = log_mark()
        run_json(PY_FILTER_DUMP, {"classes": todo}, timeout=120)
        deadline = time.time() + 6
        while time.time() < deadline:
            time.sleep(0.4)             # the log file is written a moment later
            found = bpscan.parse_filter_dumps(log_since(mark))
            if all(c in found for c in todo):
                break
        for c in todo:
            if c.startswith(("/Script/", "/Game/")) and found.get(c) is not None:
                _FILTER_DUMPS[c] = found[c]
    return {c: _FILTER_DUMPS.get(c, found.get(c)) for c in classes}


def t_blueprint_filter_check(args):
    paths = list(args.get("asset_paths") or [])
    if args.get("mod_root"):
        found = run_json(PY_FIND_ASSETS, {"path": args["mod_root"], "limit": 2000}, timeout=120)
        paths += [a["path"] for a in found["assets"] if a["class"] in ("Blueprint", "WidgetBlueprint", "AnimBlueprint")]
    if not paths:
        return "Pass asset_paths (mod Blueprints) or mod_root.", True
    report = {"rules": None, "checked": [], "blocked": [], "not_checked": []}
    for p in paths:
        parsed = bpscan.parse_t3d(export_mod_t3d(p))
        dumps = filter_dumps(bpscan.classes_used(parsed["nodes"]))
        res = bpscan.check_nodes(parsed["nodes"], dumps)
        report["rules"] = report["rules"] or next((d["rules"] for d in dumps.values() if d), None)
        report["checked"].append({"asset": p, "nodes": len(parsed["nodes"]), "blocked": len(res["blocked"])})
        for b in res["blocked"]:
            b["asset"] = p
            report["blocked"].append(b)
        report["not_checked"] += [c for c in res["not_checked"] if c not in report["not_checked"]]
    report["verdict"] = "BLOCKED REFERENCES" if report["blocked"] else "OK"
    report["note"] = ("The editor's own Blueprint filter rules, applied to the function, event, variable and event dispatcher references of live "
                      "nodes, as its Asset Audit does. not_checked: classes the editor couldn't find. Parent-class override signatures and the "
                      "cloud cook's editor-only checks aren't covered, so run check_upload too.")
    return json.dumps(report, indent=2), bool(report["blocked"])


def t_get_game_row(args):
    return _json(run_json(PY_GET_GAME_ROW, args, timeout=120))


def t_create_row_asset(args):
    return _json(run_json(PY_CREATE_ROW_ASSET, args, timeout=120))


def t_load_map(args):
    return _json(run_json(PY_LOAD_MAP, args, timeout=float(args.get("timeout_seconds", 300))))


def t_console_command(args):
    return _json(run_json(PY_CONSOLE, args, timeout=60))


def t_pie_info(args):
    return _json(run_json(PY_PIE_INFO, args, timeout=30))


def t_delete_asset(args):
    return _json(run_json(PY_DELETE_ASSET, args, timeout=60, remote_only=True))


def t_close_window(args):
    win = wininput.find_window(args["window"])
    wininput.close_window(win)
    still = [w["title"] for w in wininput.editor_windows()]
    return f"Sent close to '{win['title']}'. Open now: {still}"


def t_read_editor_log(args):
    path = log_file(args.get("file"))
    if not path.is_file():
        logs = sorted(p.name for p in (SAVED_DIR / "Logs").glob("*.log"))
        return f"No log at {path}. Available: {logs}", True
    rx = re.compile(args["contains"], re.I) if args.get("contains") else None
    since = time.time() - float(args["since_minutes"]) * 60 if args.get("since_minutes") else None
    n = int(args.get("lines", 100))
    lines, whole = tail_log(path, n, rx, since, int(float(args.get("max_scan_mb", 64)) * (1 << 20)))
    note = "" if whole else " (stopped searching at max_scan_mb; older lines not read)"
    return f"{path}: last {len(lines)} matching lines{note}\n" + "\n".join(lines)


def t_test_world(args):
    action = args.get("action", "status")
    if action == "status":
        return json.dumps(world_status(args.get("world")), indent=2)
    worlds = world_names()
    world = args.get("world") or (worlds[0] if len(worlds) == 1 else None)
    if not world:
        return f"Pass world: {WORLDS} holds {len(worlds)} test worlds: {worlds}", True
    if action == "backup":
        b = backup_world(world, args.get("label"))
        out = {k: b.get(k) for k in ("world", "name", "new", "label", "files", "mb", "folder")}
        if not b["new"]:
            out["note"] = "A copy with these exact contents was already there, so no new one was made."
        return json.dumps(out, indent=2)
    if action == "restore":
        if not args.get("backup"):
            return (f"Pass backup: the name of the copy to put back. Copies of {world}, newest first: "
                    f"{[b['name'] for b in world_backups(world)][:15]}"), True
        return json.dumps(restore_world(world, args["backup"]), indent=2)
    return "action must be status, backup or restore.", True


def t_restore_asset(args):
    return json.dumps(restore_asset(args["asset_path"], args["backup_file"]), indent=2)


S = lambda **p: p  # noqa: E731
STR, NUM, INT, BOOL, OBJ = ({"type": "string"}, {"type": "number"}, {"type": "integer"}, {"type": "boolean"}, {"type": "object"})
WIN = {"type": "string", "description": "Part of the editor window title (default: the main editor window). See editor_windows."}
XY = {"x": NUM, "y": NUM, "window_pixels": {"type": "boolean", "description": "x/y are real window pixels, not screenshot pixels."}}

TOOLS = [
    ("editor_status", t_editor_status,
     "Call first. Whether the Mod Editor is running and reachable (remote execution / file bridge), which mod is open, the map, whether Play In Editor "
     "is running, the unsaved (dirty) packages, the Play In Editor settings the next session will use (net mode, client count: they persist across "
     "restarts), the editor's version and whether the file lists in data/ match it. Also: memory (what the editor holds and the PC has left, with "
     "a note when it is time to restart the editor), upload (a mod.io upload is running: don't close the editor), and last_driver (which chat's "
     "server drove the editor last and how long ago: another chat may be at work in it).",
     S(wait_seconds=NUM), []),
    ("launch_editor", t_launch_editor,
     "Start the Mod Editor and wait until its Mod Browser picker is open and it is reachable; then use open_mod. It is started through the Epic "
     "Games Launcher, which signs it in; without the launcher its exe is started directly. If it stays at its 'Logging In' window this says so "
     "after 20 s: only the user can sign in there.",
     S(wait_seconds=NUM), []),
    ("close_editor", t_close_editor,
     "Close the Mod Editor the way its title bar's X does, after checking nothing is unsaved (unsaved packages are an error: save or discard first), "
     "and wait until its process is gone; the crash box it often shows at the very end of exit is dismissed. Switching mods needs this: the picker only shows at start. "
     "It also refuses while a mod.io upload is running (the Upload Mod window is open, or the log shows a submission with no end yet) and while the "
     "editor doesn't answer, since its unsaved state can't be checked then; force=true skips those two checks, never the unsaved-packages one.",
     S(wait_seconds=NUM, force=BOOL), []),
    ("restart_editor", t_restart_editor,
     "close_editor, then launch_editor, then open_mod(mod_file) when given: the way to switch to another mod, or to test that rows and Blueprints really "
     "saved to disk (a fresh editor reads only what's on disk). Refuses what close_editor refuses; force as there. Stops, and says so, at a "
     "'Logging In' window that stays open.",
     S(mod_file=STR, wait_seconds=NUM, launch_seconds=NUM, open_seconds=NUM, force=BOOL), []),
    ("open_mod", t_open_mod,
     "Open a mod project (.abfmod file or its folder) from the Mod Browser picker via Browse... "
     "(the command line can't open one). Works only while the picker is showing.",
     S(mod_file=STR, wait_seconds=NUM), ["mod_file"]),
    ("run_python", t_run_python,
     "Run a multi-statement Python script inside the Mod Editor (`unreal` is available); print() output is returned. "
     "Runs on the editor's game thread: keep it short, never open modal dialogs, save assets explicitly. "
     "Mod row assets keep their data in the 'row' property. Python can't create Blueprint nodes: use paste_graph.",
     S(code=STR, timeout_seconds=NUM), ["code"]),
    ("evaluate_python", t_evaluate_python,
     "Evaluate one Python expression in the Mod Editor and return its repr.",
     S(expression=STR, timeout_seconds=NUM), ["expression"]),
    ("run_python_file", t_run_python_file,
     "Run a .py file inside the Mod Editor. `args` (an object) is available in the script as the ARGS dict, which is empty without args.",
     S(path=STR, args=OBJ, timeout_seconds=NUM), ["path"]),
    ("list_mods", t_list_mods,
     "Mods open in the editor: content root, project folder on disk, prefix, local_only, load_after, asset count (and assets with classes).",
     S(include_assets=BOOL), []),
    ("list_mod_templates", t_list_mod_templates,
     "The 36 official mod templates (TP_*): name, category, description. Works without the editor.",
     S(include_files=BOOL), []),
    ("find_assets", t_find_assets,
     "Search the asset registry: base-game assets under /Game, or a mod's under /<ModRoot>.",
     S(path=STR, name_contains=STR, class_name={"type": "string", "description": "Exact class name, e.g. DataTable, Blueprint, WidgetBlueprint."}, limit=INT), []),
    ("get_row", t_get_row,
     "Read a mod row asset (its 'row' struct as export text + field names), or a DataTable (row names, or one row as JSON via row_name).",
     S(asset_path=STR, row_name=STR, limit=INT), ["asset_path"]),
    ("set_row", t_set_row,
     "Edit a mod row asset's 'row' and save. `values`: plain JSON (str/number/bool); `expressions`: Python with `unreal` in scope "
     "for enums/structs/arrays; `import_text`: a whole export_text string. Keys may be dotted paths. Refuses /Game assets.",
     S(asset_path=STR, values=OBJ, expressions=OBJ, import_text=STR, save=BOOL), ["asset_path"]),
    ("save_assets", t_save_assets,
     "Save the given assets, or every dirty package when asset_paths is empty.",
     S(asset_paths={"type": "array", "items": STR}), []),
    ("compile_blueprint", t_compile_blueprint,
     "Compile a Blueprint and report the compiler's errors and warnings (ok, errors, warnings). Saves by default, "
     "but not when there are errors unless save_on_error.", S(asset_path=STR, save=BOOL, save_on_error=BOOL), ["asset_path"]),
    ("validate_assets", t_validate_assets,
     "Run Unreal's asset validators on assets or folders. Passing this does NOT mean the upload Asset Audit passes.",
     S(paths={"type": "array", "items": STR}), ["paths"]),
    ("export_t3d", t_export_t3d,
     "Export a MOD asset (Blueprint/widget) to T3D and report live nodes with compile errors or orphaned pins (filter by node_prefix). "
     "The file also holds deleted nodes and graphs the compiler generates; the report ignores them. Refuses /Game assets (that crashed the editor).",
     S(asset_path=STR, out_file=STR, node_prefix=STR), ["asset_path"]),
    ("t3d_errors", t_t3d_errors,
     "Report live nodes with ErrorMsg / orphaned pins in T3D text or a .t3d file.",
     S(file=STR, text=STR, node_prefix=STR), []),
    ("check_upload", t_check_upload,
     "Offline pre-upload check of a mod project folder (Upload zips the WHOLE folder): .md files (mod.io error 29200), dev files that would ship, "
     "/Game references that exist only in the editor (cloud cook fails), .uplugin version. Give mod_dir, or mod_root of an open mod. "
     "ignore: package paths (or parts) whose references are known to be fine, listed as ignored instead of failing the check.",
     S(mod_dir=STR, mod_root=STR, ignore={"type": "array", "items": STR}), []),
    ("editor_windows", t_editor_windows,
     "List the Mod Editor's open windows (main editor, asset editors, Mod Browser, PIE, dialogs). include_popups adds its untitled popup "
     "windows (an open menu, tooltips) as '<popup N>', topmost first.", S(include_popups=BOOL), []),
    ("editor_menu", t_editor_menu,
     "Open a menu by clicking (right-click a node's title for its context menu, left-click a toolbar or dropdown button) and return the "
     "menu's picture: it is a popup window of its own. hover_x/hover_y: a spot to hover first (toolbar buttons want it). Then pick an item with "
     "editor_click(window='popup', x, y) in the picture's pixels, or editor_keys(keep_menu=true, keys=['down', 'enter'], text=...); "
     "Escape closes it. A click or key that focuses a window first closes any open menu.",
     dict(XY, window=WIN, button={"type": "string", "enum": ["left", "right"]}, hover_x=NUM, hover_y=NUM, wait_seconds=NUM, max_width=INT), ["x", "y"]),
    ("editor_drag", t_editor_drag,
     "Drag the mouse from one point to another in a Mod Editor window, in steps: wires a pin to a pin (a pasted node to a function's entry, "
     "say), pans a graph with the right button. x1/y1/x2/y2 are pixels in that window's latest editor_screenshot image.",
     dict(x1=NUM, y1=NUM, x2=NUM, y2=NUM, window=WIN, button={"type": "string", "enum": ["left", "right"]},
          window_pixels={"type": "boolean", "description": "x/y are real window pixels, not screenshot pixels."}, keep_menu=BOOL), ["x1", "y1", "x2", "y2"]),
    ("editor_screenshot", t_screenshot,
     "Screenshot ONE Mod Editor window (never the desktop) and return the image. Works with the window in the background.",
     S(window=WIN, max_width=INT, save_as=STR), []),
    ("editor_click", t_click,
     "Click in a Mod Editor window. x/y are pixels in that window's latest editor_screenshot image. window='popup' clicks in the open menu "
     "(its editor_menu picture's pixels); keep_menu=true clicks elsewhere without focusing first, which would close an open menu.",
     dict(XY, window=WIN, button={"type": "string", "enum": ["left", "right"]}, double=BOOL, keep_menu=BOOL), ["x", "y"]),
    ("editor_keys", t_keys,
     "Focus a Mod Editor window (optionally click x/y first), then press key combos (e.g. ['ctrl+s'], ['alt+p'], ['delete']), "
     "type text, and/or press Enter. A key is a letter, a digit, a punctuation character (; = , - . / ` [ \\ ] ') or a name (enter, esc, tab, space, "
     "delete, home, f1-f12, plus, numpad0-9, ...). Keys only go to the editor when it is in front, and the first one only when the window named "
     "is the one in front (a dialog over it is an error that names the dialog). In PIE hold keys 300 ms+ (hold_ms). "
     "keep_menu=true (or window='popup') sends them without focusing first, so an open menu stays open: arrows, Enter, Escape, or text for a menu that searches.",
     dict(XY, window=WIN, keys={"type": "array", "items": STR}, text=STR, press_enter=BOOL, hold_ms=INT, keep_menu=BOOL), []),
    ("paste_graph", t_paste_graph,
     "Paste Blueprint clipboard text (T3D nodes) into the graph showing in a Blueprint's window, then read the Blueprint back and "
     "report any nodes or links that didn't arrive, and which graph they landed in. Give asset_path: it opens the Blueprint and enables the "
     "check, and brings the Event Graph forward if nothing arrives (for another graph, open its tab first). Lints first (duplicate pins, broken links) "
     "and adds a comment node at the end, because the editor drops the links of the last pasted node. clear = empty a graph first (needs asset_path): "
     "the graph named by graph, the Event Graph when none is named, and only when that graph is the tab showing: with another one showing nothing "
     "is deleted. Before it deletes, the asset's file and the graph's nodes are copied aside (backup; restore_asset or paste_graph put them back). "
     "graph without clear makes a paste that lands in another graph an error. compile = compile if the paste is clean. Paste in passes so custom "
     "events exist and are compiled before callers; calls to missing functions are dropped. A custom event that comes back under another name is "
     "an error (renamed_events). A pure node given exec pins isn't a failure: the editor joins the chain around it (pure_nodes, joined_links). "
     "Prefer build_graph for new logic.",
     dict(XY, window=WIN, asset_path=STR, text=STR, file=STR, clear=BOOL, graph=STR, settle_seconds=NUM, end_comment=BOOL, compile=BOOL, save=BOOL), []),
    ("open_asset", t_open_asset,
     "Open an asset's editor window (Blueprint, widget, material...) and return its window title for the other window tools. "
     "show_graph brings a Blueprint's Event Graph or a widget's Graph view forward; new ones open on the Viewport or Designer.",
     S(asset_path=STR, show_graph=BOOL, wait_seconds=NUM), ["asset_path"]),
    ("close_asset", t_close_asset,
     "Close every editor window open on an asset. Doesn't save.", S(asset_path=STR), ["asset_path"]),
    ("discover_pins", t_discover_pins,
     "The real pins of Blueprint nodes (name, direction, type, class, default), read from the editor: nodes are pasted into a throwaway "
     "Blueprint that is never saved and is deleted afterwards. Nodes use build_graph's format, e.g. {owner:'/Script/Engine.KismetSystemLibrary', function:'PrintString'}. "
     "Give asset_path to resolve that Blueprint's own functions and variables. Takes focus for a few seconds unless every answer is cached. "
     "Not while Play In Editor runs.",
     S(nodes={"type": "array", "items": OBJ}, asset_path=STR, parent_class=STR), ["nodes"]),
    ("build_graph", t_build_graph,
     "Build Blueprint nodes from a list, no T3D writing needed. Every pin name is checked against the pins the editor really allocates, "
     "and a wrong one is an error listing the real names. Returns the file and what the upload filter would block. With paste=true (needs asset_path) "
     "it also pastes and verifies; compile=true compiles a clean paste. Paste custom events and compile before pasting callers.\n"
     "Every asset or class path the list names is loaded in the editor first (loaded_first), since a paste drops a path the editor "
     "hasn't loaded; a path it has no object at is a problem, and a literal that still doesn't arrive fails the paste (paste.missing_literals).\n"
     "nodes: [{id, type, x?, y?, args?: {pin: literal default; on an object, class or soft reference pin, the object's or class's path}, "
     "element?: {cat, obj?} for wildcard pins}]. Types and their fields: "
     "call {owner?, function} (no owner = this Blueprint's own); array_call {function}; call_parent {owner, function}; event {owner, function}; "
     "custom_event {name, params?: [{name, cat (a float is cat real; an enum is cat byte with obj = the enum's path), obj?, array?}], rpc?: server|client|multicast, reliable?}; var_get / var_set {name, owner?}; cast {target}; branch; "
     "sequence {outputs?}; self; make_array {count, element}; make_struct / break_struct {struct}; foreach {element}; input_action {name, consume?}; "
     "spawn_actor / add_component {class}; create_delegate {function}; comment {text, width?, height?}; raw {kind, props? (['Key=Value'] lines or {Key: Value}, values written as given), pins?}.\n"
     "links: [['a.then', 'b.execute'], ['c.ReturnValue', 'd.InString']]. Exec pins are usually execute/then; see discover_pins. "
     "A paste can't link to nodes already in the graph: merge=true (needs asset_path; paste=true applies it, otherwise a dry run) re-pastes the "
     "graph's existing nodes together with the new ones after clearing it, so a link may name an existing node by the name inspect_blueprint shows, "
     "e.g. ['K2Node_CustomEvent_3.then', 'say.execute']. Existing nodes come back under new names (merge.renamed) with their links and positions; "
     "a backup of them as clipboard text is written first. A function's entry/result nodes can't be re-pasted: links to them are listed under "
     "merge.links_to_rewire. graph (default EventGraph) must be the tab showing; nothing is deleted until a marker paste proves it is. "
     "clear=true (without merge) empties that same graph before the paste, under the same rule, after copying the asset's file and the graph's "
     "nodes aside (paste.backup). A custom event that comes back under another name fails the paste (paste.renamed_events). "
     "spec_file: JSON file with nodes and links (and merge/graph/asset_path), for big graphs.",
     S(nodes={"type": "array", "items": OBJ}, links={"type": "array", "items": {"type": "array", "items": STR}}, spec_file=STR, asset_path=STR,
       parent_class=STR, prefix=STR, out_file=STR, paste=BOOL, clear=BOOL, compile=BOOL, save=BOOL, merge=BOOL, graph=STR, settle_seconds=NUM), []),
    ("add_variable", t_add_variable,
     "Add a member variable to a mod Blueprint (Python can't): pastes a Set node for it, picks 'Create variable' from the node's menu, "
     "removes the node (unless keep_node) and compiles. cat: bool, int, int64, real (float), byte, string, name, text, object/class/softobject/softclass "
     "(obj = class path), struct (obj = struct path), byte with obj = enum path; array=true for an array. The Blueprint's Event Graph must be showing.",
     S(asset_path=STR, name=STR, cat=STR, obj=STR, array=BOOL, keep_node=BOOL, compile=BOOL, save=BOOL), ["asset_path", "name"]),
    ("override_function", t_override_function,
     "Override a parent function or event in a mod Blueprint through My Blueprint's Override menu: finds the Functions header, hovers it, opens "
     "the dropdown, types the name as the list shows it (a native function by its display name without spaces, an event without its Receive "
     "prefix, a Blueprint parent's function with spaces: all three forms are tried, then shorter starts) or search, and picks a single match "
     "(downs = which row when several match); reads the Blueprint back to confirm. list_only=true just returns the menu's picture "
     "(search='' shows every overridable function). Needs the default panel layout.",
     S(asset_path=STR, function=STR, search=STR, downs=INT, list_only=BOOL, compile=BOOL, save=BOOL), ["asset_path"]),
    ("run_asset_audit", t_run_asset_audit,
     "Run the editor's own Asset Audit of the open mod (the upload's first check) from the toolbar's flask menu, and return what it logged: "
     "errors, warnings, the rest, and a summary from its completion line. Waits for that line, or until the log goes quiet (quiet_seconds, "
     "default 6) or timeout_seconds (900). Closes the Message Log it opens unless close_message_log=false. The main window must be about "
     "1150 px wide or more.", S(timeout_seconds=NUM, quiet_seconds=NUM, close_message_log=BOOL), []),
    ("play_in_editor", t_play_in_editor,
     "Start (Alt+P in the main window) or stop Play In Editor. Load a real map first (e.g. /Game/Maps/Facility); close the Message Log first. "
     "net_mode (standalone, listen_server, client = a dedicated server plus the clients) and clients set the editor's Play settings before starting; "
     "they persist across restarts, so editor_status shows them. action='settings' only sets or reads them. Before it starts, every test world "
     "that has changed since its last copy is copied aside (world_backup; Play saves the world as it starts): test_world restores one. "
     "backup_world=false skips that. memory_note says when the editor should be restarted first.",
     S(action={"type": "string", "enum": ["start", "stop", "settings"]}, net_mode={"type": "string", "enum": ["standalone", "listen_server", "client"]},
       clients=INT, wait_seconds=NUM, backup_world=BOOL), []),
    ("test_world", t_test_world,
     "The saved worlds Play In Editor loads (Saved/SaveGames/Editor/Worlds), which every Play session changes. action='status' (default): each "
     "world's size, when it was last saved, whether it equals one of this server's copies, and the copies, newest first. action='backup': copy a "
     "world aside now (label names the copy, e.g. 'before-tests'). action='restore': put a copy back (backup = its name), after copying the present "
     "world aside, with a whole-folder hash check; not while Play In Editor runs. world may be left out when there is only one. Copies live outside "
     "the editor's folders; play_in_editor makes one before each Play when the world has changed, and keeps the newest 20 of those.",
     S(action={"type": "string", "enum": ["status", "backup", "restore"]}, world=STR, label=STR, backup=STR), []),
    ("restore_asset", t_restore_asset,
     "Put a mod asset's file back from a copy of it (backup_file: the 'file' a clear reported under backup, or any earlier copy of the same "
     ".uasset) and reload it in the editor: for a graph cleared or pasted over by mistake. Closes the asset's editor window, keeps the file "
     "it replaces, and drops unsaved changes to that asset. Not while Play In Editor runs.",
     S(asset_path=STR, backup_file=STR), ["asset_path", "backup_file"]),
    ("get_game_row", t_get_game_row,
     "Read a base-game row as export text by kind + name (kind = snake_case of the game's <Kind>HandleFunctionLibrary: "
     "global_item, gear_item, weapon_item, craftable_item, deployable_item, pickup_item, food_and_gibs_item, pet_item, plant_item, "
     "recipe, chemistry_recipe, soup_recipe, buff_debuff, npc, pet, trait, ...). With no name: list row names (name_contains filter).",
     S(kind=STR, name=STR, name_contains=STR, limit=INT), ["kind"]),
    ("create_row_asset", t_create_row_asset,
     "Create a mod row asset (DataAssetFactory) of a *ModRowAsset class at asset_path inside a mod, e.g. "
     "/<Mod>/DataTables/ItemTable_Gear/MyHelmet with class GearItemModRowAsset. Optionally copy the row from a base-game row "
     "(copy_from_kind + copy_from_name, struct types must match) or from another mod row asset (copy_from_asset). "
     "row_name defaults to the asset name (the game adds the mod prefix). Then edit with set_row.",
     S(class_name=STR, asset_path=STR, copy_from_kind=STR, copy_from_name=STR, copy_from_asset=STR, row_name=STR, overwrite=BOOL),
     ["class_name", "asset_path"]),
    ("delete_asset", t_delete_asset,
     "Delete ONE mod asset. Never call it in a loop over many assets (that crashed the editor); delete a few, then let the editor settle.",
     S(asset_path=STR), ["asset_path"]),
    ("inspect_blueprint", t_inspect_blueprint,
     "Structure of a MOD Blueprint from its T3D export: parent class, variables, graphs with node counts, every function/event/variable "
     "reference, nodes with compile errors or orphaned pins, and (by default) the node list. Only live nodes unless include_deleted. Filter by graph or node_prefix.",
     S(asset_path=STR, graph=STR, node_prefix=STR, include_nodes=BOOL, include_pins=BOOL, include_deleted=BOOL, limit=INT), ["asset_path"]),
    ("blueprint_filter_check", t_blueprint_filter_check,
     "Check mod Blueprints against the editor's own Blueprint filter (the rules its upload Asset Audit enforces): lists every blocked "
     "function call, event, variable and event dispatcher with its node. Pass asset_paths or mod_root.",
     S(asset_paths={"type": "array", "items": STR}, mod_root=STR), []),
    ("load_map", t_load_map,
     "Load a map in the editor, e.g. /Game/Maps/Facility (needed before Play In Editor; a fresh mod opens on Empty).",
     S(map_path=STR, timeout_seconds=NUM), ["map_path"]),
    ("console_command", t_console_command,
     "Run an Unreal console command in the editor world or the running PIE game world (world='pie'), e.g. 'stat fps', 'slomo 2'.",
     S(command=STR, world={"type": "string", "enum": ["editor", "pie"]}), ["command"]),
    ("pie_info", t_pie_info,
     "While Play In Editor runs: map, player controllers, pawn classes and locations; optional pawn_properties to read (e.g. ['Invincible']).",
     S(pawn_properties={"type": "array", "items": STR}), []),
    ("close_editor_window", t_close_window,
     "Close one editor window by title (Message Log, a dialog, an asset editor, the PIE window). Refuses the main editor window.",
     S(window=STR), ["window"]),
    ("read_editor_log", t_read_editor_log,
     "Newest lines of the Mod Editor log, optional regex filter and time limit (works with the editor closed). Upload/mod.io errors are under LogModio.",
     S(lines=INT, contains={"type": "string", "description": "Case-insensitive regex."}, since_minutes=NUM, max_scan_mb=NUM, file=STR), []),
]
TOOL_MAP = {t[0]: t for t in TOOLS}
# Tools that change nothing in the editor or the mod (an export file under exports/ doesn't count), for clients that auto-allow those.
READ_ONLY_TOOLS = {"editor_status", "list_mods", "list_mod_templates", "find_assets", "get_row", "get_game_row", "editor_windows",
                   "editor_screenshot", "inspect_blueprint", "export_t3d", "t3d_errors", "blueprint_filter_check", "check_upload",
                   "read_editor_log", "pie_info"}
# Tools that take the mouse or keyboard, or change what the editor is doing as a whole. One of them runs at a time
# across every server process on the PC (LOCK), and each leaves a note of who drove last (DRIVER).
DRIVING_TOOLS = {"launch_editor", "close_editor", "restart_editor", "open_mod", "load_map", "editor_menu", "editor_drag", "editor_click",
                 "editor_keys", "paste_graph", "open_asset", "close_asset", "discover_pins", "build_graph", "add_variable",
                 "override_function", "run_asset_audit", "play_in_editor", "close_editor_window", "delete_asset", "restore_asset"}

INSTRUCTIONS = (
    "Tools for the official Abiotic Factor Mod Editor (custom Unreal 5.4.4 cooked editor, Python 3.11). Start with editor_status. "
    "Mods are plugins with an AbioticModConfig and per-row assets (e.g. /<Mod>/DataTables/ItemTable_Gear/<Row>) whose data is the 'row' property. "
    "Never edit or save /Game (base content); never T3D-export /Game Blueprints (crash); never delete many assets in one loop (crash). "
    "Python cannot create Blueprint nodes: use build_graph (it checks every pin against the editor), which pastes and verifies (merge=true links new nodes to a graph's existing ones); "
    "paste_graph takes T3D you already have. compile_blueprint reports compiler errors. "
    "Copied game Blueprints must pass the upload Asset Audit (Blueprint filter) and the cloud cook; run check_upload before an upload. "
    "Screenshots are per editor window only. Menus are popup windows: editor_menu opens one and shows it, editor_click(window='popup') picks. "
    "add_variable, override_function and run_asset_audit drive the editor's menus for what Python can't do. The user does mod.io uploads. "
    "The editor may be shared: editor_status says whether an upload is running (never close the editor then), how much memory it holds, and "
    "whether another chat drove it last. clear empties one named graph and copies it aside first; play_in_editor copies the test world first "
    "(test_world restores it)."
)


# ---------------------------------------------------------------------------
# MCP stdio (JSON-RPC 2.0, one message per line)
# ---------------------------------------------------------------------------

def send(msg):
    sys.stdout.buffer.write(json.dumps(msg, ensure_ascii=False).encode("utf-8") + b"\n")
    sys.stdout.buffer.flush()


def handle(req):
    method = req.get("method")
    params = req.get("params") or {}
    if method == "initialize":
        return {"protocolVersion": params.get("protocolVersion") or "2025-06-18",
                "capabilities": {"tools": {}},
                "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
                "instructions": INSTRUCTIONS}
    if method == "ping":
        return {}
    if method == "tools/list":
        return {"tools": [dict({"name": n, "description": d, "inputSchema": {"type": "object", "properties": p, "required": r}},
                               **({"annotations": {"readOnlyHint": True}} if n in READ_ONLY_TOOLS else {}))
                          for n, _, d, p, r in TOOLS]}
    if method == "tools/call":
        name = params.get("name")
        tool = TOOL_MAP.get(name)
        if not tool:
            return {"content": [{"type": "text", "text": f"Unknown tool {name}"}], "isError": True}
        driving, note, started = name in DRIVING_TOOLS, None, time.time()
        if driving:
            if not LOCK.acquire(LOCK_WAIT):
                d = read_driver() or {}
                return {"content": [{"type": "text", "text": (
                    f"Another chat's server (process {d.get('server_pid')}) has been driving the editor with {d.get('tool')} for more than "
                    f"{LOCK_WAIT:.0f} s, so {name} was not run. Try again when it is done.")}], "isError": True}
            note = other_chat_note(read_driver())
            write_driver(name, started)
        try:
            try:
                res = tool[1](params.get("arguments") or {})
                if isinstance(res, dict) and "content" in res:
                    out = res
                else:
                    text, is_error = res if isinstance(res, tuple) else (res, False)
                    out = {"content": [{"type": "text", "text": text}], "isError": bool(is_error)}
            except (RemoteError, wininput.WinError) as e:
                out = {"content": [{"type": "text", "text": str(e)}], "isError": True}
            except Exception:
                out = {"content": [{"type": "text", "text": traceback.format_exc()}], "isError": True}
        finally:
            if driving:
                write_driver(name, started, time.time())
                LOCK.release()
        if note:                # its own item, so a reply that is JSON stays JSON
            out["content"].append({"type": "text", "text": note})
        return out
    if req.get("id") is None:
        return None          # notification
    raise LookupError(method)


def main():
    log(f"starting {SERVER_VERSION}; editor install {EDITOR_ROOT}")
    for raw in sys.stdin.buffer:
        line = raw.strip()
        if not line:
            continue
        try:
            req = json.loads(line.decode("utf-8"))
        except ValueError:
            send({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}})
            continue
        rid = req.get("id")
        try:
            result = handle(req)
            if rid is not None:
                send({"jsonrpc": "2.0", "id": rid, "result": result})
        except LookupError as e:
            send({"jsonrpc": "2.0", "id": rid, "error": {"code": -32601, "message": f"Method not found: {e}"}})
        except Exception as e:
            send({"jsonrpc": "2.0", "id": rid, "error": {"code": -32603, "message": str(e)}})


if __name__ == "__main__":
    main()
