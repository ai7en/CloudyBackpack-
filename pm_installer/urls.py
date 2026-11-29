"""Разбор ссылок с учётными данными (smb://user:pass@host/share, ftp://…) и скрытие пароля при показе/логах."""
import re
from typing import NamedTuple, Optional
from urllib.parse import unquote, urlsplit


class Parts(NamedTuple):
    scheme: str
    user: str
    password: str
    host: str
    port: Optional[int]
    path: str          # без начального «/», уже раскодирован


def split(url: str) -> Parts:
    u = urlsplit((url or "").strip())
    try:
        port = u.port
    except ValueError:
        port = None
    return Parts(u.scheme.lower(), unquote(u.username or ""), unquote(u.password or ""),
                 u.hostname or "", port, unquote(u.path).strip("/"))


_CRED = re.compile(r"^([a-z][a-z0-9+.-]*://)([^/@]*?)(?::[^/@]*)?@", re.I)


def mask_url(url: str) -> str:
    """Заменяет пароль в ссылке на *** (для экрана, журнала и истории)."""
    return _CRED.sub(lambda m: f"{m.group(1)}{m.group(2)}:***@" if ":" in m.group(0)[len(m.group(1)):-1]
                     else m.group(0), url or "")
