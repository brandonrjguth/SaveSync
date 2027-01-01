"""Share files and folders directly with another SaveSync device."""

import http.client
import json
import os
import shutil
import subprocess
import threading
import time
import uuid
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
        self._job_lock = threading.Lock()
        self._prep_cancel = threading.Event()
        self.queue = []
        self._queue_lock = threading.Lock()
        self._queue_cancels = {}
        self._queue_worker = None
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
        with self._job_lock:
            if self.job.get("running"):
                raise SaveError("Wait for the current file transfer task to finish.")
            cancel_event = threading.Event()
            self._prep_cancel = cancel_event
            self.job = {"running": True, "label": label, "done": 0, "total": 0}

        def run():
            try:
                message = work(cancel_event)
                with self._job_lock:
                    self.job = {"running": False, "label": label, "message": message}
            except (SaveError, OSError, ValueError, KeyError, TypeError, http.client.HTTPException) as error:
                with self._job_lock:
                    self.job = {"running": False, "label": label, "error": str(error)}
            except Exception as error:
                with self._job_lock:
                    self.job = {"running": False, "label": label, "error": f"Share failed: {error}"}

        self.worker = threading.Thread(target=run, name=label, daemon=True)
        self.worker.start()

    def _update_job(self, **fields):
        with self._job_lock:
            if self.job.get("running"):
                self.job.update(fields)

    def status(self):
        sharing = self.host.status()
        with self._job_lock:
            job = self.job.copy()
        return {
            "code": sharing["code"], "address": sharing["address"], "addresses": sharing["addresses"],
            "files": sharing["files"], "locked": sharing["locked"], "job": job,
            "transfers": sharing.get("transfers", []),
            "queue": self._queue_snapshot(),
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

        def prepare(cancel_event):
            last_update = [0.0]

            def is_cancelled():
                return self.stopping.is_set() or cancel_event.is_set()

            def on_scan(count):
                now = time.monotonic()
                if now - last_update[0] >= 0.15:
                    last_update[0] = now
                    self._update_job(detail=f"Scanning ({count:,} files)")

            def report(done, total):
                now = time.monotonic()
                if done == 0 or done >= total or (now - last_update[0] >= 0.1):
                    last_update[0] = now
                    self._update_job(done=done, total=total, detail="")

            manifest = manifest_for(
                root, source.name, "", None, kind=kind,
                progress=report, cancelled=is_cancelled, on_scan=on_scan,
            )
            if is_cancelled():
                raise SaveError("Sharing was cancelled.")
            self.host.add(root, manifest)
            return f"Now sharing {source.name}."

        self.start_job("Preparing share", prepare)

    def cancel_share(self):
        with self._job_lock:
            if self.job.get("running"):
                self._prep_cancel.set()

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
        title = str(data.get("title") or key[:8]).strip()[:255]
        kind = str(data.get("kind") or "file")
        if kind not in ("file", "directory"):
            kind = "file"
        size = data.get("bytes", 0)
        if type(size) is not int or size < 0:
            size = 0
        entry = {
            "qid": uuid.uuid4().hex[:12],
            "id": key,
            "title": title,
            "kind": kind,
            "destination": str(parent),
            "bytes": size,
            "status": "queued",
            "done": 0,
            "total": size,
            "target": "",
            "error": "",
            "invite": self.invite,
        }
        with self._queue_lock:
            self.queue.append(entry)
            self._queue_cancels[entry["qid"]] = threading.Event()
            if self._queue_worker is None or not self._queue_worker.is_alive():
                self._queue_worker = threading.Thread(
                    target=self._process_queue, name="SaveSync file download queue", daemon=True
                )
                self._queue_worker.start()

    def _process_queue(self):
        while not self.stopping.is_set():
            with self._queue_lock:
                next_item = next((item for item in self.queue if item["status"] == "queued"), None)
                if next_item is None:
                    return
                next_item["status"] = "downloading"
                qid = next_item["qid"]
                key = next_item["id"]
                invite = next_item["invite"]
                parent = Path(next_item["destination"])
                cancel_event = self._queue_cancels.get(qid)

            last_update = [0.0]

            def report(done, total):
                if self.stopping.is_set() or (cancel_event is not None and cancel_event.is_set()):
                    raise SaveError("Download cancelled.")
                now = time.monotonic()
                if done == 0 or done >= total or (now - last_update[0] >= 0.1):
                    last_update[0] = now
                    with self._queue_lock:
                        next_item["done"] = done
                        next_item["total"] = total

            try:
                parent.mkdir(parents=True, exist_ok=True)
                _, target = download(invite, key, parent, report, plain=True, check_target=self.check_path)
                with self._queue_lock:
                    next_item["status"] = "done"
                    next_item["done"] = next_item["total"]
                    next_item["target"] = str(target)
                    next_item.pop("invite", None)
                    self._queue_cancels.pop(qid, None)
            except (SaveError, OSError, ValueError, KeyError, TypeError, http.client.HTTPException) as error:
                cancelled = (cancel_event is not None and cancel_event.is_set()) or self.stopping.is_set()
                with self._queue_lock:
                    next_item["status"] = "cancelled" if cancelled else "error"
                    next_item["error"] = "Cancelled." if cancelled else str(error)
                    next_item.pop("invite", None)
                    self._queue_cancels.pop(qid, None)
            except Exception as error:
                with self._queue_lock:
                    next_item["status"] = "error"
                    next_item["error"] = f"Download failed: {error}"
                    next_item.pop("invite", None)
                    self._queue_cancels.pop(qid, None)

    def remove_queue_item(self, qid):
        with self._queue_lock:
            for index, item in enumerate(self.queue):
                if item["qid"] == qid:
                    if item["status"] == "queued":
                        self.queue.pop(index)
                        self._queue_cancels.pop(qid, None)
                    elif item["status"] == "downloading":
                        cancel_event = self._queue_cancels.get(qid)
                        if cancel_event is not None:
                            cancel_event.set()
                    break

    def clear_finished_queue(self):
        with self._queue_lock:
            self.queue = [item for item in self.queue if item["status"] in ("queued", "downloading")]

    def _queue_snapshot(self):
        with self._queue_lock:
            return [{k: v for k, v in item.items() if k != "invite"} for item in self.queue]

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
            self.cancel_share()
            self.host.stop()
        elif action == "cancel":
            self.cancel_share()
        elif action == "share":
            self.share(data)
        elif action == "remove":
            self.host.remove(data["id"])
        elif action == "download":
            self.fetch(data)
        elif action == "queue_remove":
            self.remove_queue_item(str(data.get("qid") or ""))
        elif action == "queue_clear":
            self.clear_finished_queue()
        elif action == "disconnect":
            self.invite = ""
        elif action != "status":
            raise SaveError("Unknown file transfer action.")
        return self.status()

    def close(self):
        self.stopping.set()
        self.cancel_share()
        with self._queue_lock:
            for event in self._queue_cancels.values():
                event.set()
        self.host.stop()
        if self.worker is not None:
            self.worker.join(timeout=1)
        if self._queue_worker is not None:
            self._queue_worker.join(timeout=1)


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
