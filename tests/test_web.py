import http.client
import json
import os
import shutil
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from pm_installer import gui as G  # noqa: E402
from pm_installer.clouds import RemoteFile  # noqa: E402
from pm_installer.errors import InvalidLinkError  # noqa: E402
from pm_installer.settings import SettingsStore  # noqa: E402
from pm_installer.web import WebServer  # noqa: E402
from test_manager import FakeBackend, PROFILES  # noqa: E402


class WebTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="pmweb_"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.store = SettingsStore(self.tmp / "home")
        self.st = self.store.load()
        self.web = WebServer(self.st, self.store, PROFILES, str(self.tmp / "root"), port=18765, pin="1234")
        self.web.start()
        self.addCleanup(self.web.stop)
        self.cookie = None

    def req(self, method, path, body=None, headers=None, raw=None, cookie=True):
        c = http.client.HTTPConnection("127.0.0.1", self.web.port, timeout=5)
        h = {"X-Requested-With": "pm", "Content-Type": "application/json"}
        if cookie and self.cookie:
            h["Cookie"] = self.cookie
        h.update(headers or {})
        data = raw if raw is not None else (json.dumps(body).encode() if body is not None else None)
        c.request(method, path, data, h)
        r = c.getresponse()
        out = r.read()
        c.close()
        return r, out

    def login(self, pin="1234"):
        r, _ = self.req("POST", "/login", raw=f"pin={pin}".encode(),
                        headers={"Content-Type": "application/x-www-form-urlencoded"})
        if r.status == 303:
            self.cookie = r.getheader("Set-Cookie").split(";")[0]
        return r

    def api(self, method, path, body=None):
        r, out = self.req(method, path, body)
        return r.status, json.loads(out)

    def test_requires_login(self):
        r, out = self.req("GET", "/")
        self.assertIn("PIN", out.decode())
        self.assertEqual(self.req("GET", "/api/state")[0].status, 401)
        self.assertEqual(self.login("0000").status, 401)
        self.assertEqual(self.login().status, 303)
        self.assertIn("Cloud Port Installer", self.req("GET", "/")[1].decode())
        self.assertNotIn("PIN с экрана", self.req("GET", "/")[1].decode())
        self.assertEqual(self.api("GET", "/api/state")[0], 200)

    def test_lockout_after_failures(self):
        for _ in range(5):
            self.assertEqual(self.login("1").status, 401)
        self.assertEqual(self.login("1234").status, 429, "правильный PIN тоже блокируется на время паузы")

    def test_crud_persists_and_reorders(self):
        self.login()
        code, j = self.api("POST", "/api/clouds", {"name": "A", "url": "https://disk.yandex.ru/d/1", "cloud": "auto"})
        self.assertEqual(code, 200)
        self.api("POST", "/api/clouds", {"url": "https://drive.google.com/drive/folders/2", "cloud": "gdrive"})
        self.assertEqual([c["url"] for c in self.st.clouds],
                         ["https://disk.yandex.ru/d/1", "https://drive.google.com/drive/folders/2"])
        self.assertEqual(self.store.load().clouds[1]["cloud"], "gdrive", "сохранено на диск")
        self.assertEqual(j["clouds"][0]["title"], "A")
        code, j = self.api("POST", "/api/clouds/1/up")
        self.assertEqual(j["clouds"][0]["cloud"], "gdrive")
        code, j = self.api("PUT", "/api/clouds/0", {"name": "G", "url": "https://drive.google.com/drive/folders/2"})
        self.assertEqual(j["clouds"][0]["title"], "G")
        code, j = self.api("DELETE", "/api/clouds/0")
        self.assertEqual(len(j["clouds"]), 1)
        self.assertEqual(self.api("DELETE", "/api/clouds/9")[0], 404)

    def test_validation(self):
        self.login()
        self.assertEqual(self.api("POST", "/api/clouds", {"url": ""})[0], 400)
        self.assertEqual(self.api("POST", "/api/clouds", {"url": "a b.c"})[0], 400)
        self.assertEqual(self.api("POST", "/api/clouds", {"url": "x.y/z", "cloud": "nope"})[0], 400)
        self.assertEqual(self.api("POST", "/api/clouds", {"url": "disk.yandex.ru/d/1"})[0], 200)
        self.assertEqual(self.api("POST", "/api/clouds", {"url": "disk.yandex.ru/d/1"})[0], 409)
        self.assertEqual(self.req("POST", "/api/clouds", raw=b"{oops")[0].status, 400)
        self.assertEqual(self.req("POST", "/api/clouds", raw=b"[1]")[0].status, 400)

    def test_csrf_guards(self):
        self.login()
        r, _ = self.req("POST", "/api/clouds", {"url": "a.b/c"}, headers={"X-Requested-With": ""})
        self.assertEqual(r.status, 403)
        r, _ = self.req("POST", "/api/clouds", {"url": "a.b/c"}, headers={"Origin": "http://evil.example"})
        self.assertEqual(r.status, 403)
        self.assertEqual(self.st.clouds, [])

    def test_settings_update(self):
        self.login()
        code, j = self.api("PUT", "/api/settings", {"conflict_policy": "backup", "keep_downloads": True,
                                                    "firmware": "muos"})
        self.assertEqual(code, 200)
        self.assertEqual((self.st.conflict_policy, self.st.keep_downloads, self.st.firmware), ("backup", True, "muos"))
        self.assertEqual(self.api("PUT", "/api/settings", {"conflict_policy": "x"})[0], 400)
        self.assertEqual(self.api("PUT", "/api/settings", {"firmware": "zzz"})[0], 400)

    def test_check_link(self):
        self.login()
        inst = mock.Mock()
        prov = mock.Mock()
        prov.label = "Яндекс.Диск"
        inst.open_dir.return_value = (prov, [object()], [RemoteFile("a.zip"), RemoteFile("b.7z")])
        with mock.patch("pm_installer.installer.PortInstaller", return_value=inst):
            code, j = self.api("POST", "/api/check", {"url": "https://yadi.sk/d/x"})
        self.assertEqual((j["ok"], j["folders"], j["archives"], j["examples"]), (True, 1, 2, ["a.zip", "b.7z"]))
        inst.open_dir.side_effect = InvalidLinkError("закрыто")
        with mock.patch("pm_installer.installer.PortInstaller", return_value=inst):
            code, j = self.api("POST", "/api/check", {"url": "https://yadi.sk/d/x"})
        self.assertEqual((j["ok"], j["error"]), (False, "закрыто"))

    def test_port_fallback_and_stop(self):
        other = WebServer(self.st, self.store, PROFILES, port=self.web.port)
        other.start()
        self.assertEqual(other.port, self.web.port + 1)
        other.stop()
        self.web.stop()
        self.assertFalse(self.web.running)
        with self.assertRaises(OSError):
            http.client.HTTPConnection("127.0.0.1", self.web.port, timeout=1).request("GET", "/")


class WebScreenTests(unittest.TestCase):
    def test_screen_toggles_server_and_menu_entry(self):
        tmp = Path(tempfile.mkdtemp(prefix="pmws_"))
        self.addCleanup(shutil.rmtree, tmp, True)
        store = SettingsStore(tmp / "home")
        be = FakeBackend()
        g = G.Gui(store.load(), store, PROFILES, be, str(tmp / "root"), font_path="x.ttf")
        self.assertIn("Веб-интерфейс", G.MainMenu.ITEMS)
        g.push(G.WebScreen(g))
        g.web.port = 18790
        self.addCleanup(g.web.stop)
        be.queue += ["ok"]
        g.step()
        self.assertTrue(g.web.running)
        self.assertEqual(len(g.web.pin), 4)
        be.queue += ["back"]
        g.step()
        self.assertTrue(g.web.running, "после выхода с экрана сервер продолжает работать")
        g.push(G.WebScreen(g))
        be.queue += ["ok"]
        g.step()
        self.assertFalse(g.web.running)


if __name__ == "__main__":
    unittest.main()


class WebUpdateTests(WebTests):
    def test_update_source_and_actions(self):
        from pm_installer import updater
        from pm_installer.updater import UpdateInfo
        self.login()
        self.assertEqual(self.api("PUT", "/api/settings", {"update_url": "o/r"})[0], 200)
        self.assertEqual(self.st.update_url, "o/r")
        self.assertEqual(self.api("PUT", "/api/settings", {"update_url": "ftp://bad"})[0], 400)
        self.assertIn("GitHub o/r", self.api("GET", "/api/state")[1]["update_source"])
        newer = UpdateInfo("99.0.0", "u", "s", "заметки")
        with mock.patch.object(updater, "check", return_value=newer), \
                mock.patch.object(updater, "run_update", return_value=["a", "b"]) as ru:
            _, j = self.api("POST", "/api/update", {})
            self.assertEqual((j["ok"], j["newer"], j["latest"], j["notes"]), (True, True, "99.0.0", "заметки"))
            ru.assert_not_called()
            _, j = self.api("POST", "/api/update", {"apply": True})
            self.assertEqual((j["applied"], j["files"]), (True, 2))
        with mock.patch.object(updater, "check", side_effect=InvalidLinkError("нет сети")):
            self.assertEqual(self.api("POST", "/api/update", {})[1], {"ok": False, "error": "нет сети"})

    def test_masked_url_in_state(self):
        self.login()
        self.api("POST", "/api/clouds", {"url": "smb://bob:secret@h/s", "cloud": "smb"})
        c = self.api("GET", "/api/state")[1]["clouds"][0]
        self.assertEqual(c["shown"], "smb://bob:***@h/s")
        self.assertIn("secret", c["url"], "полная ссылка нужна для редактирования")
