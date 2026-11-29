"""FTP-сервер (ftp://[логин:пароль@]хост[:порт]/путь): папки, докачка (REST), список через MLSD или LIST."""
import ftplib
import logging
import posixpath
import re
import socket
from typing import List, Optional, Tuple

import requests

from ..constants import is_archive_name
from ..diagnostics import describe_network_error
from ..errors import InvalidLinkError, NetworkError
from ..urls import mask_url, split
from . import register
from .base import CloudProvider, RemoteDir, RemoteFile

log = logging.getLogger("pm_installer.ftp")
TIMEOUT = 20
MAX_DEPTH, MAX_ITEMS = 3, 300

_UNIX = re.compile(r"^([\-dl])[rwxsStT\-]{9}[+@.]?\s+\d+\s+\S+\s+\S+\s+(\d+)\s+\w{3}\s+\d+\s+[\d:]+\s+(.+)$")
_DOS = re.compile(r"^\d\d-\d\d-\d\d\s+\d\d:\d\d[AP]M\s+(<DIR>|\d+)\s+(.+)$")


def parse_list_line(line: str) -> Optional[Tuple[str, bool, int]]:
    """Строка ответа LIST (unix или IIS) → (имя, папка?, размер)."""
    line = line.rstrip("\r\n")
    m = _UNIX.match(line)
    if m:
        name = m.group(3).split(" -> ")[0]
        return name, m.group(1) == "d", int(m.group(2))
    m = _DOS.match(line)
    if m:
        return m.group(2), m.group(1) == "<DIR>", 0 if m.group(1) == "<DIR>" else int(m.group(1))
    return None


class FtpResponse:
    """Похоже на requests.Response ровно настолько, насколько нужно CloudProvider.download."""

    def __init__(self, ftp: ftplib.FTP, conn, start: int, size: Optional[int], url: str, resumed: bool):
        self._ftp, self._conn = ftp, conn
        self.status_code = 206 if resumed else 200
        self.url = url
        self.headers = {}
        if resumed and size:
            self.headers["Content-Range"] = f"bytes {start}-{size - 1}/{size}"
        self._done = False

    def iter_content(self, chunk_size=65536):
        try:
            while True:
                data = self._conn.recv(chunk_size)
                if not data:
                    self._done = True
                    return
                yield data
        except OSError as e:                                   # обрыв связи → повтор/докачка в базовом классе
            raise requests.ConnectionError(str(e)) from e

    def close(self):
        try:
            self._conn.close()
        except OSError:
            pass
        try:
            if self._done:
                self._ftp.voidresp()
        except (ftplib.Error, OSError):
            pass
        try:
            self._ftp.close()
        except OSError:
            pass


@register
class FtpProvider(CloudProvider):
    key = "ftp"
    label = "FTP"
    hosts = ()

    @classmethod
    def matches(cls, url: str) -> bool:
        return url.lower().startswith("ftp://")

    # ---- подключение
    def _connect(self, url: str) -> ftplib.FTP:
        p = split(url)
        if p.scheme == "ftps":
            raise InvalidLinkError("FTPS (шифрованный FTP) недоступен: в Python на консоли нет модуля ssl.")
        ftp = ftplib.FTP()
        ftp.encoding = "utf-8"
        try:
            ftp.connect(p.host, p.port or 21, timeout=TIMEOUT)
            ftp.login(p.user or "anonymous", p.password or "anonymous@")
            ftp.set_pasv(True)
        except ftplib.error_perm as e:
            ftp.close()
            if str(e).startswith("530"):
                raise InvalidLinkError("FTP: неверный логин или пароль (или анонимный вход запрещён).") from e
            raise InvalidLinkError(f"FTP: {e}") from e
        except (OSError, ftplib.Error, EOFError) as e:
            ftp.close()
            raise NetworkError(describe_network_error(e, f"ftp://{p.host}/")) from e
        return ftp

    @staticmethod
    def _mlsd_or_list(ftp: ftplib.FTP, path: str) -> List[Tuple[str, bool, int, str]]:
        out = []
        try:
            for name, facts in ftp.mlsd(path or "/", facts=["type", "size", "modify"]):
                t = facts.get("type", "").lower()
                if t in ("cdir", "pdir") or name in (".", ".."):
                    continue
                out.append((name, t == "dir", int(facts.get("size") or 0), facts.get("modify", "")))
            return out
        except ftplib.error_perm:
            pass                                                # MLSD не поддерживается — обычный LIST
        lines: List[str] = []
        ftp.retrlines("LIST " + (path or "/"), lines.append)
        for line in lines:
            r = parse_list_line(line)
            if r and r[0] not in (".", ".."):
                out.append((r[0], r[1], r[2], ""))
        return out

    # ---- список
    def list_dir(self, url: str, path: Optional[str] = None,
                 prefix: str = "") -> Tuple[List[RemoteDir], List[RemoteFile]]:
        base = "/" + split(url).path
        if path is None and is_archive_name(posixpath.basename(base)):   # ссылка прямо на файл
            ftp = self._connect(url)
            try:
                try:
                    size = ftp.size(base)
                except (ftplib.Error, OSError):
                    size = None
            finally:
                ftp.close()
            name = posixpath.basename(base)
            return [], [RemoteFile(name, size, {"url": url, "path": base, "display": name})]
        folder = path or base
        ftp = self._connect(url)
        try:
            try:
                entries = self._mlsd_or_list(ftp, folder)
            except ftplib.error_perm as e:
                raise InvalidLinkError(f"FTP: папка недоступна ({e}).") from e
            except (OSError, EOFError) as e:
                raise NetworkError(describe_network_error(e, url)) from e
        finally:
            try:
                ftp.close()
            except OSError:
                pass
        dirs, files = [], []
        for name, is_dir, size, mod in sorted(entries, key=lambda e: e[0].lower()):
            full = posixpath.join(folder, name)
            if is_dir:
                dirs.append(RemoteDir(name, full, {"prefix": f"{prefix}{name}/"}))
            elif is_archive_name(name):
                files.append(RemoteFile(name, size or None, {"url": url, "path": full, "display": prefix + name,
                                                             "modified": mod}))
        return dirs, files

    def list_files(self, url: str) -> List[RemoteFile]:
        out: List[RemoteFile] = []

        def walk(path, prefix, depth):
            dirs, files = self.list_dir(url, path, prefix)
            out.extend(files)
            if depth < MAX_DEPTH:
                for d in dirs:
                    if len(out) < MAX_ITEMS:
                        walk(d.path, d.meta["prefix"], depth + 1)
        walk(None, "", 0)
        return out[:MAX_ITEMS]

    # ---- загрузка
    def open_stream(self, remote: RemoteFile, start: int = 0):
        ftp = self._connect(remote.meta["url"])
        path = remote.meta["path"]
        try:
            ftp.voidcmd("TYPE I")
            resumed = False
            conn = None
            if start:
                try:
                    conn = ftp.transfercmd("RETR " + path, rest=start)
                    resumed = True
                except (ftplib.error_perm, ftplib.error_reply):
                    conn = None                                 # REST не поддерживается — качаем с начала
            if conn is None:
                conn = ftp.transfercmd("RETR " + path)
            conn.settimeout(TIMEOUT)
        except ftplib.error_perm as e:
            ftp.close()
            raise InvalidLinkError(f"FTP: не удалось открыть файл ({e}).") from e
        except (OSError, EOFError, ftplib.Error) as e:
            ftp.close()
            raise NetworkError(describe_network_error(e, mask_url(remote.meta["url"]))) from e
        return FtpResponse(ftp, conn, start, remote.size, mask_url(remote.meta["url"]), resumed)
