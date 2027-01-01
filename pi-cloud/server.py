#!/usr/bin/env python3
"""집 안에서만 쓰는 개인 파일 저장소. Python 표준 라이브러리만 사용한다.

  python3 server.py setup --data /mnt/ssd/cloud   # 저장 폴더와 비밀번호 설정
  python3 server.py limit 200                     # 용량 한도를 200GB로 변경
  python3 server.py run                           # 서버 실행
"""
import argparse
import getpass
import hashlib
import hmac
import ipaddress
import json
import mimetypes
import os
import re
import secrets
import shutil
import stat
import sys
import threading
import time
import unicodedata
import zipfile
from http import HTTPStatus
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, urlsplit

HERE = Path(__file__).resolve().parent
STATIC = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/style.css": ("style.css", "text/css; charset=utf-8"),
    "/icon.svg": ("icon.svg", "image/svg+xml"),
    "/manifest.json": ("manifest.json", "application/manifest+json"),
}
# 저장 폴더 안의 내부용 폴더. 이게 없으면 SSD가 연결되지 않은 것으로 본다.
MARKER = ".pi-cloud"
SESSION_SECONDS = 30 * 24 * 3600
CHUNK = 1024 * 1024
RESERVE = 200 * 1024 * 1024  # 디스크를 끝까지 채우지 않도록 남겨두는 공간
MAX_RESULTS = 300
GB = 1024**3
MAX_SHARE = 0.85  # 한도는 남은 공간의 85%까지만 정할 수 있다
RESCAN_SECONDS = 600
MAX_FAILS, BLOCK_SECONDS = 5, 60
INLINE = re.compile(r"(image/(?!svg)|video/|audio/|application/pdf$)")
mimetypes.add_type("image/heic", ".heic")
mimetypes.add_type("image/webp", ".webp")


class ApiError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status
        self.message = message


def hash_password(password, salt):
    return hashlib.scrypt(password.encode(), salt=salt, n=2**14, r=8, p=1)


def make_config(data, password, limit):
    salt = secrets.token_bytes(16)
    return {
        "data": str(data),
        "limit": limit,  # 바이트
        "salt": salt.hex(),
        "password": hash_password(password, salt).hex(),
        "secret": secrets.token_hex(32),  # 비밀번호를 바꾸면 기존 로그인도 풀린다
    }


def save_config(path, config):
    """임시 파일에 쓴 뒤 바꿔치기해서, 도중에 꺼져도 설정이 깨지지 않게 한다."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".new")
    tmp.unlink(missing_ok=True)
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with open(fd, "w") as f:
        json.dump(config, f)
        f.flush()
        os.fsync(f.fileno())
    if os.geteuid() == 0 and path.exists():  # root로 바꿔도 서버 계정이 읽을 수 있게
        st = path.stat()
        os.chown(tmp, st.st_uid, st.st_gid)
    os.replace(tmp, path)


def tree_size(path):
    """파일 크기의 합. 심볼릭 링크와 내부용 폴더는 세지 않는다."""
    path = Path(path)
    if path.is_symlink() or not path.exists():
        return 0
    if path.is_file():
        return path.stat().st_size
    total = 0
    for base, dirs, files in os.walk(path):
        if MARKER in dirs:
            dirs.remove(MARKER)
        for name in files:
            try:
                st = os.lstat(os.path.join(base, name))
            except OSError:
                continue
            if stat.S_ISREG(st.st_mode):
                total += st.st_size
    return total


def max_limit(data):
    """이미 저장한 양 + 지금 남은 공간의 85%."""
    return tree_size(data) + int(shutil.disk_usage(data).free * MAX_SHARE)


def clean_name(name):
    # 맥/아이폰은 한글 자모를 분리해서 보내므로 합친다
    name = unicodedata.normalize("NFC", str(name)).strip()
    if (not name or name in (".", "..") or name == MARKER or "/" in name or "\\" in name
            or any(unicodedata.category(c) in ("Cc", "Cs") for c in name)):
        raise ApiError(400, "쓸 수 없는 이름이야")
    if len(name.encode()) > 240:
        raise ApiError(400, "이름이 너무 길어")
    return name


class Store:
    def __init__(self, root, limit):
        self.root = Path(root).resolve()
        self.tmp = self.root / MARKER
        self.limit = limit  # 현재 한도(바이트)를 돌려주는 함수
        self.lock = threading.Lock()
        self.used = 0
        self.pending = 0  # 지금 업로드 중인 파일들의 크기
        self.changes = 0
        self.rescan()

    def rescan(self):
        """파이에서 파일을 직접 넣거나 뺀 것도 반영되도록 사용량을 다시 센다."""
        before = self.changes
        used = tree_size(self.root)
        with self.lock:
            if before == self.changes:  # 세는 동안 바뀌었으면 다음번에 반영
                self.used = used

    def check_space(self, length):
        if self.used + self.pending + length > self.limit():
            left = max(0, self.limit() - self.used - self.pending)
            shown = f"{left / GB:.1f} GB" if left >= GB else f"{left // 1024**2} MB"
            raise ApiError(507, f"용량 한도를 넘어서 올릴 수 없어 (남은 한도 {shown})")
        if length + self.pending > shutil.disk_usage(self.root).free - RESERVE:
            raise ApiError(507, "라즈베리파이 저장 장치에 남은 공간이 부족해")

    def ready(self):
        return self.tmp.is_dir()

    def clean_tmp(self):
        for f in self.tmp.glob("*.part"):
            f.unlink(missing_ok=True)

    def resolve(self, rel, allow_root=True):
        parts = [p for p in str(rel).split("/") if p]
        if any(p in (".", "..", MARKER) or "\0" in p for p in parts):
            raise ApiError(400, "잘못된 경로야")
        path = self.root.joinpath(*parts)
        if not parts:
            if allow_root:
                return path
            raise ApiError(400, "최상위 폴더는 바꿀 수 없어")
        # 심볼릭 링크를 통해 저장 폴더 밖으로 나가는 것을 막는다
        if path.is_symlink() or path.resolve() != path:
            raise ApiError(400, "잘못된 경로야")
        if not path.exists():
            raise ApiError(404, "파일이나 폴더를 찾을 수 없어")
        return path

    def folder(self, rel):
        path = self.resolve(rel)
        if not path.is_dir():
            raise ApiError(400, "폴더가 아니야")
        return path

    def entry(self, e):
        st = e.stat(follow_symlinks=False)
        is_dir = e.is_dir(follow_symlinks=False)
        return {
            "name": e.name,
            "path": os.path.relpath(e.path, self.root),
            "dir": is_dir,
            "size": 0 if is_dir else st.st_size,
            "mtime": int(st.st_mtime),
            "type": "" if is_dir else mimetypes.guess_type(e.name)[0] or "",
        }

    def scan(self, path):
        try:
            with os.scandir(path) as it:
                for e in it:
                    if e.name != MARKER and not e.is_symlink():
                        try:
                            e.name.encode()
                            yield self.entry(e)
                        except (OSError, UnicodeEncodeError):
                            continue
        except PermissionError:
            return

    def list(self, rel):
        return sorted(self.scan(self.folder(rel)), key=lambda i: (not i["dir"], i["name"].lower()))

    def search(self, query):
        query = unicodedata.normalize("NFC", query).lower()
        found, stack = [], [self.root]
        while stack and len(found) < MAX_RESULTS:
            for item in self.scan(stack.pop()):
                if item["dir"]:
                    stack.append(self.root / item["path"])
                if query in unicodedata.normalize("NFC", item["name"]).lower():
                    found.append(item)
        return found[:MAX_RESULTS]

    def usage(self):
        return {"used": self.used, "limit": self.limit()}

    def subfolder(self, rel, sub):
        """폴더째 올릴 때 필요한 하위 폴더를 만든다."""
        path = self.folder(rel)
        for part in [clean_name(p) for p in sub.split("/") if p]:
            path /= part
            if not os.path.lexists(path):
                path.mkdir()
            if path.is_symlink() or not path.is_dir():
                raise ApiError(409, f"{part}: 같은 이름의 파일이 있어")
        return path

    def upload(self, rel, name, stream, length, sub=""):
        name = clean_name(name)
        self.folder(rel)
        # 한도를 넘으면 새 파일만 거절한다. 이미 있는 파일은 절대 지우지 않는다.
        with self.lock:
            self.check_space(length)
            self.pending += length
        tmp = self.tmp / (secrets.token_hex(12) + ".part")
        try:
            with open(tmp, "xb") as f:
                left = length
                while left:
                    chunk = stream.read(min(CHUNK, left))
                    if not chunk:
                        raise ApiError(400, "업로드가 중간에 끊겼어")
                    f.write(chunk)
                    left -= len(chunk)
                f.flush()
                os.fsync(f.fileno())
            with self.lock:
                folder = self.subfolder(rel, sub)
                dest, n = folder / name, 1
                while os.path.lexists(dest):  # 같은 이름은 덮어쓰지 않고 번호를 붙인다
                    dest = folder / f"{Path(name).stem} ({n}){Path(name).suffix}"
                    n += 1
                os.rename(tmp, dest)
                self.used += length
                self.changes += 1
            return dest.name
        finally:
            with self.lock:
                self.pending -= length
            tmp.unlink(missing_ok=True)

    def mkdir(self, rel, name):
        with self.lock:
            try:
                (self.folder(rel) / clean_name(name)).mkdir()
            except FileExistsError:
                raise ApiError(409, "같은 이름이 이미 있어")

    def rename(self, rel, name):
        with self.lock:
            src = self.resolve(rel, allow_root=False)
            dest = src.with_name(clean_name(name))
            if dest == src:
                return
            # 대소문자만 바꾸는 경우(exFAT)는 같은 파일이므로 허용
            if os.path.lexists(dest) and not os.path.samefile(src, dest):
                raise ApiError(409, "같은 이름이 이미 있어")
            os.rename(src, dest)

    def delete(self, rel):
        with self.lock:
            path = self.resolve(rel, allow_root=False)
            size = tree_size(path)
            try:
                shutil.rmtree(path) if path.is_dir() else path.unlink()
            finally:
                self.used = max(0, self.used - size + tree_size(path))
                self.changes += 1

    def zip_items(self, rels):
        """압축할 (실제 경로, 압축 안의 이름) 목록."""
        for rel in rels:
            top = self.resolve(rel, allow_root=False)
            if top.is_file():
                yield top, top.name
                continue
            yield top, top.name + "/"
            for base, dirs, files in os.walk(top):
                for name in sorted(dirs) + sorted(files):
                    path = Path(base, name)
                    if not path.is_symlink() and (path.is_dir() or path.is_file()):
                        yield path, str(path.relative_to(top.parent)) + ("/" if path.is_dir() else "")


class ChunkedWriter:
    """크기를 미리 알 수 없는 응답을 HTTP chunked 형식으로 내보낸다."""

    def __init__(self, out):
        self.out = out

    def write(self, data):
        if data:
            self.out.write(b"%x\r\n" % len(data) + bytes(data) + b"\r\n")
        return len(data)

    def flush(self):
        pass


class Auth:
    def __init__(self, config):
        self.salt = bytes.fromhex(config["salt"])
        self.password = bytes.fromhex(config["password"])
        self.secret = bytes.fromhex(config["secret"])
        self.fails = {}
        self.lock = threading.Lock()

    def sign(self, expires):
        return hmac.new(self.secret, str(expires).encode(), hashlib.sha256).hexdigest()

    def login(self, ip, password):
        with self.lock:  # 한 번에 하나씩만 검사해서 무차별 대입을 늦춘다
            now = time.monotonic()
            count, since = self.fails.get(ip, (0, now))
            if now - since > BLOCK_SECONDS:
                count = 0
            if count >= MAX_FAILS:
                raise ApiError(429, "너무 많이 틀렸어. 1분 뒤에 다시 해봐")
            if not hmac.compare_digest(hash_password(password, self.salt), self.password):
                self.fails[ip] = (count + 1, now)
                raise ApiError(401, "비밀번호가 틀렸어")
            self.fails.pop(ip, None)
        expires = int(time.time()) + SESSION_SECONDS
        return f"{expires}.{self.sign(expires)}"

    def valid(self, token):
        expires, _, sig = token.partition(".")
        if not (expires.isascii() and expires.isdigit() and sig.isascii()):
            return False
        return hmac.compare_digest(sig, self.sign(expires)) and int(expires) > time.time()


def parse_range(header, size):
    """(시작, 끝)을 돌려준다. 무시할 헤더면 None, 범위를 벗어나면 ValueError."""
    m = re.fullmatch(r"bytes=(\d*)-(\d*)", header or "", re.ASCII)
    if not m or not (m[1] or m[2]):
        return None
    if m[1]:
        start = int(m[1])
        end = min(int(m[2]), size - 1) if m[2] else size - 1
        if m[2] and int(m[2]) < start:
            return None
    else:
        start, end = max(0, size - int(m[2])), size - 1
    if start >= size or start > end:
        raise ValueError
    return start, end


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "pi-cloud"
    sys_version = ""
    timeout = 60
    disable_nagle_algorithm = True  # 작은 파일을 많이 올릴 때 응답이 40ms씩 늦어지는 것을 막는다

    def log_message(self, fmt, *args):
        if not str(args[1] if len(args) > 1 else "").startswith(("2", "3")):
            super().log_message(fmt, *args)

    def end_headers(self):
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "SAMEORIGIN")
        self.send_header("Referrer-Policy", "no-referrer")
        super().end_headers()

    def reply(self, status, body, ctype, headers=()):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        for k, v in headers:
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def json(self, data, status=200, headers=()):
        self.reply(status, json.dumps(data, ensure_ascii=False).encode(),
                   "application/json; charset=utf-8", [("Cache-Control", "no-store"), *headers])

    def length(self):
        value = self.headers.get("Content-Length", "")
        if self.headers.get("Transfer-Encoding") or not (value.isascii() and value.isdigit()):
            raise ApiError(411, "파일 크기를 알 수 없어")
        return int(value)

    def body(self):
        n = self.length()
        if n > 65536:
            raise ApiError(413, "요청이 너무 커")
        try:
            data = json.loads(self.rfile.read(n))
        except ValueError:
            data = None
        if not isinstance(data, dict) or not all(isinstance(v, str) for v in data.values()):
            raise ApiError(400, "잘못된 요청이야")
        return data

    def logged_in(self):
        try:
            cookie = SimpleCookie(self.headers.get("Cookie", "")).get("session")
        except CookieError:
            return False
        return bool(cookie) and self.server.auth.valid(cookie.value)

    def handle_request(self):
        try:
            self.route()
        except ApiError as e:
            self.fail(e.status, e.message)
        except (ConnectionError, TimeoutError):
            self.close_connection = True
        except Exception as e:
            self.log_error("%s: %r", self.command, e)
            self.fail(500, "서버에서 오류가 났어")

    do_GET = do_HEAD = do_POST = do_PUT = handle_request

    def fail(self, status, message):
        # 본문을 다 읽지 않았을 수 있으므로 연결을 끊는다. 파일 전송 도중이면 응답을 덧붙이지 않는다.
        self.close_connection = True
        if not getattr(self, "streaming", False):
            try:
                self.json({"error": message}, status, [("Connection", "close")])
            except OSError:
                pass

    def route(self):
        ip = ipaddress.ip_address(self.client_address[0])
        if not ip.is_private and not self.server.allowed(ip):  # 공유기 포트가 실수로 열려도 바깥 접속은 거절
            raise ApiError(403, "집 안에서만 접속할 수 있어")
        url = urlsplit(self.path)
        params = parse_qs(url.query, keep_blank_values=True)
        query = {k: v[0] for k, v in params.items()}
        path, store = url.path, self.server.store
        read = self.command in ("GET", "HEAD")

        if read and path in STATIC:
            name, ctype = STATIC[path]
            return self.reply(200, (HERE / "static" / name).read_bytes(), ctype, [
                ("Cache-Control", "no-cache"),
                ("Content-Security-Policy", "default-src 'self'; frame-ancestors 'none'; base-uri 'none'"),
            ])
        # 다른 사이트가 대신 요청을 보내는 것(CSRF)을 막는다
        if not read and self.headers.get("X-Pi-Cloud") != "1":
            raise ApiError(403, "잘못된 요청이야")
        if path == "/api/login" and self.command == "POST":
            token = self.server.auth.login(str(ip), self.body().get("password", ""))
            return self.json({"ok": True}, headers=[("Set-Cookie", self.cookie(token, SESSION_SECONDS))])
        if not self.logged_in():
            raise ApiError(401, "로그인이 필요해")
        if path == "/api/logout" and self.command == "POST":
            self.body()
            return self.json({"ok": True}, headers=[("Set-Cookie", self.cookie("", 0))])
        if not store.ready():
            raise ApiError(503, "저장 장치가 연결되지 않았어. SSD를 확인해줘")

        if read and path == "/api/list":
            return self.json({"items": store.list(query.get("path", "")), "usage": store.usage()})
        if read and path == "/api/search":
            return self.json({"items": store.search(query.get("q", "")), "usage": store.usage()})
        if read and path == "/api/file":
            return self.send_file(store.resolve(query.get("path", "")), "download" in query)
        if self.command == "GET" and path == "/api/zip":
            return self.send_zip(params.get("path", []))
        if read and path == "/api/check":  # 큰 파일을 보내기 전에 들어갈 자리가 있는지 확인
            length = query.get("size", "")
            if not (length.isascii() and length.isdigit()):
                raise ApiError(400, "잘못된 요청이야")
            store.check_space(int(length))
            return self.json({"ok": True})
        if self.command == "PUT" and path == "/api/upload":
            name = store.upload(query.get("path", ""), query.get("name", ""), self.rfile,
                                self.length(), query.get("sub", ""))
            return self.json({"name": name}, 201)
        if self.command == "POST" and path in ("/api/mkdir", "/api/rename", "/api/delete"):
            data = self.body()
            if path == "/api/mkdir":
                store.mkdir(data.get("path", ""), data.get("name", ""))
            elif path == "/api/rename":
                store.rename(data.get("path", ""), data.get("name", ""))
            else:
                store.delete(data.get("path", ""))
            return self.json({"ok": True})
        raise ApiError(404, "없는 주소야")

    @staticmethod
    def cookie(value, age):
        return f"session={value}; Path=/; Max-Age={age}; HttpOnly; SameSite=Strict"

    def send_zip(self, rels):
        items = list(self.server.store.zip_items(rels))
        if not items:
            raise ApiError(400, "고른 파일이 없어")
        name = (items[0][0].name if len(rels) == 1 else "클라우드 파일") + ".zip"
        self.send_response(200)
        self.send_header("Content-Type", "application/zip")
        self.send_header("Transfer-Encoding", "chunked")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Disposition", f"attachment; filename*=UTF-8''{quote(name, safe='')}")
        self.end_headers()
        self.streaming = True  # 도중에 실패하면 끝 표시 없이 끊겨서 브라우저가 실패로 처리한다
        with zipfile.ZipFile(ChunkedWriter(self.wfile), "w", strict_timestamps=False) as z:
            for path, arcname in items:
                info = zipfile.ZipInfo.from_file(path, arcname, strict_timestamps=False)
                if path.is_dir():
                    z.writestr(info, b"")
                    continue
                with open(path, "rb") as src, z.open(info, "w", force_zip64=True) as dst:
                    shutil.copyfileobj(src, dst, CHUNK)
        self.wfile.write(b"0\r\n\r\n")
        self.streaming = False

    def send_file(self, path, download):
        if not path.is_file():
            raise ApiError(400, "파일이 아니야")
        ctype = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        # 올린 HTML 등이 이 사이트 권한으로 실행되지 않도록 미디어만 바로 연다
        inline = not download and INLINE.match(ctype)
        with open(path, "rb") as f:
            size = os.fstat(f.fileno()).st_size
            try:
                rng = parse_range(self.headers.get("Range"), size)
            except ValueError:
                return self.reply(416, b"", "text/plain", [("Content-Range", f"bytes */{size}")])
            start, end = rng or (0, size - 1)
            self.send_response(HTTPStatus.PARTIAL_CONTENT if rng else HTTPStatus.OK)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(end - start + 1))
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Cache-Control", "private, no-cache")
            if rng:
                self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
            kind = "inline" if inline else "attachment"
            self.send_header("Content-Disposition", f"{kind}; filename*=UTF-8''{quote(path.name, safe='')}")
            self.end_headers()
            if self.command == "HEAD":
                return
            self.streaming = True
            f.seek(start)
            left = end - start + 1
            while left:
                chunk = f.read(min(CHUNK, left))
                if not chunk:
                    self.close_connection = True
                    break
                self.wfile.write(chunk)
                left -= len(chunk)
            self.streaming = False


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address, config, config_path=None):
        self.config_path = config_path
        self.limit_cache = (None, config["limit"])
        self.allow = config.get("allow", [])
        self.store = Store(config["data"], self.limit)
        self.auth = Auth(config)
        super().__init__(address, Handler)

    def allowed(self, ip):
        """사설 주소가 아니지만 allow 명령으로 직접 허용한 네트워크인지 확인한다."""
        self.limit()  # 설정 파일이 바뀌었으면 다시 읽는다
        return any(ip in ipaddress.ip_network(net) for net in self.allow)

    def limit(self):
        """limit, allow 명령으로 바꾼 값이 재시작 없이 반영되도록 설정 파일이 바뀌면 다시 읽는다."""
        if self.config_path:
            try:
                changed = os.stat(self.config_path).st_mtime_ns
                if changed != self.limit_cache[0]:
                    config = json.loads(Path(self.config_path).read_text())
                    self.limit_cache = (changed, config["limit"])
                    self.allow = config.get("allow", [])
            except (OSError, ValueError, KeyError):
                pass
        return self.limit_cache[1]


def parse_limit(text, most):
    """GB 단위 입력을 바이트로. 비어 있으면 최대치."""
    text = text.strip().upper().removesuffix("GB").strip()
    if not text:
        return most
    try:
        value = int(float(text) * GB)
    except (ValueError, OverflowError):
        raise ValueError("숫자로 적어줘. 예: 200")
    if value <= 0:
        raise ValueError("0보다 커야 해")
    if value > most:
        raise ValueError(f"최대 {floor_gb(most)} GB까지만 정할 수 있어 (남은 공간의 85%)")
    return value


def floor_gb(n):
    return f"{int(n / GB * 10) / 10:.1f}"


def setup(args):
    data = Path(args.data).expanduser().resolve()
    password = getpass.getpass("사용할 비밀번호 (8자 이상): ")
    if len(password) < 8:
        sys.exit("비밀번호는 8자 이상이어야 해")
    if getpass.getpass("한 번 더: ") != password:
        sys.exit("두 비밀번호가 달라")
    (data / MARKER).mkdir(parents=True, exist_ok=True)
    most = max_limit(data)
    print(f"남은 공간: {floor_gb(shutil.disk_usage(data).free)} GB")
    while True:
        try:
            limit = parse_limit(input(f"몇 GB까지 쓸까? (최대 {floor_gb(most)}, 그냥 Enter면 최대): "), most)
            break
        except EOFError:
            sys.exit("용량을 정하지 않아서 멈췄어")
        except ValueError as e:
            print(e)
    config = make_config(data, password, limit)
    try:  # 다시 설치해도 허용한 네트워크는 유지한다
        config["allow"] = json.loads(Path(args.config).read_text()).get("allow", [])
    except (OSError, ValueError):
        pass
    save_config(args.config, config)
    print(f"설정 완료. 저장 폴더: {data}, 한도: {floor_gb(limit)} GB")


def load_config(path):
    try:
        config = json.loads(Path(path).read_text())
    except FileNotFoundError:
        sys.exit("먼저 setup을 실행해줘")
    except PermissionError:
        sys.exit("설정을 읽을 권한이 없어. 설치한 계정으로 실행해줘")
    if "limit" not in config:
        sys.exit("용량 한도가 없는 예전 설정이야. 설치 명령을 다시 실행해줘")
    return config


def limit_command(args):
    config = load_config(args.config)
    data = Path(config["data"])
    if not (data / MARKER).is_dir():
        sys.exit("저장 장치가 연결되지 않았어. SSD를 확인해줘")
    used, most = tree_size(data), max_limit(data)
    if args.gb is not None:
        try:
            config["limit"] = parse_limit(args.gb, most)
        except ValueError as e:
            sys.exit(str(e))
        save_config(args.config, config)
    print(f"한도 {floor_gb(config['limit'])} GB, 사용 중 {floor_gb(used)} GB, 정할 수 있는 최대 {floor_gb(most)} GB")
    if used > config["limit"]:
        print("이미 한도를 넘었어. 있는 파일은 그대로 두고 새 업로드만 막아.")


def allow_command(args):
    config = load_config(args.config)
    nets = config.get("allow", [])
    if args.network:
        try:
            net = ipaddress.ip_network(args.network, strict=False)
        except ValueError:
            sys.exit("주소 형식이 이상해. 예: 192.167.45.0/24")
        if net.prefixlen < 8:
            sys.exit("범위가 너무 넓어")
        if args.remove:
            nets = [n for n in nets if n != str(net)]
        elif str(net) not in nets:
            nets.append(str(net))
        config["allow"] = nets
        save_config(args.config, config)
    print("추가로 허용한 네트워크: " + (", ".join(nets) or "없음"))


def run(args):
    server = Server((args.host, args.port), load_config(args.config), args.config)
    if server.store.ready():
        server.store.clean_tmp()
    else:
        print("경고: 저장 폴더가 없어. SSD 연결을 확인해줘", file=sys.stderr)

    def rescan_forever():
        while True:
            time.sleep(RESCAN_SECONDS)
            server.store.rescan()

    threading.Thread(target=rescan_forever, daemon=True).start()
    print(f"실행 중: http://{args.host}:{args.port}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


def main():
    parser = argparse.ArgumentParser(description="집 안에서만 쓰는 개인 파일 저장소")
    parser.add_argument("--config", default=str(HERE / "config.json"))
    sub = parser.add_subparsers(required=True)
    p = sub.add_parser("setup", help="저장 폴더, 비밀번호, 용량 한도 설정")
    p.add_argument("--data", required=True)
    p.set_defaults(func=setup)
    p = sub.add_parser("limit", help="용량 한도 보기/바꾸기")
    p.add_argument("gb", nargs="?", help="새 한도(GB)")
    p.set_defaults(func=limit_command)
    p = sub.add_parser("allow", help="집 네트워크가 사설 주소가 아닐 때 직접 허용")
    p.add_argument("network", nargs="?", help="예: 192.167.45.0/24")
    p.add_argument("--remove", action="store_true", help="허용 취소")
    p.set_defaults(func=allow_command)
    p = sub.add_parser("run", help="서버 실행")
    p.add_argument("--host", default="0.0.0.0")
    p.add_argument("--port", type=int, default=8080)
    p.set_defaults(func=run)
    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
