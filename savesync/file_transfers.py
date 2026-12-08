"""Share files and folders directly with another SaveSync device."""

import http.client
import json
import os
import shutil
import subprocess
import threading
from pathlib import Path

from .automation import browse_game_folder, windows_file_picker
from .library import checked_id, clean_path, overlap
from .snapshots import SaveError, path_kind, validate_names, write_json
from .transfer import FILE_PORT, Host, catalog, discover_hosts, download, manifest_for, pair
from .window import clean_subprocess_env


class FileTransfers:
    def __init__(self, library):
        self.library = library
        directory = library.directory / "file-transfer"
        self.host = Host(directory, namespace="files")
        self.peer_file = directory / "peer.json"
        self.invite = ""
        self.job = {}
        self.stopping = threading.Event()
        self.worker = None

    def protected(self, include_saves=True):
        state = self.library.state()
        paths = [self.library.directory]
        if state["shared"]:
            paths.append((Path(state["shared"]) / "SaveSync-v1").resolve())
        if include_saves:
            paths.extend(Path(item["path"]).resolve() for item in state["maps"].values() if item.get("path"))
        return paths

    def check_path(self, path):
        if any(overlap(path, protected) for protected in self.protected()):
            raise SaveError("Choose a path outside SaveSync data and configured save locations.")

    def start_job(self, label, work):
        if self.job.get("running"):
            raise SaveError("Wait for the current file transfer task to finish.")
        self.job = {"running": True, "label": label}

        def run():
            try:
                self.job = {"label": label, "message": work()}
            except (SaveError, OSError, ValueError, KeyError, TypeError, http.client.HTTPException) as error:
                self.job = {"label": label, "error": str(error)}

        self.worker = threading.Thread(target=run, name=label, daemon=True)
        self.worker.start()

    def status(self):
        sharing = self.host.status()
        return {
            "code": sharing["code"], "address": sharing["address"], "addresses": sharing["addresses"],
            "files": sharing["files"], "locked": sharing["locked"], "job": self.job.copy(),
            "remembered": self.peer_file.is_file(), "connected": bool(self.invite),
            "destination": str(Path.home() / "Downloads"),
        }

    def share(self, data):
        if self.host.server is None:
            raise SaveError("Start sharing first.")
        source = clean_path(data["path"])
        if source in (Path(source.anchor), Path.home().resolve()):
            raise SaveError("Choose a file or a specific folder to share.")
        if any(overlap(source, protected) for protected in self.protected(include_saves=False)):
            raise SaveError("Choose a source outside SaveSync's application and snapshot folders.")
        kind = path_kind(source)
        if kind not in ("file", "directory"):
            raise SaveError("Choose an existing file or folder to share.")
        validate_names([source.name], "directory")
        root = source.parent if kind == "file" else source

        def prepare():
            manifest = manifest_for(root, source.name, "", None, kind=kind)
            if self.stopping.is_set():
                raise SaveError("Sharing was cancelled.")
            self.host.add(root, manifest)
            return f"Now sharing {source.name}."

        self.start_job("Preparing share", prepare)

    def connect(self, data):
        if data.get("remembered"):
            if not self.peer_file.is_file():
                raise SaveError("Pair with a sender first.")
            peer = json.loads(self.peer_file.read_bytes())
            found = next((host for host in discover_hosts(FILE_PORT) if host["pin"] == peer["pin"]), None)
            endpoint = f"{found['address']}:{found['port']}" if found else peer["endpoint"]
            invite = f"{endpoint}#{peer['pin']}#{peer['token']}"
        else:
            address = data.get("address", "").strip()
            if not address:
                hosts = discover_hosts(FILE_PORT)
                if len(hosts) != 1:
                    raise SaveError("Choose a sender or enter its local IP address.")
                address = hosts[0]["address"]
            invite = pair(address, data["code"], FILE_PORT)
        entries = catalog(invite, "files")
        endpoint, pin, token = invite.split("#")
        write_json(self.peer_file, {"endpoint": endpoint, "pin": pin, "token": token})
        self.invite = invite
        return {"files": entries}

    def fetch(self, data):
        if not self.invite:
            raise SaveError("Connect to a sender first.")
        key = checked_id(data["id"])
        parent = clean_path(data["destination"])
        if parent == Path(parent.anchor) or any(
            parent.is_relative_to(protected) for protected in self.protected()
        ):
            raise SaveError("Choose a destination outside SaveSync data and configured save locations.")
        invite = self.invite

        def report(done, total):
            if self.stopping.is_set():
                raise SaveError("Download cancelled while closing SaveSync.")
            self.job.update(done=done, total=total)

        def receive():
            parent.mkdir(parents=True, exist_ok=True)
            _, target = download(invite, key, parent, report, plain=True, check_target=self.check_path)
            return f"Downloaded to {target}"

        self.start_job("Downloading", receive)

    def action(self, action, data):
        if action == "discover":
            return {"hosts": discover_hosts(FILE_PORT)}
        if action == "connect":
            return self.connect(data)
        if action == "catalog":
            return {"files": catalog(self.invite, "files") if self.invite else []}
        if action == "browse":
            return browse_path(data.get("path", ""), data.get("kind") == "directory")
        if action == "start":
            self.host.start(data["address"], FILE_PORT)
        elif action == "stop":
            if self.job.get("running"):
                raise SaveError("Wait for the current file transfer task to finish.")
            self.host.stop()
        elif action == "share":
            self.share(data)
        elif action == "remove":
            self.host.remove(data["id"])
        elif action == "download":
            self.fetch(data)
        elif action == "disconnect":
            self.invite = ""
        elif action != "status":
            raise SaveError("Unknown file transfer action.")
        return self.status()

    def close(self):
        self.stopping.set()
        self.host.stop()
        if self.worker is not None:
            self.worker.join(timeout=1)


def browse_path(value, directory):
    start = Path.home()
    if value.strip():
        try:
            path = clean_path(value)
            start = path if path.is_dir() else path.parent if path.parent.is_dir() else start
        except (SaveError, OSError):
            pass
    title = "Choose a folder" if directory else "Choose a file"
    if os.name == "nt":
        if directory:
            return browse_game_folder(str(start), title)
        return windows_file_picker(start, title, "All files (*.*)|*.*")
    if picker := shutil.which("kdialog"):
        args = [picker, "--title", title, "--getexistingdirectory" if directory else "--getopenfilename", str(start)]
    elif picker := shutil.which("zenity"):
        args = [picker, "--file-selection", "--title=" + title, "--filename=" + str(start) + os.sep]
        if directory:
            args.append("--directory")
    else:
        raise SaveError("Enter the path directly on this device.")
    result = subprocess.run(args, capture_output=True, text=True, timeout=300, env=clean_subprocess_env())
    return {"path": result.stdout.strip() if result.returncode == 0 else ""}
