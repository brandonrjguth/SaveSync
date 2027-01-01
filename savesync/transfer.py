"""Authenticated, local-network game folder transfers."""

import hashlib
import hmac
import http.client
import ipaddress
import json
import os
import secrets
import shutil
import socket
import ssl
import tempfile
import threading
import time
from contextlib import closing
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from .library import checked_id, clean_path, overlap
from .snapshots import HASH, SaveError, atomic_file, digest_stream, encode, fingerprint, path_kind, validate_names, write_json

PORT = 47835
FILE_PORT = 47836
MAX_MANIFEST = 32 * 1024**2
MAX_FILES = 200000
NETS = tuple(map(ipaddress.ip_network, ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "127.0.0.0/8")))
DISCOVER_REQUEST = b"SAVESYNC-DISCOVER-V1"
PAIR_ALPHABET = "23456789ABCDEFGHJKLMNPQRSTUVWXYZ"
PAIR_LENGTH = 6
MAX_PAIR_FAILURES = 5
PAIR_NONCE_TTL = 60


def generate_pair_code():
    raw = "".join(secrets.choice(PAIR_ALPHABET) for _ in range(PAIR_LENGTH))
    return f"{raw[:3]}-{raw[3:]}"


def normalize_pair_code(value):
    if not isinstance(value, str):
        raise SaveError("Enter the 6-character pairing code shown on the PC.")
    cleaned = "".join(char for char in value.upper() if char not in " -_\t\r\n")
    if len(cleaned) != PAIR_LENGTH or any(char not in PAIR_ALPHABET for char in cleaned):
        raise SaveError("Enter the 6-character pairing code shown on the PC (for example, K7M-4P9).")
    return cleaned


def pair_key(code_raw, pin, server_nonce, client_nonce):
    salt = f"savesync-pair-v2:{pin}:{server_nonce}:{client_nonce}".encode("ascii")
    return hashlib.scrypt(code_raw.encode("ascii"), salt=salt, n=16384, r=8, p=1, dklen=32)


def pair_proof(key, role):
    return hmac.new(key, role, hashlib.sha256).hexdigest()


def is_hex(value, length):
    return isinstance(value, str) and len(value) == length and all(char in "0123456789abcdef" for char in value)


def lan_address(value):
    try:
        ip = ipaddress.IPv4Address(value)
    except ipaddress.AddressValueError as error:
        raise SaveError("Enter the PC’s private IPv4 address.") from error
    if not any(ip in network for network in NETS):
        raise SaveError("Use a private LAN IPv4 address.")
    return str(ip)


def local_addresses():
    addresses = set()
    try:
        for entry in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ip = entry[4][0]
            if not ip.startswith("127."):
                try:
                    addresses.add(lan_address(ip))
                except SaveError:
                    pass
    except OSError:
        pass
    return sorted(addresses)


def game_files(root, exclude=(), *, cancelled=None, on_scan=None):
    if path_kind(root) != "directory":
        raise SaveError("Choose an existing game folder.")
    excluded = {Path(item).resolve() for item in exclude if item}
    result = {}
    empty_dirs = []

    def fail(error):
        raise error

    for folder, directories, files in os.walk(root, onerror=fail):
        if cancelled is not None and cancelled():
            raise SaveError("Sharing was cancelled.")
        base = Path(folder)
        if excluded:
            directories[:] = [name for name in directories if (base / name).resolve() not in excluded]
        if base != root and not directories and not files:
            empty_dirs.append(base.relative_to(root).as_posix())
        for name in directories:
            if cancelled is not None and cancelled():
                raise SaveError("Sharing was cancelled.")
            if path_kind(base / name) != "directory":
                raise SaveError("The game folder changed while scanning.")
        for name in files:
            if cancelled is not None and cancelled():
                raise SaveError("Sharing was cancelled.")
            file = base / name
            if path_kind(file) != "file":
                raise SaveError("The game folder changed while scanning.")
            result[file.relative_to(root).as_posix()] = file
        if on_scan is not None:
            on_scan(len(result))
        if len(result) + len(empty_dirs) > MAX_FILES:
            raise SaveError("The game folder contains too many files or directories.")
    validate_names([*result, *empty_dirs], "directory")
    return result, sorted(empty_dirs)


def safe_file(root, name):
    target = root / name
    for part in (target, *target.parents):
        if path_kind(part) != ("file" if part == target else "directory"):
            raise SaveError("The game files changed on the PC. Share the folder again.")
    return target


def manifest_for(root, title, executable, hint, exclude=(), *, kind=None, progress=None, cancelled=None, on_scan=None):
    if cancelled is not None and cancelled():
        raise SaveError("Sharing was cancelled.")
    if kind == "file":
        sources, empty_dirs = {title: root / title}, []
        validate_names(sources, "directory")
    else:
        sources, empty_dirs = game_files(root, exclude=exclude, cancelled=cancelled, on_scan=on_scan)
    executable = executable.replace("\\", "/")
    if executable and (executable not in sources or Path(executable).suffix.lower() != ".exe"):
        raise SaveError("Choose the Windows .exe inside the game folder.")
    if not title or len(title) > (255 if kind else 160) or any(ord(char) < 32 for char in title):
        raise SaveError("Invalid name for the shared item." if kind else "Enter a game title of up to 160 characters.")
    if path_kind(root) != "directory" or any(path_kind(part) != "directory" for part in root.parents):
        raise SaveError("The game files changed on the PC. Share the folder again.")
    checked_dirs = {root}
    ordered = sorted(sources)
    lengths = {}
    total = 0
    for name in ordered:
        if cancelled is not None and cancelled():
            raise SaveError("Sharing was cancelled.")
        target = root / name
        parent = target.parent
        missing = []
        while parent not in checked_dirs:
            if parent == root.parent or parent == parent.parent:
                raise SaveError("The game files changed on the PC. Share the folder again.")
            missing.append(parent)
            parent = parent.parent
        for directory in missing:
            if path_kind(directory) != "directory":
                raise SaveError("The game files changed on the PC. Share the folder again.")
            checked_dirs.add(directory)
        if path_kind(target) != "file":
            raise SaveError("The game files changed on the PC. Share the folder again.")
        length = target.lstat().st_size
        lengths[name] = length
        total += length
    done = 0
    if progress is not None:
        progress(0, total)

    def advance(chunk_size):
        nonlocal done
        done += chunk_size
        if progress is not None:
            progress(done, total)

    files = {}
    for name in ordered:
        if cancelled is not None and cancelled():
            raise SaveError("Sharing was cancelled.")
        target = root / name
        length = lengths[name]
        if path_kind(target) != "file":
            raise SaveError("The game files changed on the PC. Share the folder again.")
        with target.open("rb") as stream:
            files[name] = digest_stream(stream, limit=length, progress=advance, cancelled=cancelled)
        if files[name][1] != length:
            raise SaveError("Game files changed while preparing the share.")
    source = root / title if kind == "file" else root
    game_id = fingerprint([socket.gethostname(), os.path.normcase(str(source)) if kind else str(source).casefold()])[:32]
    manifest = {"id": game_id, "title": title, "exe": executable, "save": hint,
                "files": files, "empty_dirs": empty_dirs}
    if kind:
        manifest["kind"] = kind
    if len(encode(manifest)) > MAX_MANIFEST:
        raise SaveError("The list of files is too large.")
    return manifest


def tls_server(directory, address):
    try:
        from cryptography import x509
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import ec
        from cryptography.x509.oid import NameOID
    except ImportError as error:
        raise SaveError("The PC transfer host needs the cryptography Python package. "
                        "Run the SaveSync installer, or install it with: python -m pip install cryptography") from error
    combined = directory / "lan-identity.pem"
    if not combined.is_file():
        key = ec.generate_private_key(ec.SECP256R1())
        now = datetime.now(timezone.utc)
        name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "SaveSync LAN")])
        certificate = (x509.CertificateBuilder().subject_name(name).issuer_name(name)
                       .public_key(key.public_key()).serial_number(x509.random_serial_number())
                       .not_valid_before(now - timedelta(minutes=1)).not_valid_after(now + timedelta(days=3650))
                       .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address(address))]),
                                      critical=False).sign(key, hashes.SHA256()))
        with atomic_file(combined) as target:
            target.write_bytes(certificate.public_bytes(serialization.Encoding.PEM) +
                               key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                                 serialization.NoEncryption()))
    certificate = x509.load_pem_x509_certificate(combined.read_bytes())
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.load_cert_chain(combined)
    return context, certificate.fingerprint(hashes.SHA256()).hex()


class LANServer(ThreadingHTTPServer):
    def get_request(self):
        sock, address = super().get_request()
        sock.settimeout(15)
        return self.context.wrap_socket(sock, server_side=True, do_handshake_on_connect=False), address

    def handle_error(self, request, address):
        # Disconnected clients and failed TLS handshakes are normal on a LAN.
        pass


class LANHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format, *args):
        pass

    def send_body(self, body, content_type, status=200):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def send_json(self, data, status=200):
        self.send_body(encode(data), "application/json", status=status)

    def authorized(self):
        scheme, _, token = self.headers.get("Authorization", "").partition(" ")
        return (scheme == "Bearer" and is_hex(token, 48)
                and (hmac.compare_digest(token, self.server.secret)
                     or hashlib.sha256(token.encode()).hexdigest() in self.server.pairings))

    def do_POST(self):
        server = self.server
        if server.stopped.is_set() or self.headers.get("Host") != server.peer:
            self.send_error(403)
            return
        if self.path.startswith("/v1/saves/"):
            if not self.authorized() or not server.saves_enabled():
                self.send_error(403)
                return
            parts = self.path.split("/")
            if len(parts) != 5 or parts[:3] != ["", "v1", "saves"]:
                self.send_error(404)
                return
            try:
                size = int(self.headers.get("Content-Length", "0"))
                if not 0 < size <= 512 * 1024**2:
                    raise SaveError("Invalid snapshot size.")
                raw_bytes = self.rfile.read(size)
                game_meta = json.loads(self.headers.get("X-SaveSync-Game", "{}"))
                with server.lock:
                    imported = server.library.import_snapshot(game_meta, parts[4], raw_bytes)
                    server.library.auto_apply_all()
                self.send_json({"imported": imported})
            except (SaveError, OSError, ValueError, KeyError, TypeError) as error:
                self.send_json({"error": str(error)}, status=400)
            return
        if self.path not in ("/v1/pair/start", "/v1/pair/finish"):
            self.send_error(404)
            return
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if not 0 < size <= 4096:
                raise ValueError
            payload = json.loads(self.rfile.read(size))
            if not isinstance(payload, dict):
                raise ValueError
        except (ValueError, OSError):
            self.send_json({"error": "Invalid pairing request."}, status=400)
            return

        now = time.monotonic()
        if self.path == "/v1/pair/start":
            client_nonce = payload.get("client_nonce")
            if not is_hex(client_nonce, 32):
                self.send_json({"error": "Invalid pairing request."}, status=400)
                return
            with server.lock:
                if server.pair_locked:
                    self.send_json({"error": "Too many incorrect codes. End the session on the PC and start a new one."}, status=429)
                    return
                server.pending_nonces = {
                    key: value for key, value in server.pending_nonces.items()
                    if now - value[1] < PAIR_NONCE_TTL
                }
                if len(server.pending_nonces) >= 32:
                    oldest = min(server.pending_nonces, key=lambda key: server.pending_nonces[key][1])
                    server.pending_nonces.pop(oldest, None)
                server_nonce = secrets.token_hex(16)
                server.pending_nonces[server_nonce] = (client_nonce, now)
            self.send_json({"server_nonce": server_nonce})
            return

        client_nonce = payload.get("client_nonce")
        server_nonce = payload.get("server_nonce")
        proof = payload.get("proof")
        if not (is_hex(client_nonce, 32) and is_hex(server_nonce, 32) and is_hex(proof, 64)):
            self.send_json({"error": "Invalid pairing request."}, status=400)
            return
        with server.lock:
            if server.pair_locked:
                self.send_json({"error": "Too many incorrect codes. End the session on the PC and start a new one."}, status=429)
                return
            pending = server.pending_nonces.pop(server_nonce, None)
            code_raw = server.pair_code_raw
            pin = server.pin
        if pending is None or now - pending[1] >= PAIR_NONCE_TTL or not hmac.compare_digest(pending[0], client_nonce):
            self.send_json({"error": "Pairing session expired. Try connecting again."}, status=403)
            return
        key = pair_key(code_raw, pin, server_nonce, client_nonce)
        expected = pair_proof(key, b"client")
        if not hmac.compare_digest(proof, expected):
            with server.lock:
                server.failed_pairs += 1
                locked = server.failed_pairs >= MAX_PAIR_FAILURES
                if locked:
                    server.pair_locked = True
            time.sleep(0.5)
            message = ("Too many incorrect codes. End the session on the PC and start a new one." if locked
                       else "Incorrect pairing code. Check the 6-character code on the PC.")
            self.send_json({"error": message}, status=429 if locked else 403)
            return
        with server.lock:
            server.failed_pairs = 0
            if len(server.pairings) >= 128:
                self.send_json({"error": "Forget old pairings on the PC first."}, status=409)
                return
            token = secrets.token_hex(24)
            pairings = server.pairings | {hashlib.sha256(token.encode()).hexdigest()}
            write_json(server.pairings_file, sorted(pairings))
            server.pairings = pairings
        self.send_json({"proof": pair_proof(key, b"server"), "token": token})

    def do_GET(self):
        server = self.server
        if (server.stopped.is_set() or self.headers.get("Host") != server.peer
                or not self.authorized()):
            self.send_error(403)
            return

        with server.lock:
            offers = dict(server.offers)
        namespace = server.namespace
        if self.path == "/v1/" + namespace:
            fields = ("id", "title", "exe", "save")
            if namespace == "files":
                fields = ("id", "title", "kind")
            games = [dict((field, item[field]) for field in fields) | {"bytes": item["bytes"]}
                     for _, item, _ in offers.values()]
            self.send_body(encode(games), "application/json")
            return

        if self.path == "/v1/saves":
            if not server.saves_enabled():
                self.send_json({"disabled": True})
                return
            with server.lock:
                entries = server.library.list_store_snapshots()
            self.send_body(encode(entries), "application/json")
            return

        parts = self.path.split("/")
        if len(parts) == 5 and parts[:3] == ["", "v1", "saves"] and server.saves_enabled():
            try:
                snap_file = server.library.snapshot_path(parts[3], parts[4])
                data = snap_file.read_bytes()
            except (SaveError, OSError):
                self.send_error(404)
                return
            self.send_body(data, "application/zip")
            return

        if len(parts) not in (4, 5) or parts[:3] != ["", "v1", namespace] or parts[3] not in offers:
            self.send_error(404)
            return

        root, manifest, names = offers[parts[3]]
        if len(parts) == 4:
            data = dict(manifest)
            del data["bytes"]
            self.send_body(encode(data), "application/json")
            return

        index = parts[4]
        if not index.isascii() or not index.isdecimal() or len(index) > 6 or int(index) >= len(names):
            self.send_error(404)
            return
        file_index = int(index)
        name = names[file_index]
        _, size = manifest["files"][name]
        try:
            path = safe_file(root, name)
            stream = path.open("rb")
        except (OSError, SaveError):
            self.send_error(409, "Game files changed. Share the folder again.")
            return
        item_id = manifest["id"]
        total_bytes = manifest["bytes"]
        prefix_bytes = sum(manifest["files"][item_name][1] for item_name in names[:file_index])
        now = time.monotonic()
        with server.lock:
            entry = server.active_sends.get(item_id)
            if entry is None or file_index == 0 or (now - entry["updated"]) > 15:
                entry = {
                    "id": item_id,
                    "title": manifest["title"],
                    "file": name,
                    "done": prefix_bytes,
                    "total": total_bytes,
                    "updated": now,
                    "active": True,
                }
                server.active_sends[item_id] = entry
            else:
                entry["file"] = name
                entry["done"] = max(entry["done"], prefix_bytes)
                entry["total"] = total_bytes
                entry["updated"] = now
                entry["active"] = True
        sent_in_file = 0
        try:
            with stream:
                if os.fstat(stream.fileno()).st_size != size:
                    self.send_error(409, "Game files changed. Share the folder again.")
                    return
                self.send_response(200)
                self.send_header("Content-Length", str(size))
                self.send_header("Content-Type", "application/octet-stream")
                self.end_headers()
                remaining = size
                while remaining and not server.stopped.is_set():
                    chunk = stream.read(min(1024**2, remaining))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    written = len(chunk)
                    remaining -= written
                    sent_in_file += written
                    with server.lock:
                        cur = server.active_sends.get(item_id)
                        if cur is not None:
                            cur["done"] = min(total_bytes, prefix_bytes + sent_in_file)
                            cur["updated"] = time.monotonic()
                if remaining:
                    self.close_connection = True
        finally:
            with server.lock:
                cur = server.active_sends.get(item_id)
                if cur is not None:
                    finished_item = (file_index == len(names) - 1 and sent_in_file == size)
                    cur["updated"] = time.monotonic()
                    if finished_item:
                        cur["done"] = total_bytes
                        cur["active"] = False


class DiscoveryResponder:
    def __init__(self, address, server_port, listen_port=PORT, pin=""):
        self.stopped = threading.Event()
        self.payload = encode({
            "app": "SaveSync",
            "v": 2,
            "name": socket.gethostname()[:120],
            "address": address,
            "port": server_port,
            "pin": pin,
        })
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            self.sock.bind(("", listen_port))
            self.sock.settimeout(0.5)
        except OSError:
            self.sock.close()
            self.sock = None
            return
        threading.Thread(target=self.serve, name="SaveSync LAN discovery", daemon=True).start()

    def serve(self):
        while not self.stopped.is_set() and self.sock is not None:
            try:
                data, sender = self.sock.recvfrom(512)
            except socket.timeout:
                continue
            except OSError:
                break
            if data.strip() == DISCOVER_REQUEST:
                try:
                    self.sock.sendto(self.payload, sender)
                except OSError:
                    pass

    def stop(self):
        self.stopped.set()
        if self.sock is not None:
            try:
                self.sock.close()
            except OSError:
                pass
            self.sock = None


def discover_hosts(port=PORT, timeout=1.2):
    hosts = {}
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        sock.bind(("", 0))
        sock.settimeout(0.25)
        for target in ("255.255.255.255", "127.0.0.1"):
            try:
                sock.sendto(DISCOVER_REQUEST, (target, port))
            except OSError:
                pass
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            sock.settimeout(min(0.25, remaining))
            try:
                data, sender = sock.recvfrom(2048)
            except socket.timeout:
                continue
            except OSError:
                break
            try:
                info = json.loads(data)
                if not isinstance(info, dict) or info.get("app") != "SaveSync":
                    continue
                address = lan_address(info.get("address") or sender[0])
                host_port = int(info.get("port", port))
                if not 1 <= host_port <= 65535:
                    continue
                name = str(info.get("name") or address)[:120]
                hosts[(address, host_port)] = {"name": name, "address": address, "port": host_port,
                                               "pin": info.get("pin")}
            except (ValueError, TypeError, SaveError):
                continue
    finally:
        sock.close()
    return sorted(hosts.values(), key=lambda item: (item["name"].casefold(), item["address"], item["port"]))


class Host:
    def __init__(self, directory, library=None, saves_enabled=None, *, namespace="games"):
        self.directory = directory
        self.library = library
        self.server = None
        self.discovery = None
        self.saves_enabled = saves_enabled or (lambda: library is not None)
        self.namespace = namespace
        self.pairings_file = directory / "lan-pairings.json"

    def status(self):
        server = self.server
        if server is None:
            return {"invite": "", "code": "", "address": "", "port": 0, "locked": False,
                    self.namespace: [], "addresses": local_addresses(), "transfers": []}
        now = time.monotonic()
        with server.lock:
            stale = [
                key for key, item in server.active_sends.items()
                if (not item["active"] and now - item["updated"] > 4)
                or (item["active"] and now - item["updated"] > 15)
            ]
            for key in stale:
                server.active_sends.pop(key, None)
            transfers = [
                {"id": item["id"], "title": item["title"], "file": item["file"],
                 "done": item["done"], "total": item["total"], "active": item["active"]}
                for item in server.active_sends.values()
            ]
            return {"invite": server.invite, "code": server.pair_code, "address": server.address,
                    "port": server.server_port, "locked": server.pair_locked, "addresses": [],
                    "transfers": transfers,
                    self.namespace: [
                        {key: item[key] for key in ("id", "title", "kind", "bytes") if key in item}
                        for _, item, _ in server.offers.values()
                    ]}

    def start(self, address, port=PORT, discovery_port=None):
        if self.server:
            raise SaveError("Stop the current LAN share first.")
        address = lan_address(address)
        context, pin = tls_server(self.directory, address)
        pairings = set(json.loads(self.pairings_file.read_bytes())) if self.pairings_file.is_file() else set()
        try:
            server = LANServer((address, port), LANHandler)
        except OSError as error:
            raise SaveError(f"Cannot listen on {address}:{port}. Check the address and port.") from error
        code = generate_pair_code()
        server.context = context
        server.library = self.library
        server.namespace = self.namespace
        server.saves_enabled = self.saves_enabled
        server.pairings = pairings
        server.pairings_file = self.pairings_file
        server.address = address
        server.peer = f"{address}:{server.server_port}"
        server.pin = pin
        server.secret = secrets.token_hex(24)
        server.pair_code = code
        server.pair_code_raw = code.replace("-", "")
        server.failed_pairs = 0
        server.pair_locked = False
        server.pending_nonces = {}
        server.invite = f"{server.peer}#{pin}#{server.secret}"
        server.offers = {}
        server.active_sends = {}
        server.lock = threading.Lock()
        server.stopped = threading.Event()
        self.server = server
        self.discovery = DiscoveryResponder(
            address, server.server_port,
            PORT if discovery_port is None and port == PORT else (discovery_port or server.server_port),
            pin=pin,
        )
        threading.Thread(target=server.serve_forever, name="SaveSync LAN host", daemon=True).start()

    def forget(self):
        server = self.server
        if server is None:
            self.pairings_file.unlink(missing_ok=True)
            return
        with server.lock:
            self.pairings_file.unlink(missing_ok=True)
            server.pairings = set()
            server.secret = secrets.token_hex(24)
            server.invite = f"{server.peer}#{server.pin}#{server.secret}"

    def add(self, root, manifest):
        server = self.server
        if server is None:
            raise SaveError("Start sharing on the LAN first.")
        size = sum(entry[1] for entry in manifest["files"].values())
        with server.lock:
            if len(server.offers) >= 100 and manifest["id"] not in server.offers:
                raise SaveError("This session can share up to 100 items.")
            server.offers[manifest["id"]] = (root, dict(manifest, bytes=size), sorted(manifest["files"]))

    def remove(self, game_id):
        if self.server:
            with self.server.lock:
                self.server.offers.pop(checked_id(game_id), None)

    def stop(self):
        if self.discovery:
            discovery, self.discovery = self.discovery, None
            discovery.stop()
        if self.server:
            server, self.server = self.server, None
            server.stopped.set()
            server.shutdown()
            server.server_close()


def pair(address, code, port=PORT):
    address = lan_address(address.strip())
    if not isinstance(port, int) or not 1 <= port <= 65535:
        raise SaveError("Invalid PC transfer port.")
    code_raw = normalize_pair_code(code)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    connection = http.client.HTTPSConnection(address, port, timeout=15, context=context)

    def post_json(path, payload):
        body = encode(payload)
        connection.request("POST", path, body=body, headers={"Content-Type": "application/json"})
        response = connection.getresponse()
        raw = response.read(8192)
        try:
            data = json.loads(raw) if raw else {}
        except ValueError:
            data = {}
        if response.status != 200:
            message = data.get("error") if isinstance(data, dict) else ""
            raise SaveError(message or f"Could not pair with the PC (HTTP {response.status}).")
        return data

    try:
        with closing(connection):
            connection.connect()
            pin = hashlib.sha256(connection.sock.getpeercert(binary_form=True)).hexdigest()
            client_nonce = secrets.token_hex(16)
            started = post_json("/v1/pair/start", {"client_nonce": client_nonce})
            server_nonce = started.get("server_nonce")
            if not is_hex(server_nonce, 32):
                raise SaveError("The PC sent an invalid pairing challenge.")
            key = pair_key(code_raw, pin, server_nonce, client_nonce)
            finished = post_json("/v1/pair/finish", {
                "client_nonce": client_nonce,
                "server_nonce": server_nonce,
                "proof": pair_proof(key, b"client"),
            })
            server_proof = finished.get("proof")
            token = finished.get("token")
            if (not is_hex(server_proof, 64)
                    or not hmac.compare_digest(server_proof, pair_proof(key, b"server"))
                    or not is_hex(token, 48)):
                raise SaveError("The PC could not verify the pairing code.")
            return f"{address}:{port}#{pin}#{token}"
    except SaveError:
        raise
    except (OSError, http.client.HTTPException) as error:
        raise SaveError(f"Could not reach the PC at {address}:{port}. Make sure sharing is started and both devices are on the same network.") from error


class LANClient(http.client.HTTPSConnection):
    def __init__(self, invite):
        try:
            endpoint, self.pin, self.secret = invite.strip().split("#")
            address, port = endpoint.split(":")
            address, port = lan_address(address), int(port)
            if not 1 <= port <= 65535 or not HASH.fullmatch(self.pin):
                raise ValueError
            if len(self.secret) != 48 or any(char not in "abcdef0123456789" for char in self.secret):
                raise ValueError
        except (ValueError, SaveError) as error:
            raise SaveError("Enter the full connection code displayed by SaveSync on the PC.") from error
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        super().__init__(address, port, timeout=20, context=context)

    def connect(self):
        super().connect()
        actual = hashlib.sha256(self.sock.getpeercert(binary_form=True)).hexdigest()
        if not hmac.compare_digest(self.pin, actual):
            self.close()
            raise SaveError("The PC identity did not match the connection code. Copy a fresh code from the PC.")

    def get(self, path):
        self.request("GET", path, headers={"Authorization": "Bearer " + self.secret})
        response = self.getresponse()
        if response.status != 200:
            status = response.status
            response.close()
            self.close()
            raise SaveError(f"The sender could not provide the requested data (HTTP {status}).")
        return response

    def get_json(self, path):
        with self.get(path) as response:
            data = response.read(MAX_MANIFEST + 1)
        if len(data) > MAX_MANIFEST:
            raise SaveError("The PC sent a file list that was too large.")
        return json.loads(data)

    def post_snapshot(self, game_meta, snap_id, raw_bytes):
        headers = {
            "Authorization": "Bearer " + self.secret,
            "Content-Type": "application/zip",
            "X-SaveSync-Game": encode(game_meta).decode("ascii"),
        }
        self.request("POST", f"/v1/saves/{game_meta['id']}/{snap_id}", body=raw_bytes, headers=headers)
        response = self.getresponse()
        body = response.read(8192)
        if response.status != 200:
            self.close()
            raise SaveError(f"Could not send save snapshot to the PC (HTTP {response.status}).")
        return json.loads(body) if body else {}


def sync_saves_lan(invite, library):
    """Two-way save snapshot sync between the Steam Deck and the PC over LAN."""
    pulled = 0
    pushed = 0
    with closing(LANClient(invite)) as client:
        remote_list = client.get_json("/v1/saves")
        if remote_list == {"disabled": True}:
            return {"pulled": 0, "pushed": 0, "disabled": True}
        if not isinstance(remote_list, list):
            raise SaveError("The PC returned an invalid save catalog.")
        local_before = {entry["game"]["id"]: set(entry["snapshots"]) for entry in library.list_store_snapshots()}
        remote_map = {}
        for item in remote_list:
            if not isinstance(item, dict) or not isinstance(item.get("game"), dict):
                continue
            game_meta = item["game"]
            gid = checked_id(game_meta.get("id", ""))
            snaps = [checked_id(s) for s in item.get("snapshots", []) if isinstance(s, str)]
            remote_map[gid] = set(snaps)
            have = local_before.get(gid, set())
            for snap_id in snaps:
                if snap_id in have:
                    continue
                with client.get(f"/v1/saves/{gid}/{snap_id}") as response:
                    raw = response.read(512 * 1024**2 + 1)
                if len(raw) > 512 * 1024**2:
                    raise SaveError("A save snapshot exceeded the transfer limit.")
                if library.import_snapshot(game_meta, snap_id, raw):
                    pulled += 1

        local_after = library.list_store_snapshots()
        for entry in local_after:
            game_meta = entry["game"]
            gid = game_meta["id"]
            remote_have = remote_map.get(gid, set())
            for snap_id in entry["snapshots"]:
                if snap_id in remote_have:
                    continue
                raw = library.snapshot_path(gid, snap_id).read_bytes()
                client.post_snapshot(game_meta, snap_id, raw)
                pushed += 1
    return {"pulled": pulled, "pushed": pushed}


def catalog(invite, namespace="games"):
    with closing(LANClient(invite)) as client:
        games = client.get_json("/v1/" + namespace)
    if not isinstance(games, list) or len(games) > 100:
        raise SaveError("The PC returned an invalid game catalog.")
    for item in games:
        checked_id(item["id"])
        if not isinstance(item["title"], str) or type(item["bytes"]) is not int or item["bytes"] < 0:
            raise SaveError("The PC returned an invalid game catalog.")
        if namespace == "files" and item.get("kind") not in ("file", "directory"):
            raise SaveError("Invalid shared file type.")
    return games


def check_manifest(manifest, game_id, plain=False):
    files = manifest["files"]
    directories = manifest["empty_dirs"]
    title = manifest["title"]
    executable = manifest["exe"]
    if (manifest["id"] != game_id or not isinstance(title, str) or not 0 < len(title) <= (255 if plain else 160)
            or any(ord(char) < 32 for char in title) or not isinstance(files, dict) or not isinstance(directories, list)
            or len(files) + len(directories) > MAX_FILES
            or any(not isinstance(directory, str) for directory in directories)
            or not files.keys().isdisjoint(directories) or len(set(directories)) != len(directories)
            or (executable and (executable not in files or Path(executable).suffix.lower() != ".exe"))):
        raise SaveError("The PC returned an invalid game manifest.")
    validate_names([*files, *directories], "directory")
    for item in files.values():
        if (not isinstance(item, list) or len(item) != 2 or not isinstance(item[0], str)
                or not HASH.fullmatch(item[0]) or type(item[1]) is not int or item[1] < 0):
            raise SaveError("The PC returned invalid file checksums or sizes.")
    return sum(item[1] for item in files.values())


def download(invite, game_id, parent, report, prepare_install=None, *, plain=False, check_target=None):
    checked_id(game_id)
    with closing(LANClient(invite)) as client:
        base = ("/v1/files/" if plain else "/v1/games/") + game_id
        manifest = client.get_json(base)
        total = check_manifest(manifest, game_id, plain)
        if plain:
            name = manifest["title"]
            if "/" in name:
                raise SaveError("Invalid shared item name.")
            validate_names([name], "directory")
            kind = manifest.get("kind")
            if (kind not in ("file", "directory")
                    or (kind == "file" and (set(manifest["files"]) != {name} or manifest["empty_dirs"]))):
                raise SaveError("Invalid shared file or folder.")
            target = parent / name
            check_target(target)
        else:
            stem = "".join(char if char.isalnum() or char in " -_" else "_" for char in manifest["title"])
            target = parent / (stem[:70].strip() + "-" + game_id[:8])
        if path_kind(target) is not None:
            raise SaveError(f"{target} already exists. Choose another destination.")
        if shutil.disk_usage(parent).free < total:
            raise SaveError("The selected install drive does not have enough free space.")
        done = 0
        with tempfile.TemporaryDirectory(prefix=".savesync-download-", dir=parent) as temp:
            stage = Path(temp) / "game"
            stage.mkdir()
            report(done, total)
            for index, (name, expected) in enumerate(sorted(manifest["files"].items())):
                file = stage / name
                file.parent.mkdir(parents=True, exist_ok=True)
                with client.get(f"{base}/{index}") as response, file.open("xb") as output:
                    if response.getheader("Content-Length") != str(expected[1]):
                        raise SaveError(f"File size changed on the PC: {name}")
                    digest = hashlib.sha256()
                    remaining = expected[1]
                    while remaining:
                        chunk = response.read(min(1024**2, remaining))
                        if not chunk:
                            raise SaveError(f"Download ended early: {name}")
                        output.write(chunk)
                        digest.update(chunk)
                        remaining -= len(chunk)
                        done += len(chunk)
                        report(done, total)
                    if digest.hexdigest() != expected[0]:
                        raise SaveError(f"Checksum did not match: {name}. Share the game again on the PC.")
            for directory in manifest["empty_dirs"]:
                (stage / directory).mkdir(parents=True)
            if path_kind(target) is not None:
                raise SaveError("The destination appeared during download. Choose another directory.")
            if prepare_install:
                prepare_install(manifest, target)
            if plain:
                check_target(target)
                publish_download(stage / name if kind == "file" else stage, target)
            else:
                stage.rename(target)
    return manifest, target


def publish_download(source, target):
    if os.name == "nt":
        source.rename(target)
        return
    # On Linux, ordinary rename can replace an existing file or empty directory.
    import ctypes
    libc = ctypes.CDLL(None, use_errno=True)
    rename = getattr(libc, "renameat2", None)
    if rename is None:
        raise SaveError("This device cannot move the download without risking an overwrite.")
    rename.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    if rename(-100, os.fsencode(source), -100, os.fsencode(target), 1) != 0:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error), str(target))


def install_parent(value, library):
    path = clean_path(value)
    state = library.state()
    if path == Path(path.anchor) or any(char in str(path) for char in '"\r\n'):
        raise SaveError("Choose an install folder such as ~/Games.")
    if overlap(path, library.directory):
        raise SaveError("Choose an install folder separate from SaveSync's application data.")
    if state["shared"]:
        snapshots = Path(state["shared"]).resolve() / "SaveSync-v1"
        store = snapshots.resolve()
        if path.is_relative_to(store) or (store != snapshots and store.is_relative_to(path)):
            raise SaveError("Choose an install folder outside the SaveSync-v1 snapshot folder.")
    for mapping in state["maps"].values():
        save_path = mapping.get("path")
        if save_path and path.is_relative_to(Path(save_path).resolve()):
            raise SaveError(f"{path} is inside the save location for {mapping['title']} ({save_path}). "
                            "Set a dedicated save location for that game or choose an install folder outside it.")
    path.mkdir(parents=True, exist_ok=True)
    return path
