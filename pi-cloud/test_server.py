import http.client
import io
import json
import os
import tempfile
import threading
import unittest
import zipfile
from unittest import mock
from urllib.parse import quote

import server

PASSWORD = "correct horse"


class CloudTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = server.Path(tmp.name).resolve() / "data"
        (self.root / server.MARKER).mkdir(parents=True)
        self.srv = server.Server(("127.0.0.1", 0), server.make_config(self.root, PASSWORD, server.GB))
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.addCleanup(self.srv.server_close)
        self.addCleanup(self.srv.shutdown)
        self.cookie = ""
        status, headers, _ = self.post("login", password=PASSWORD)
        self.assertEqual(status, 200)
        self.cookie = headers["Set-Cookie"].split(";")[0]

    def req(self, method, path, body=None, **headers):
        c = http.client.HTTPConnection("127.0.0.1", self.srv.server_port, timeout=10)
        base = {"X-Pi-Cloud": "1", "Cookie": self.cookie}
        c.request(method, path, body, {k: v for k, v in {**base, **headers}.items() if v is not None})
        r = c.getresponse()
        out = r.status, r.headers, r.read()
        c.close()
        return out

    def post(self, action, **data):
        return self.req("POST", f"/api/{action}", json.dumps(data))

    def put(self, name, body=b"x", path=""):
        return self.req("PUT", f"/api/upload?path={quote(path)}&name={quote(name)}", body)

    def names(self, path=""):
        return [i["name"] for i in json.loads(self.req("GET", f"/api/list?path={quote(path)}")[2])["items"]]

    def test_login_required(self):
        for cookie in ("", "session=9999999999.bad", "session=x"):
            self.cookie = cookie
            self.assertEqual(self.req("GET", "/api/list")[0], 401)
            self.assertEqual(self.put("a")[0], 401)
        self.assertEqual(self.names_on_disk(), [])

    def names_on_disk(self):
        return sorted(p.name for p in self.root.iterdir() if p.name != server.MARKER)

    def test_login_lockout(self):
        for _ in range(server.MAX_FAILS):
            self.assertEqual(self.post("login", password="nope")[0], 401)
        self.assertEqual(self.post("login", password=PASSWORD)[0], 429)

    def test_csrf_header_required(self):
        self.assertEqual(self.req("POST", "/api/mkdir", "{}", **{"X-Pi-Cloud": None})[0], 403)

    def test_public_ip_rejected(self):
        with mock.patch.object(server.ipaddress, "ip_address", return_value=server.ipaddress.IPv4Address("8.8.8.8")):
            self.assertEqual(self.req("GET", "/")[0], 403)

    def test_file_lifecycle(self):
        body = os.urandom(3 * 1024 * 1024 + 7)
        self.assertEqual(self.post("mkdir", path="", name="사진")[0], 200)
        self.assertEqual(self.put("휴가 #1.jpg", body, "사진")[0], 201)
        url = "/api/file?path=" + quote("사진/휴가 #1.jpg")
        self.assertEqual(self.req("GET", url)[2], body)
        self.assertEqual(self.post("rename", path="사진/휴가 #1.jpg", name="b.jpg")[0], 200)
        self.assertEqual(self.names("사진"), ["b.jpg"])
        self.assertEqual(self.post("delete", path="사진")[0], 200)
        self.assertEqual(self.names(), [])
        self.assertEqual(list((self.root / server.MARKER).iterdir()), [])

    def test_never_overwrites(self):
        self.put("a.txt", b"1")
        self.assertEqual(json.loads(self.put("a.txt", b"2")[2])["name"], "a (1).txt")
        self.assertEqual((self.root / "a.txt").read_bytes(), b"1")
        self.assertEqual(self.post("rename", path="a (1).txt", name="a.txt")[0], 409)
        self.assertEqual(self.post("mkdir", path="", name="a.txt")[0], 409)

    def test_path_escape_blocked(self):
        (self.root.parent / "secret").write_text("s")
        (self.root / "link").symlink_to(self.root.parent)
        for p in ("../secret", "link/secret", "link", server.MARKER, "a/../../secret", "a\0b"):
            self.assertEqual(self.req("GET", "/api/file?path=" + quote(p))[0], 400, p)
            self.assertEqual(self.post("delete", path=p)[0], 400, p)
        for n in ("../x", "..", "", "a/b", server.MARKER, "a\nb"):
            self.assertEqual(self.put(n)[0], 400, n)
        self.assertEqual(self.post("delete", path="")[0], 400)
        self.assertTrue((self.root.parent / "secret").exists())

    def test_range(self):
        self.put("v.mp4", b"0123456789")
        u = "/api/file?path=v.mp4"
        for rng, status, body in (("bytes=2-4", 206, b"234"), ("bytes=7-", 206, b"789"), ("bytes=-2", 206, b"89"),
                                  ("bytes=0-99", 206, b"0123456789"), ("bytes=10-", 416, b""), ("junk", 200, b"0123456789")):
            s, _, b = self.req("GET", u, Range=rng)
            self.assertEqual((s, b), (status, body), rng)

    def test_html_is_not_rendered(self):
        self.put("x.html", b"<script>1</script>")
        self.put("x.svg", b"<svg/>")
        self.put("x.png", b"")
        for n, kind in (("x.html", "attachment"), ("x.svg", "attachment"), ("x.png", "inline")):
            self.assertTrue(self.req("GET", "/api/file?path=" + n)[1]["Content-Disposition"].startswith(kind))

    def test_search_and_korean_normalization(self):
        self.post("mkdir", path="", name="d")
        self.put("\u1112\u1161\u11ab.txt", path="d")  # 자모가 분리된 "한"
        found = json.loads(self.req("GET", "/api/search?q=" + quote("한"))[2])["items"]
        self.assertEqual([i["path"] for i in found], ["d/한.txt"])

    def test_missing_disk_and_full_disk(self):
        with mock.patch.object(server, "RESERVE", 1 << 60):
            self.assertEqual(self.put("a")[0], 507)
        (self.root / server.MARKER).rmdir()
        self.assertEqual(self.put("a")[0], 503)
        self.assertEqual(self.names_on_disk(), [])

    def test_over_limit_blocks_uploads_but_keeps_files(self):
        self.srv.limit_cache = (None, 100)
        self.assertEqual(self.put("a", b"x" * 60)[0], 201)
        self.assertEqual(self.req("GET", "/api/check?size=41")[0], 507)
        self.assertEqual(self.put("b", b"x" * 41)[0], 507)
        self.assertEqual(self.put("b", b"x" * 40)[0], 201)
        self.srv.limit_cache = (None, 10)  # 한도를 이미 쓴 양보다 낮춰도 파일은 그대로
        self.srv.store.rescan()
        self.assertEqual(self.put("c", b"x")[0], 507)
        self.assertEqual(self.names_on_disk(), ["a", "b"])
        self.assertEqual((self.root / "a").stat().st_size, 60)
        self.assertEqual(self.req("GET", "/api/file?path=a")[0], 200)
        self.post("delete", path="a")
        self.assertEqual(json.loads(self.req("GET", "/api/list")[2])["usage"], {"used": 40, "limit": 10})
        self.assertEqual(self.srv.store.pending, 0)

    def test_limit_is_at_most_85_percent_of_free(self):
        (self.root / "a").write_bytes(b"x" * 100)
        with mock.patch.object(server.shutil, "disk_usage", return_value=mock.Mock(free=1000 * server.GB)):
            most = server.max_limit(self.root)
        self.assertEqual(most, 850 * server.GB + 100)
        self.assertEqual(server.parse_limit("", most), most)
        self.assertEqual(server.parse_limit("200 GB", most), 200 * server.GB)
        for bad in ("851", "0", "-1", "abc", "nan", "inf"):
            with self.assertRaises(ValueError, msg=bad):
                server.parse_limit(bad, most)

    def test_limit_change_applies_without_restart(self):
        path = self.root.parent / "config.json"
        config = server.make_config(self.root, PASSWORD, 100)
        server.save_config(path, config)
        self.srv.config_path = path
        self.assertEqual(self.srv.limit(), 100)
        server.save_config(path, {**config, "limit": 5})
        self.assertEqual(self.srv.limit(), 5)
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def test_allowed_network(self):
        path = self.root.parent / "config.json"
        server.save_config(path, server.make_config(self.root, PASSWORD, 100))
        self.srv.config_path = path
        ip = server.ipaddress.ip_address
        run = lambda *a: server.allow_command(mock.Mock(config=path, network=a[0], remove=len(a) > 1))
        self.assertFalse(self.srv.allowed(ip("192.167.45.9")))
        with mock.patch("builtins.print"):
            run("192.167.45.117/24")
            self.assertTrue(self.srv.allowed(ip("192.167.45.9")))
            self.assertFalse(self.srv.allowed(ip("192.167.46.9")))
            self.assertFalse(self.srv.allowed(ip("8.8.8.8")))
            run("192.167.45.0/24", "remove")
        self.assertFalse(self.srv.allowed(ip("192.167.45.9")))
        for bad in ("0.0.0.0/0", "abc"):
            with self.assertRaises(SystemExit):
                run(bad)

    def test_folder_upload_and_zip(self):
        url = "/api/upload?path=&name=f.txt&sub="
        self.assertEqual(self.req("PUT", url + quote("여행/1일차"), b"hello")[0], 201)
        self.assertEqual(self.req("PUT", url + quote("../x"), b"hello")[0], 400)
        self.put("g.bin", b"y" * 3000000)
        status, _, body = self.req("GET", "/api/zip?path=" + quote("여행") + "&path=g.bin")
        self.assertEqual(status, 200)
        with zipfile.ZipFile(io.BytesIO(body)) as z:
            self.assertIsNone(z.testzip())
            self.assertEqual(z.namelist(), ["여행/", "여행/1일차/", "여행/1일차/f.txt", "g.bin"])
            self.assertEqual(z.read("여행/1일차/f.txt"), b"hello")
        self.assertEqual(self.req("GET", "/api/zip")[0], 400)
        self.assertEqual(self.req("GET", "/api/zip?path=..")[0], 400)


if __name__ == "__main__":
    unittest.main()
