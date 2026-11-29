import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from pm_installer import smb2  # noqa: E402
from pm_installer.clouds import get_provider  # noqa: E402
from pm_installer.clouds.ftp import parse_list_line  # noqa: E402
from pm_installer.errors import InvalidLinkError, NetworkError  # noqa: E402
from pm_installer.urls import mask_url, split  # noqa: E402
from fake_servers import FtpServer, SmbServer  # noqa: E402

BIG = bytes(range(256)) * 1000          # 256000 байт — больше одного блока чтения SMB
FS = {"ports": None, "ports/a.zip": b"AAAA" * 10, "ports/readme.txt": b"hi", "ports/sub": None,
      "ports/sub/b.7z": BIG, "top.zip": b"T" * 5}


class Common(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="pmfs_"))
        self.addCleanup(shutil.rmtree, self.tmp, True)


class UrlTests(unittest.TestCase):
    def test_mask_and_split(self):
        self.assertEqual(mask_url("smb://bob:s3cret@h/s"), "smb://bob:***@h/s")
        self.assertEqual(mask_url("https://x.y/d/1"), "https://x.y/d/1")
        self.assertEqual(split("ftp://u:p%40ss@h:2121/a/b").password, "p@ss")


class Md4Tests(unittest.TestCase):
    def test_vectors(self):
        self.assertEqual(smb2.md4(b"abc").hex(), "a448017aaf21d8525fc10ae87aa6729d")
        self.assertEqual(smb2.md4(b"").hex(), "31d6cfe0d16ae931b73c59d7e0c089c0")
        self.assertEqual(smb2.md4("Password".encode("utf-16le")).hex(), "a4f49c406510bdcab6824ee7c30fd852")
        self.assertEqual(smb2.ntowfv2("Password", "User", "Domain").hex(), "0c868a403bfd7a93a3001ef22ef02e3f")

    def test_pure_python_matches_when_builtin_missing(self):
        from unittest import mock
        with mock.patch("hashlib.new", side_effect=ValueError):
            self.assertEqual(smb2.md4(b"message digest").hex(), "d9130a8164549fe818874806e1c7014b")


class FtpTests(Common):
    def setUp(self):
        super().setUp()
        self.srv = FtpServer(FS)
        self.addCleanup(self.srv.close)
        self.base = f"ftp://bob:pw@127.0.0.1:{self.srv.port}/ports"

    def test_parse_list_lines(self):
        self.assertEqual(parse_list_line("drwxr-xr-x 2 u g 4096 Jan  1 12:00 my dir"), ("my dir", True, 4096))
        self.assertEqual(parse_list_line("-rw-r--r-- 1 u g 12 Jan  1  2020 a b.zip"), ("a b.zip", False, 12))
        self.assertEqual(parse_list_line("01-02-24  03:04PM       <DIR>          Games"), ("Games", True, 0))
        self.assertEqual(parse_list_line("01-02-24  03:04PM                 99 x.zip"), ("x.zip", False, 99))
        self.assertIsNone(parse_list_line("total 5"))

    def test_list_dir_and_subfolder(self):
        prov = get_provider(self.base)
        self.assertEqual(prov.key, "ftp")
        dirs, files = prov.list_dir(self.base)
        self.assertEqual([d.name for d in dirs], ["sub"])
        self.assertEqual([(f.name, f.size) for f in files], [("a.zip", 40)])
        d2, f2 = prov.list_dir(self.base, dirs[0].path, dirs[0].meta["prefix"])
        self.assertEqual((f2[0].name, f2[0].meta["display"], f2[0].size), ("b.7z", "sub/b.7z", len(BIG)))
        self.assertEqual(sorted(f.name for f in prov.list_files(self.base)), ["a.zip", "b.7z"])

    def test_download_and_resume(self):
        prov = get_provider(self.base)
        _, files = prov.list_dir(self.base)
        out = prov.download(files[0], self.tmp)
        self.assertEqual(out.read_bytes(), b"AAAA" * 10)
        (self.tmp / "a.zip.part").write_bytes(b"AAAA" * 3)
        (self.tmp / "a.zip.part.id").write_text(prov._identity(files[0]))
        out = prov.download(files[0], self.tmp)
        self.assertEqual(out.read_bytes(), b"AAAA" * 10)
        self.assertEqual(self.srv.retr_log[-1][1], 12, "докачка со смещением REST")

    def test_rest_unsupported_restarts(self):
        srv = FtpServer(FS, support_rest=False)
        self.addCleanup(srv.close)
        base = f"ftp://bob:pw@127.0.0.1:{srv.port}/ports"
        prov = get_provider(base)
        _, files = prov.list_dir(base)
        (self.tmp / "a.zip.part").write_bytes(b"AAAA" * 3)
        (self.tmp / "a.zip.part.id").write_text(prov._identity(files[0]))
        self.assertEqual(prov.download(files[0], self.tmp).read_bytes(), b"AAAA" * 10)

    def test_direct_file_url(self):
        prov = get_provider(f"ftp://bob:pw@127.0.0.1:{self.srv.port}/top.zip")
        dirs, files = prov.list_dir(f"ftp://bob:pw@127.0.0.1:{self.srv.port}/top.zip")
        self.assertEqual((dirs, files[0].name, files[0].size), ([], "top.zip", 5))

    def test_errors(self):
        bad = f"ftp://bob:nope@127.0.0.1:{self.srv.port}/ports"
        with self.assertRaises(InvalidLinkError) as cm:
            get_provider(bad).list_dir(bad)
        self.assertIn("логин", str(cm.exception))
        missing = f"ftp://bob:pw@127.0.0.1:{self.srv.port}/nope"
        with self.assertRaises(InvalidLinkError):
            get_provider(missing).list_dir(missing)
        dead = "ftp://bob:pw@127.0.0.1:1/x"
        with self.assertRaises(NetworkError):
            get_provider(dead).list_dir(dead)

    def test_anonymous(self):
        srv = FtpServer(FS, anonymous=True)
        self.addCleanup(srv.close)
        url = f"ftp://127.0.0.1:{srv.port}/ports"
        self.assertEqual(len(get_provider(url).list_dir(url)[1]), 1)


class SmbTests(Common):
    def make(self, **kw):
        srv = SmbServer({"games": FS}, **kw)
        self.addCleanup(srv.close)
        return srv, f"smb://bob:pw@127.0.0.1:{srv.port}/games/ports"

    def test_list_and_download_multi_chunk(self):
        srv, base = self.make()
        prov = get_provider(base)
        self.assertEqual(prov.key, "smb")
        dirs, files = prov.list_dir(base)
        self.assertEqual([d.name for d in dirs], ["sub"])
        self.assertEqual([(f.name, f.size) for f in files], [("a.zip", 40)])
        d2, f2 = prov.list_dir(base, dirs[0].path, dirs[0].meta["prefix"])
        self.assertEqual((f2[0].name, f2[0].meta["display"]), ("b.7z", "sub/b.7z"))
        out = prov.download(f2[0], self.tmp)
        self.assertEqual(out.read_bytes(), BIG)

    def test_resume_from_offset(self):
        srv, base = self.make()
        prov = get_provider(base)
        _, f2 = prov.list_dir(base, "ports/sub", "sub/")
        (self.tmp / "b.7z.part").write_bytes(BIG[:100000])
        (self.tmp / "b.7z.part.id").write_text(prov._identity(f2[0]))
        self.assertEqual(prov.download(f2[0], self.tmp).read_bytes(), BIG)

    def test_signing_required(self):
        srv, base = self.make(require_signing=True)
        prov = get_provider(base)
        dirs, files = prov.list_dir(base)
        self.assertEqual(files[0].name, "a.zip")
        self.assertEqual(prov.download(files[0], self.tmp).read_bytes(), b"AAAA" * 10)

    def test_domain_and_file_url(self):
        srv = SmbServer({"games": FS}, domain="HOME")
        self.addCleanup(srv.close)
        url = f"smb://HOME;bob:pw@127.0.0.1:{srv.port}/games/top.zip".replace("HOME;", "HOME%5C")
        dirs, files = get_provider(url).list_dir(url)
        self.assertEqual((files[0].name, files[0].size), ("top.zip", 5))

    def test_auth_and_path_errors(self):
        srv, base = self.make()
        bad = base.replace("pw@", "wrong@")
        with self.assertRaises(InvalidLinkError) as cm:
            get_provider(bad).list_dir(bad)
        self.assertIn("пароль", str(cm.exception))
        noshare = base.replace("/games/", "/nope/")
        with self.assertRaises(InvalidLinkError) as cm:
            get_provider(noshare).list_dir(noshare)
        self.assertIn("шары", str(cm.exception))
        nofolder = base.replace("/ports", "/zzz")
        with self.assertRaises(InvalidLinkError):
            get_provider(nofolder).list_dir(nofolder)
        with self.assertRaises(InvalidLinkError):
            get_provider("smb://127.0.0.1").list_dir("smb://127.0.0.1")
        with self.assertRaises(NetworkError):
            get_provider("smb://bob:pw@127.0.0.1:1/games").list_dir("smb://bob:pw@127.0.0.1:1/games")


if __name__ == "__main__":
    unittest.main()
