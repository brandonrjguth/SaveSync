"""Connect transferred installations to Steam and the save library."""

import http.client
import json
import os
import threading
from pathlib import Path

from .cloud_sync import CloudSync
from .discovery import find_prefix_saves, observe_prefix_saves, scan_prefix_save_candidates, scan_saves
from .library import checked_id, clean_path, overlap
from .snapshots import SaveError, path_kind, validate_names, write_json
from .steam_shortcuts import add_steam_shortcut, decky_bridge_installed
from .transfer import (
    PORT, Host, catalog, discover_hosts, download, game_files, install_parent, manifest_for, pair, sync_saves_lan,
)

HELPER_EXE_HINTS = (
    "unitycrashhandler", "crashreport", "crashhandler", "unins", "uninstall",
    "vcredist", "dxsetup", "redist", "ue4prereq", "ueprereq", "dotnet", "directx",
)


def rank_executables(names):
    def sort_key(name):
        stem = Path(name).stem.casefold()
        is_helper = any(hint in stem for hint in HELPER_EXE_HINTS)
        depth = name.count("/")
        return (is_helper, depth, name.casefold())

    return sorted(names, key=sort_key)


def queue_dir():
    return Path.home() / ".local/share/savesync/steam-queue"


def transfer_prefix(key):
    return Path.home() / ".local/share/savesync-prefixes" / checked_id(key)


def save_hint(library, key, game_root):
    if not key:
        return None
    game = library.state()["maps"].get(checked_id(key))
    if game is None:
        raise SaveError("Map the linked game's Windows save path before sharing.")
    path = Path(game["path"])
    if path != game_root and path.is_relative_to(game_root):
        return {"id": key, "base": "game", "path": path.relative_to(game_root).as_posix()}
    user = Path.home().resolve()
    if path != user and path.is_relative_to(user):
        relative = path.relative_to(user)
        for index, name in enumerate(relative.parts[:-1]):
            windows = {"appdata": "AppData", "documents": "Documents", "saved games": "Saved Games"}
            if name.casefold() in windows and (index == 0 or (
                    name.casefold() == "documents" and index == 1 and relative.parts[0].casefold().startswith("onedrive"))):
                parts = list(relative.parts[index:])
                parts[0] = windows[name.casefold()]
                if parts[0] == "AppData":
                    parts[1] = {"roaming": "Roaming", "local": "Local", "locallow": "LocalLow"}.get(
                        parts[1].casefold(), parts[1])
                return {"id": key, "base": "prefix", "path": "/".join(parts)}
    return {"id": key, "base": "", "path": ""}


class GameTransfers:
    def __init__(self, library):
        self.library = library
        self.cloud = CloudSync(library)
        self.role = "host" if os.name == "nt" else "deck" if not os.environ.get("TERMUX_VERSION") else ""
        self.host = Host(library.directory, library, lambda: not self.cloud.config.is_file())
        self.remembered_pc = library.directory / "lan-pc.json"
        self.session_invite = ""
        self.job = {}
        self.stopping = threading.Event()

    @property
    def receipts(self):
        return self.library.directory / "game-installs"

    def prefix_hints(self):
        if self.role != "deck":
            return {}
        hints = {}
        for path in sorted(self.receipts.glob("*.json")):
            try:
                hint = json.loads(path.read_bytes()).get("save")
                if isinstance(hint, dict) and hint.get("base") == "prefix" and hint.get("path"):
                    validate_names([hint["path"]], "directory")
                    hints[checked_id(hint["id"])] = hint["path"]
            except (OSError, ValueError, KeyError, TypeError, SaveError):
                continue
        return hints

    def library_status(self):
        state = self.library.games()
        hints = self.prefix_hints()
        for game in state["games"]:
            game["detecting"] = self.library.save_detection(game["id"]).is_file()
            game["can_detect"] = game["id"] in hints
        return state

    def installed_prefix(self, game_id, install):
        for path in sorted(self.receipts.glob("*.json")):
            try:
                record = json.loads(path.read_bytes())
                save_id = (record.get("save") or {}).get("id")
                if save_id == game_id or (install and record["target"] == install):
                    prefix = transfer_prefix(path.stem) / "pfx"
                    if (prefix / "drive_c").is_dir():
                        return str(prefix)
            except (OSError, ValueError, KeyError, AttributeError, TypeError, SaveError):
                continue
        return ""

    def discover_saves(self, data):
        state = self.library.state()
        title, prefix, install = (data.get(key, "").strip() for key in ("title", "prefix", "install"))
        game_id = data.get("id")
        installed_prefix = ""
        if self.role == "deck" and game_id:
            game = state["maps"].get(checked_id(game_id))
            relative = self.prefix_hints().get(game_id)
            if game and relative:
                matches = find_prefix_saves(title or game["title"], relative, game["mode"], prefix)
                if matches:
                    return matches
            if not prefix:
                installed_prefix = self.installed_prefix(game_id, (game or {}).get("install", ""))
                prefix = installed_prefix
        try:
            matches = scan_saves(state["ludusavi"], title, prefix, install)
        except SaveError:
            matches = scan_prefix_save_candidates(prefix, title) if prefix else []
            if not matches:
                raise
            return matches
        if installed_prefix:
            roots = [Path(installed_prefix).resolve()]
            if install:
                roots.append(clean_path(install))
            for result in matches:
                result["files"] = [
                    entry for entry in result["files"]
                    if any(Path(entry["path"]).resolve().is_relative_to(root) for root in roots)
                ]
            matches = [result for result in matches if result["files"]]
        if not matches and prefix:
            return scan_prefix_save_candidates(prefix, title)
        return matches

    def detect_save_location(self, data):
        self.only("deck")
        key = checked_id(data["id"])
        action = data["action"]
        session = self.library.save_detection(key)
        if action == "cancel":
            session.unlink(missing_ok=True)
            return {"message": "Save location detection cancelled."}
        if action not in ("start", "check"):
            raise SaveError("Unknown save location detection action.")
        game = next((entry for entry in self.library.games()["games"] if entry["id"] == key), None)
        relative = self.prefix_hints().get(key)
        if not game or not relative:
            raise SaveError("SaveSync needs the Windows save path from the game transfer to detect this location.")
        if self.library.pending(key).is_file():
            raise SaveError("Recover the interrupted restore before detecting the save location.")

        expected = {"path": game["path"], "mode": game["mode"], "relative": relative}
        if action == "start" and session.is_file():
            raise SaveError("Save location detection has already started.")
        current = observe_prefix_saves(relative, game["mode"])
        if action == "start":
            write_json(session, {**expected, "observed": current})
            return {"message": "Detection started."}
        if not session.is_file():
            raise SaveError("Start detection before making a test save.")
        saved = json.loads(session.read_bytes())
        if any(saved.get(field) != value for field, value in expected.items()):
            raise SaveError("The save configuration changed. Cancel detection and start again.")
        changed = []
        for path, files in current.items():
            before = saved["observed"].get(path, {})
            if any(before.get(name) != stamp for name, stamp in files.items()):
                changed.append(path)
        if len(changed) > 1:
            write_json(session, {**expected, "observed": current})
            return {"message": "More than one save location changed. Make one more save from the shortcut you use, close the game, then check again."}
        if not changed:
            return {"message": "No new save was detected. Make a save in the game, close it, then check again."}

        self.library.map_game({"id": key, "path": changed[0]})
        session.unlink()
        return {"message": "Detected and linked the active save location. Review the save status before syncing."}

    def status(self):
        result = {"role": self.role, "job": self.job.copy(), "cloud": self.cloud.config.is_file()}
        if self.role == "host":
            result.update(self.host.status())
        if self.role == "deck":
            result["remembered_pc"] = self.remembered_pc.is_file()
            result["default_parent"] = str(Path.home() / "Games")
            result["installs"] = []
            for path in sorted(self.receipts.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True):
                record = json.loads(path.read_bytes())
                if not Path(record["target"]).is_dir():
                    continue
                item = {"id": record["id"], "title": record["title"], "target": record["target"],
                        "steam": record["steam"], "save_message": record.get("save_message", ""),
                        "exe": record.get("exe", "")}
                item["needs_exe"] = bool(item["steam"]) and not item["exe"]
                file = queue_dir() / (record["id"] + ".json")
                item["shortcut"] = json.loads(file.read_bytes()).get("status", "pending") if file.is_file() else ""
                hint = record.get("save")
                item["save_id"] = hint.get("id", "") if isinstance(hint, dict) else ""
                prefix = transfer_prefix(record["id"]) / "pfx"
                if isinstance(hint, dict) and hint.get("base") == "prefix" and (prefix / "drive_c").is_dir():
                    item["prefix"] = str(prefix)
                result["installs"].append(item)
        return result

    def only(self, role):
        if self.role != role:
            raise SaveError("This action is available on Windows." if role == "host"
                            else "This action is available on Steam Deck.")

    def action(self, action, data):
        if action == "status":
            return self.status()
        if action in ("start", "stop", "scan", "share", "share_library", "remove", "forget_devices"):
            self.only("host")
        else:
            self.only("deck")
        if action == "start":
            self.host.start(data["address"])
            self.share_library_games()
        elif action == "stop":
            if self.job.get("running"):
                raise SaveError("Wait for the game folder scan to finish.")
            self.host.stop()
        elif action == "forget_devices":
            self.host.forget()
        elif action == "forget_pc":
            self.remembered_pc.unlink(missing_ok=True)
            self.session_invite = ""
        elif action == "scan":
            sources, _ = game_files(self.source_path(data["folder"]), exclude=self.excluded_paths())
            return {"executables": [name for name in sorted(sources) if Path(name).suffix.lower() == ".exe"][:300]}
        elif action == "remove":
            self.host.remove(data["id"])
        elif action == "share":
            self.share(data)
        elif action == "share_library":
            game_id = data.get("id")
            self.share_library_games({checked_id(game_id)} if game_id else None)
        elif action == "discover":
            return {"hosts": discover_hosts()}
        elif action == "connect":
            return self.connect(data)
        elif action == "sync_saves":
            return self.sync_saves(str(data.get("invite") or ""))
        elif action == "exes":
            return {"executables": self.list_executables(checked_id(data["id"]))}
        elif action == "download":
            self.fetch(data)
        elif action == "finish":
            exe = data.get("exe", "")
            if not isinstance(exe, str):
                raise SaveError("Invalid executable choice.")
            self.finish(checked_id(data["id"]), exe.strip())
        else:
            raise SaveError("Unknown transfer action.")
        return self.status()

    def excluded_paths(self):
        paths = [self.library.directory]
        shared = self.library.state()["shared"]
        if shared:
            paths.append(Path(shared) / "SaveSync-v1")
        return paths

    def source_path(self, value):
        root = clean_path(value)
        if path_kind(root) == "file":
            raise SaveError(f"Choose the game’s folder rather than a file (for example: {root.parent}).")
        if root in (Path(root.anchor), Path.home().resolve()):
            raise SaveError("Choose a specific game folder rather than an entire drive or your home folder.")
        if root.is_relative_to(self.library.directory):
            raise SaveError("The game folder cannot be inside SaveSync’s data folder.")
        shared = self.library.state()["shared"]
        if shared and root.is_relative_to(Path(shared) / "SaveSync-v1"):
            raise SaveError("The game folder cannot be inside SaveSync’s shared snapshot folder (SaveSync-v1).")
        return root

    def start_job(self, label, run):
        if self.job.get("running"):
            raise SaveError("Another game transfer task is already running.")
        self.job = {"running": True, "label": label}

        def worker():
            try:
                result = run()
                self.job = {"running": False, "label": label, **result}
            except (SaveError, OSError, ValueError, KeyError, TypeError, http.client.HTTPException) as error:
                self.job = {"running": False, "label": label, "error": str(error)}
            except Exception as error:
                self.job = {"running": False, "label": label, "error": f"Transfer failed: {error}"}

        threading.Thread(target=worker, name=label, daemon=True).start()

    def share(self, data):
        if self.host.server is None:
            raise SaveError("Start sharing on the LAN first.")
        if self.job.get("running"):
            raise SaveError("Another game transfer task is already running.")
        root = self.source_path(data["folder"])
        key = data.get("save_id")
        hint = save_hint(self.library, key, root)
        if key:
            review = self.library.review(key)
            if review["status"] == "upload":
                self.library.sync({"id": key, "token": review["token"], "choice": "auto"})
            elif review["status"] == "conflict":
                raise SaveError("Resolve the linked game's save conflict before sharing it.")
            elif review["status"] == "interrupted":
                raise SaveError("Recover the linked game's interrupted restore before sharing it.")
        title, executable = data["title"].strip(), data["exe"].strip()

        def prepare():
            def report(done, total):
                if self.job.get("running"):
                    self.job.update(done=done, total=total)

            manifest = manifest_for(
                root, title, executable, hint, exclude=self.excluded_paths(),
                progress=report, cancelled=self.stopping.is_set,
            )
            self.host.add(root, manifest)
            return {"message": "Game is ready to download on the Deck."}

        self.start_job("Preparing game folder", prepare)

    def share_library_games(self, game_ids=None):
        if self.role != "host" or self.host.server is None or self.job.get("running"):
            return
        state = self.library.state()
        entries = []
        for key, mapping in sorted(state["maps"].items(), key=lambda item: item[1].get("title", "").casefold()):
            if game_ids is not None and key not in game_ids:
                continue
            install = (mapping.get("install") or "").strip()
            if install:
                entries.append((key, mapping.get("title", "").strip(), install))
        if not entries:
            return

        def prepare():
            shared_count = 0
            skipped = []
            excluded = self.excluded_paths()
            for key, title, install in entries:
                if self.stopping.is_set() or self.host.server is None:
                    break
                try:
                    root = self.source_path(install)
                    hint = save_hint(self.library, key, root)
                    try:
                        review = self.library.review(key)
                        if review["status"] == "upload":
                            self.library.sync({"id": key, "token": review["token"], "choice": "auto"})
                    except SaveError:
                        pass
                    sources, _ = game_files(root, exclude=excluded)
                    exes = [name for name in sorted(sources) if Path(name).suffix.lower() == ".exe"]
                    executable = exes[0] if len(exes) == 1 else ""
                    manifest = manifest_for(root, title, executable, hint, exclude=excluded)
                    self.host.add(root, manifest)
                    shared_count += 1
                except (SaveError, OSError, ValueError, KeyError, TypeError) as error:
                    skipped.append(f"{title}: {error}")
            if shared_count and not skipped:
                noun = "game is" if shared_count == 1 else "games are"
                return {"message": f"{shared_count} library {noun} ready to download on the Deck."}
            if shared_count and skipped:
                return {"message": f"{shared_count} library game(s) ready. Skipped: {'; '.join(skipped[:3])}"}
            if skipped:
                return {"error": f"Could not share library game(s): {'; '.join(skipped[:3])}"}
            return {}

        label = "Preparing library game" if len(entries) == 1 else f"Preparing {len(entries)} library games"
        self.start_job(label, prepare)

    def share_library_game_if_active(self, game_id):
        if self.role == "host" and self.host.server is not None and not self.job.get("running"):
            self.share_library_games({game_id})

    def connect(self, data):
        if data.get("remembered"):
            if not self.remembered_pc.is_file():
                raise SaveError("Pair with the PC first.")
            saved = json.loads(self.remembered_pc.read_bytes())
            host = next((item for item in discover_hosts() if item.get("pin") == saved["pin"]), None)
            endpoint = f"{host['address']}:{host['port']}" if host else saved["endpoint"]
            invite = f"{endpoint}#{saved['pin']}#{saved['token']}"
            result = self.connected(invite)
            if endpoint != saved["endpoint"]:
                write_json(self.remembered_pc, dict(saved, endpoint=endpoint))
            return result
        raw_invite = str(data.get("invite") or "").strip()
        if "#" in raw_invite:
            return self.connected(raw_invite)
        code = str(data.get("code") or raw_invite).strip()
        address = str(data.get("address") or "").strip()
        raw_port = data.get("port")
        port = PORT
        if address and ":" in address:
            host_part, _, port_part = address.rpartition(":")
            if port_part.isdigit():
                address = host_part.strip()
                port = int(port_part)
        if raw_port not in (None, ""):
            try:
                port = int(raw_port)
            except (ValueError, TypeError) as error:
                raise SaveError("Invalid PC port.") from error
        if not address:
            hosts = discover_hosts()
            if not hosts:
                raise SaveError("No sharing PC was found on this network. Make sure Start sharing is active on the PC, or enter its IP address below.")
            if len(hosts) > 1:
                raise SaveError("Multiple PCs are sharing on this network. Choose your PC from the list above.")
            address = hosts[0]["address"]
            port = hosts[0]["port"]
        invite = pair(address, code, port)
        endpoint, pin, token = invite.split("#")
        result = self.connected(invite)
        write_json(self.remembered_pc, {"endpoint": endpoint, "pin": pin, "token": token})
        return result

    def connected(self, invite):
        games = catalog(invite)
        self.session_invite = invite
        saves = self.sync_saves(invite) if not self.cloud.config.is_file() else None
        return {"games": games, "invite": invite, "save_sync": saves}

    def sync_saves(self, invite=""):
        if self.cloud.config.is_file():
            raise SaveError("Sync saves from the game library using the cloud server.")
        active = (invite or self.session_invite).strip()
        if not active:
            raise SaveError("Connect to the PC first.")
        self.session_invite = active
        counts = sync_saves_lan(active, self.library)
        if counts.get("disabled"):
            return counts
        for path in sorted(self.receipts.glob("*.json")):
            try:
                record = json.loads(path.read_bytes())
                if Path(record["target"]).is_dir():
                    self.finish(record["id"], sync_lan=False)
            except (SaveError, OSError, ValueError, KeyError, TypeError):
                continue
        applied = self.library.auto_apply_all()
        return {"pulled": counts["pulled"], "pushed": counts["pushed"], "applied": applied}

    def fetch(self, data):
        parent = install_parent(data["folder"], self.library)
        key = checked_id(data["id"])
        receipt = self.receipts / (key + ".json")
        if receipt.is_file() and Path(json.loads(receipt.read_bytes())["target"]).is_dir():
            raise SaveError("This game is already downloaded. Its setup can be retried below.")
        invite, steam = data["invite"], data.get("steam") is True
        self.session_invite = invite

        def report(done, total):
            if self.stopping.is_set():
                raise SaveError("Download cancelled while closing SaveSync.")
            self.job.update(done=done, total=total)

        def record_install(manifest, target):
            record = {"id": key, "title": manifest["title"], "exe": manifest["exe"], "target": str(target),
                      "save": manifest.get("save"), "steam": steam, "save_message": ""}
            write_json(receipt, record)

        def install():
            manifest, _ = download(invite, key, parent, report, record_install)
            if not self.cloud.config.is_file():
                try:
                    sync_saves_lan(invite, self.library)
                except (SaveError, OSError, ValueError):
                    pass
            message = "Game downloaded."
            if steam and not manifest["exe"]:
                message = "Game downloaded. Choose its executable below to add it to Steam."
            return {"message": message, "installed": key}

        self.start_job("Downloading game", install)

    def list_executables(self, key):
        receipt = self.receipts / (key + ".json")
        if not receipt.is_file():
            raise SaveError("The game has not been downloaded.")
        target = Path(json.loads(receipt.read_bytes())["target"])
        sources, _ = game_files(target)
        exes = [name for name in sources if Path(name).suffix.lower() == ".exe"]
        return rank_executables(exes)[:300]

    def finish(self, key, exe="", sync_lan=True):
        if sync_lan and self.session_invite and not self.cloud.config.is_file():
            try:
                sync_saves_lan(self.session_invite, self.library)
            except (SaveError, OSError, ValueError):
                pass
        receipt = self.receipts / (key + ".json")
        if not receipt.is_file():
            raise SaveError("The game has not been downloaded.")
        record = json.loads(receipt.read_bytes())
        target = Path(record["target"])
        if exe:
            if "\\" in exe or exe.startswith("/") or ".." in exe.split("/") or Path(exe).suffix.lower() != ".exe":
                raise SaveError("Choose a Windows .exe inside the game folder.")
            record["exe"] = exe
        executable = target / record["exe"] if record["exe"] else None
        if executable is not None and path_kind(executable) != "file":
            raise SaveError("The downloaded executable is missing.")
        prefix = transfer_prefix(key)

        # Set up the save location and library entry before making the shortcut visible to Steam.
        record["save_message"] = self.link_saves(record, target, prefix)
        write_json(receipt, record)
        if record["steam"] and executable is not None:
            shortcut = queue_dir() / (key + ".json")
            if not shortcut.exists() or exe:
                if any(char in str(executable) for char in ('"', chr(36), chr(96), "\r", "\n")):
                    raise SaveError("The executable path has characters Steam cannot safely launch.")
                prefix.mkdir(parents=True, exist_ok=True)
                if decky_bridge_installed():
                    write_json(shortcut, {"title": record["title"], "exe": str(executable), "status": "pending"})
                else:
                    appid = add_steam_shortcut(record["title"], executable, prefix)
                    if appid is not None:
                        write_json(shortcut, {"title": record["title"], "exe": str(executable),
                                              "status": "added_direct", "appid": appid})
                    else:
                        write_json(shortcut, {"title": record["title"], "exe": str(executable), "status": "pending"})

    def link_saves(self, record, target, prefix):
        hint = record.get("save")
        hint_id = hint.get("id") if isinstance(hint, dict) else None
        try:
            ensured_id = self.library.ensure_game(record["title"], install=str(target), game_id=hint_id)
            key = checked_id(hint["id"]) if hint_id else ensured_id
            if key and self.library.save_detection(key).is_file():
                return "Finish detecting the active save location in Game library."
            games = self.library.games()["games"]
            game = next((entry for entry in games if entry["id"] == key), None)
            if game is None:
                game = next((entry for entry in games if entry["title"].casefold() == record["title"].casefold()), None)
                if game is not None:
                    key = game["id"]
            if game is None:
                return "Added to Game library. Connect to the PC to sync saves."
            if not game["path"]:
                if not hint or hint.get("base") not in ("game", "prefix") or not hint.get("path"):
                    return "Added to Game library. Open it there and select Set save location."
                if hint["base"] == "prefix" and not record["steam"]:
                    return "Added to Game library. Map the save location after adding the game to Steam."
                validate_names([hint["path"]], "directory")
                root = target if hint["base"] == "game" else prefix / "pfx/drive_c/users/steamuser"
                self.library.map_game({"id": key, "path": str(root / hint["path"]), "install": str(target)})
            if self.cloud.config.is_file():
                return "Save location linked. Choose a cloud save from the Game library."
            review = self.library.review(key)
            if review["status"] in ("download", "current"):
                self.library.sync({"id": key, "token": review["token"], "choice": "auto"})
                return "Linked and up to date. Use the Game library for later syncs."
            if review["status"] == "conflict":
                return "Save versions differ. Choose the progress to keep in Game library."
            if review["status"] == "upload":
                return "Local saves are ready to upload from Game library."
            return "Save location linked. Upload saves on the PC or connect to the PC to sync."
        except (SaveError, OSError, ValueError, KeyError, TypeError) as error:
            return f"Save setup needs attention: {error}"

    def complete_pending(self):
        key = self.job.get("installed")
        if not key or self.job.get("finished"):
            return
        self.job["finished"] = True
        try:
            self.finish(key)
        except (SaveError, OSError, ValueError, KeyError, TypeError) as error:
            self.job["error"] = f"Game downloaded. Setup needs attention: {error}"

    def close(self):
        self.stopping.set()
        self.host.stop()
