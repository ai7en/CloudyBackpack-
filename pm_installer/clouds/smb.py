"""SMB-шара (smb://[ДОМЕН%5C]логин:пароль@хост[:порт]/шара/папка) через встроенный клиент SMB 2.x."""
import logging
import posixpath
import socket
import time
from typing import List, Optional, Tuple

import requests

from .. import smb2
from ..constants import is_archive_name
from ..diagnostics import describe_network_error
from ..errors import InvalidLinkError, NetworkError
from ..urls import mask_url, split
from . import register
from .base import CloudProvider, RemoteDir, RemoteFile

log = logging.getLogger("pm_installer.smb")
MAX_DEPTH, MAX_ITEMS = 3, 300


class SmbResponse:
    def __init__(self, client: smb2.SmbClient, fid: bytes, size: int, start: int, url: str):
        self._c, self._fid, self._size, self._start = client, fid, size, start
        self.status_code = 206 if start else 200
        self.url = url
        self.headers = {"Content-Range": f"bytes {start}-{size - 1}/{size}"} if start and size else {}

    def iter_content(self, chunk_size=65536):
        try:
            yield from self._c.read_file(self._fid, self._size, self._start)
        except (OSError, EOFError) as e:
            raise requests.ConnectionError(str(e)) from e
        except smb2.SmbError as e:
            raise requests.ConnectionError(f"SMB: {e}") from e

    def close(self):
        try:
            self._c.close_file(self._fid)
        except Exception:  # noqa: BLE001
            pass
        self._c.close()


@register
class SmbProvider(CloudProvider):
    key = "smb"
    label = "SMB (сетевая папка)"
    hosts = ()

    @classmethod
    def matches(cls, url: str) -> bool:
        return url.lower().startswith("smb://")

    @staticmethod
    def parse(url: str):
        p = split(url)
        parts = [x for x in p.path.split("/") if x]
        if not p.host or not parts:
            raise InvalidLinkError("Ссылка SMB должна иметь вид smb://логин:пароль@хост/шара/папка (имя шары обязательно).")
        return p, parts[0], "/".join(parts[1:])

    def _connect(self, url: str):
        p, share, _ = self.parse(url)
        try:
            return smb2.connect(p.host, p.port or 445, p.user, p.password, share)
        except smb2.SmbError as e:
            if e.is_auth or e.status in (0xC00000CC, 0xC0000022) or e.status == 0:
                raise InvalidLinkError(f"SMB: {e}") from e
            raise NetworkError(f"SMB: {e}") from e
        except (OSError, EOFError) as e:
            raise NetworkError(describe_network_error(e, f"smb://{p.host}/")) from e

    def list_dir(self, url: str, path: Optional[str] = None,
                 prefix: str = "") -> Tuple[List[RemoteDir], List[RemoteFile]]:
        p, share, sub = self.parse(url)
        folder = sub if path is None else path
        client = self._connect(url)
        try:
            if path is None and sub and is_archive_name(posixpath.basename(sub)):     # ссылка на файл
                parent = posixpath.dirname(sub)
                name = posixpath.basename(sub)
                for e in client.list_dir(parent):
                    if e.name == name and not e.is_dir:
                        return [], [RemoteFile(name, e.size, {"url": url, "path": sub, "display": name})]
                raise InvalidLinkError("SMB: файл не найден.")
            try:
                entries = client.list_dir(folder)
            except smb2.SmbError as e:
                raise InvalidLinkError(f"SMB: {e}") from e
            except (OSError, EOFError) as e:
                raise NetworkError(describe_network_error(e, f"smb://{p.host}/")) from e
        finally:
            client.close()
        dirs, files = [], []
        for e in sorted(entries, key=lambda x: x.name.lower()):
            full = f"{folder}/{e.name}" if folder else e.name
            if e.is_dir:
                dirs.append(RemoteDir(e.name, full, {"prefix": f"{prefix}{e.name}/"}))
            elif is_archive_name(e.name):
                files.append(RemoteFile(e.name, e.size, {
                    "url": url, "path": full, "display": prefix + e.name,
                    "modified": time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(e.mtime))}))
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

    def open_stream(self, remote: RemoteFile, start: int = 0):
        client = self._connect(remote.meta["url"])
        try:
            fid, size = client.open_file(remote.meta["path"])
        except smb2.SmbError as e:
            client.close()
            raise InvalidLinkError(f"SMB: {e}") from e
        except (OSError, EOFError) as e:
            client.close()
            raise NetworkError(describe_network_error(e, f"smb://{client.host}/")) from e
        return SmbResponse(client, fid, size, start, mask_url(remote.meta["url"]))
