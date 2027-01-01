#!/usr/bin/env python3
"""집 안에서만 쓰는 개인 파일 저장소. Python 표준 라이브러리만 사용한다.

  python3 server.py setup --data /mnt/ssd/cloud   # 저장 폴더와 비밀번호 설정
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
import sys
import threading
import time
import unicodedata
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


def make_config(data, password):
    salt = secrets.token_bytes(16)
    return {
        "data": str(data),
        "salt": salt.hex(),
        "password": hash_password(password, salt).hex(),
        "secret": secrets.token_hex(32),  # 비밀번호를 바꾸면 기존 로그인도 풀린다
    }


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
    def __init__(self, root):
        self.root = Path(root).resolve()
        self.tmp = self.root / MARKER
        self.lock = threading.Lock()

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
        u = shutil.disk_usage(self.root)
        return {"total": u.total, "free": u.free}

    def upload(self, rel, name, stream, length):
        folder, name = self.folder(rel), clean_name(name)
        if length > shutil.disk_usage(self.root).free - RESERVE:
            raise ApiError(507, "저장 공간이 부족해")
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
                self.folder(rel)
                dest, n = folder / name, 1
                while os.path.lexists(dest):  # 같은 이름은 덮어쓰지 않고 번호를 붙인다
                    dest = folder / f"{Path(name).stem} ({n}){Path(name).suffix}"
                    n += 1
                os.rename(tmp, dest)
            return dest.name
        finally:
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
            shutil.rmtree(path) if path.is_dir() else path.unlink()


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
        if not ip.is_private:  # 공유기 포트가 실수로 열려도 바깥 접속은 거절
            raise ApiError(403, "집 안에서만 접속할 수 있어")
        url = urlsplit(self.path)
        query = {k: v[0] for k, v in parse_qs(url.query, keep_blank_values=True).items()}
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
        if self.command == "PUT" and path == "/api/upload":
            name = store.upload(query.get("path", ""), query.get("name", ""), self.rfile, self.length())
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

    def __init__(self, address, config):
        self.store = Store(config["data"])
        self.auth = Auth(config)
        super().__init__(address, Handler)


def setup(args):
    data = Path(args.data).expanduser().resolve()
    password = getpass.getpass("사용할 비밀번호 (8자 이상): ")
    if len(password) < 8:
        sys.exit("비밀번호는 8자 이상이어야 해")
    if getpass.getpass("한 번 더: ") != password:
        sys.exit("두 비밀번호가 달라")
    (data / MARKER).mkdir(parents=True, exist_ok=True)
    config = Path(args.config)
    config.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(config, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with open(fd, "w") as f:
        json.dump(make_config(data, password), f)
    print(f"설정 완료. 저장 폴더: {data}")


def run(args):
    try:
        config = json.loads(Path(args.config).read_text())
    except FileNotFoundError:
        sys.exit("먼저 setup을 실행해줘")
    server = Server((args.host, args.port), config)
    if server.store.ready():
        server.store.clean_tmp()
    else:
        print("경고: 저장 폴더가 없어. SSD 연결을 확인해줘", file=sys.stderr)
    print(f"실행 중: http://{args.host}:{args.port}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


def main():
    parser = argparse.ArgumentParser(description="집 안에서만 쓰는 개인 파일 저장소")
    parser.add_argument("--config", default=str(HERE / "config.json"))
    sub = parser.add_subparsers(required=True)
    p = sub.add_parser("setup")
    p.add_argument("--data", required=True)
    p.set_defaults(func=setup)
    p = sub.add_parser("run")
    p.add_argument("--host", default="0.0.0.0")
    p.add_argument("--port", type=int, default=8080)
    p.set_defaults(func=run)
    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
