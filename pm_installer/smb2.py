"""Минимальный клиент SMB 2.x на чистом Python (только чтение): NTLMv2, подпись HMAC-SHA256.

Нужен потому, что в рантайме PortMaster нет ни smbprotocol, ни smbclient. Договаривается о диалектах
SMB 2.0.2 / 2.1 (их поддерживают Windows 7+, Samba 4+, роутеры/NAS); SMB1 и шифрование SMB3 не нужны.
Операции: подключение к шаре, список папки, чтение файла с произвольного смещения.
"""
import hashlib
import hmac
import os
import socket
import struct
import threading
import time
from typing import Iterator, List, NamedTuple, Optional, Tuple

# ---------------------------------------------------------------- статусы
STATUS_SUCCESS = 0
STATUS_PENDING = 0x00000103
STATUS_NO_MORE_FILES = 0x80000006
STATUS_MORE_PROCESSING = 0xC0000016
STATUS_END_OF_FILE = 0xC0000011
_STATUS_TEXT = {
    0xC000006D: "Неверный логин или пароль.",
    0xC000006E: "Вход запрещён для этой учётной записи.",
    0xC0000072: "Учётная запись отключена.",
    0xC0000071: "Пароль учётной записи истёк.",
    0xC0000234: "Учётная запись заблокирована.",
    0xC0000022: "Доступ запрещён.",
    0xC00000CC: "Такой общей папки (шары) нет на сервере.",
    0xC0000034: "Файл или папка не найдены.",
    0xC000003A: "Путь не найден.",
    0xC0000103: "Это не папка.",
    0xC00000BA: "Это папка, а не файл.",
    0xC000015B: "Нет права входа на этот сервер.",
    0xC0000005: "Ошибка доступа на сервере.",
    0xC00000B5: "Сервер не ответил вовремя.",
}


class SmbError(Exception):
    def __init__(self, status: int, text: str = ""):
        self.status = status
        super().__init__(text or _STATUS_TEXT.get(status) or f"Ошибка SMB 0x{status:08X}")

    @property
    def is_auth(self) -> bool:
        return self.status in (0xC000006D, 0xC000006E, 0xC0000072, 0xC0000071, 0xC0000234, 0xC000015B)


# ---------------------------------------------------------------- MD4 (в OpenSSL 3 его нет)
def md4(data: bytes) -> bytes:
    try:
        return hashlib.new("md4", data).digest()
    except (ValueError, TypeError):
        pass
    M = 0xFFFFFFFF

    def rol(x, n):
        return ((x << n) | (x >> (32 - n))) & M
    msg = bytearray(data)
    msg.append(0x80)
    while len(msg) % 64 != 56:
        msg.append(0)
    msg += struct.pack("<Q", (len(data) * 8) & 0xFFFFFFFFFFFFFFFF)
    a, b, c, d = 0x67452301, 0xEFCDAB89, 0x98BADCFE, 0x10325476
    o2 = [0, 4, 8, 12, 1, 5, 9, 13, 2, 6, 10, 14, 3, 7, 11, 15]
    o3 = [0, 8, 4, 12, 2, 10, 6, 14, 1, 9, 5, 13, 3, 11, 7, 15]
    for i in range(0, len(msg), 64):
        X = struct.unpack("<16I", bytes(msg[i:i + 64]))
        sa, sb, sc, sd = a, b, c, d
        for k in range(16):
            a = rol((a + ((b & c) | (~b & d)) + X[k]) & M, (3, 7, 11, 19)[k % 4])
            a, b, c, d = d, a, b, c
        for k in range(16):
            a = rol((a + ((b & c) | (b & d) | (c & d)) + X[o2[k]] + 0x5A827999) & M, (3, 5, 9, 13)[k % 4])
            a, b, c, d = d, a, b, c
        for k in range(16):
            a = rol((a + (b ^ c ^ d) + X[o3[k]] + 0x6ED9EBA1) & M, (3, 9, 11, 15)[k % 4])
            a, b, c, d = d, a, b, c
        a, b, c, d = (a + sa) & M, (b + sb) & M, (c + sc) & M, (d + sd) & M
    return struct.pack("<4I", a, b, c, d)


# ---------------------------------------------------------------- NTLMv2
def _hmac_md5(key: bytes, data: bytes) -> bytes:
    return hmac.new(key, data, hashlib.md5).digest()


def ntowfv2(password: str, user: str, domain: str) -> bytes:
    return _hmac_md5(md4(password.encode("utf-16le")), (user.upper() + domain).encode("utf-16le"))


NTLM_NEGOTIATE_FLAGS = 0xA0888215   # UNICODE|REQUEST_TARGET|SIGN|NTLM|ALWAYS_SIGN|EXTENDED_SESSIONSECURITY|TARGET_INFO|128|56


def ntlm_negotiate() -> bytes:
    return b"NTLMSSP\0" + struct.pack("<II", 1, NTLM_NEGOTIATE_FLAGS) + struct.pack("<HHI", 0, 0, 0) * 2


def parse_challenge(blob: bytes) -> Tuple[bytes, bytes, Optional[bytes]]:
    """→ (server_challenge, target_info, timestamp или None)."""
    i = blob.find(b"NTLMSSP\0")
    if i < 0 or struct.unpack_from("<I", blob, i + 8)[0] != 2:
        raise SmbError(0, "Сервер вернул непонятный ответ при входе (нет NTLM-вызова).")
    m = blob[i:]
    challenge = m[24:32]
    tlen, _, toff = struct.unpack_from("<HHI", m, 40)
    info = m[toff:toff + tlen]
    ts, pos = None, 0
    while pos + 4 <= len(info):
        av, ln = struct.unpack_from("<HH", info, pos)
        if av == 0:
            break
        if av == 7:
            ts = info[pos + 4:pos + 4 + ln]
        pos += 4 + ln
    return challenge, info, ts


def ntlm_authenticate(challenge_blob: bytes, user: str, password: str, domain: str,
                      client_challenge: Optional[bytes] = None, now: Optional[float] = None) -> Tuple[bytes, bytes]:
    """→ (AUTHENTICATE-сообщение, SessionBaseKey)."""
    srv, info, ts = parse_challenge(challenge_blob)
    if ts is None:
        ts = struct.pack("<Q", int((now if now is not None else time.time()) * 10_000_000) + 116444736000000000)
    cc = client_challenge or os.urandom(8)
    key = ntowfv2(password, user, domain)
    temp = b"\x01\x01" + b"\0" * 6 + ts + cc + b"\0" * 4 + info + b"\0" * 4
    proof = _hmac_md5(key, srv + temp)
    nt = proof + temp
    session_key = _hmac_md5(key, proof)
    lm = b"\0" * 24
    dom, usr, ws = domain.encode("utf-16le"), user.encode("utf-16le"), b""
    off = 88
    fields = b""
    payload = b""
    for blob in (lm, nt, dom, usr, ws, b""):
        fields += struct.pack("<HHI", len(blob), len(blob), off + len(payload))
        payload += blob
    msg = (b"NTLMSSP\0" + struct.pack("<I", 3) + fields + struct.pack("<I", NTLM_NEGOTIATE_FLAGS)
           + b"\0" * 8 + b"\0" * 16)          # версия (8) + MIC (16, не используется)
    assert len(msg) == off, len(msg)
    return msg + payload, session_key


# ---------------------------------------------------------------- SPNEGO (минимум)
def _der(tag: int, content: bytes) -> bytes:
    n = len(content)
    ln = bytes([n]) if n < 128 else (b"\x81" + bytes([n]) if n < 256 else b"\x82" + struct.pack(">H", n))
    return bytes([tag]) + ln + content


_OID_SPNEGO = bytes.fromhex("2b0601050502")
_OID_NTLM = bytes.fromhex("2b06010401823702020a")


def spnego_init(token: bytes) -> bytes:
    mech_types = _der(0xA0, _der(0x30, _der(0x06, _OID_NTLM)))
    mech_token = _der(0xA2, _der(0x04, token))
    return _der(0x60, _der(0x06, _OID_SPNEGO) + _der(0xA0, _der(0x30, mech_types + mech_token)))


def spnego_resp(token: bytes) -> bytes:
    return _der(0xA1, _der(0x30, _der(0xA2, _der(0x04, token))))


# ---------------------------------------------------------------- пакеты SMB2
HDR = struct.Struct("<4sHHIHHIIQIIQ16s")
CMD_NEGOTIATE, CMD_SESSION, CMD_TREE, CMD_CREATE, CMD_CLOSE, CMD_READ, CMD_QUERY_DIR = 0, 1, 3, 5, 6, 8, 14
FLAG_SIGNED = 0x8
FILE_ATTR_DIRECTORY = 0x10
EPOCH_DIFF = 116444736000000000


class Entry(NamedTuple):
    name: str
    is_dir: bool
    size: int
    mtime: float


class SmbClient:
    MAX_READ = 65536

    def __init__(self, host: str, port: int = 445, timeout: float = 20.0):
        self.host, self.port, self.timeout = host, port, timeout
        self.sock: Optional[socket.socket] = None
        self.msg_id = 0
        self.session_id = 0
        self.tree_id = 0
        self.sign_key: Optional[bytes] = None
        self.lock = threading.Lock()

    # ---- транспорт
    def connect(self) -> None:
        self.sock = socket.create_connection((self.host, self.port), timeout=self.timeout)
        self.sock.settimeout(self.timeout)

    def close(self) -> None:
        if self.sock:
            try:
                self.sock.close()
            finally:
                self.sock = None

    def _recv_exact(self, n: int) -> bytes:
        buf = bytearray()
        while len(buf) < n:
            chunk = self.sock.recv(n - len(buf))
            if not chunk:
                raise ConnectionResetError("Сервер закрыл соединение")
            buf += chunk
        return bytes(buf)

    def _send(self, cmd: int, body: bytes, credit_charge: int = 1) -> None:
        flags = FLAG_SIGNED if self.sign_key and cmd != CMD_NEGOTIATE else 0
        hdr = HDR.pack(b"\xfeSMB", 64, credit_charge if cmd != CMD_NEGOTIATE else 0, 0, cmd, 32, flags, 0,
                       self.msg_id, 0, self.tree_id, self.session_id, b"\0" * 16)
        pkt = hdr + body
        if flags & FLAG_SIGNED:
            sig = hmac.new(self.sign_key, pkt, hashlib.sha256).digest()[:16]
            pkt = pkt[:48] + sig + pkt[64:]
        self.msg_id += credit_charge
        self.sock.sendall(b"\0" + struct.pack(">I", len(pkt))[1:] + pkt)

    def _recv(self) -> Tuple[int, bytes, int]:
        """→ (status, тело, session_id); STATUS_PENDING пропускается."""
        while True:
            n = struct.unpack(">I", b"\0" + self._recv_exact(4)[1:])[0]
            data = self._recv_exact(n)
            if data[:4] != b"\xfeSMB":
                raise SmbError(0, "Сервер ответил не по протоколу SMB2 (возможно, включён только SMB1/SMB3-шифрование).")
            h = HDR.unpack_from(data, 0)
            status, sid = h[3], h[11]
            if status == STATUS_PENDING:
                continue
            return status, data, sid

    def _call(self, cmd: int, body: bytes, ok=(STATUS_SUCCESS,), credit_charge: int = 1):
        with self.lock:
            self._send(cmd, body, credit_charge)
            status, data, sid = self._recv()
        if status not in ok:
            raise SmbError(status)
        return status, data, sid

    # ---- сессия
    def login(self, user: str, password: str, domain: str = "") -> None:
        guid = os.urandom(16)
        neg = struct.pack("<HHHHI16sQ", 36, 2, 1, 0, 0, guid, 0) + struct.pack("<HH", 0x0202, 0x0210)
        _, data, _ = self._call(CMD_NEGOTIATE, neg)
        b = data[64:]
        sec_mode, dialect = struct.unpack_from("<HH", b, 2)
        if dialect not in (0x0202, 0x0210):
            raise SmbError(0, f"Сервер выбрал неподдерживаемую версию SMB (0x{dialect:04X}). Нужен SMB 2.x.")
        self.MAX_READ = min(self.MAX_READ, max(4096, struct.unpack_from("<I", b, 32)[0]))
        required = bool(sec_mode & 0x2)

        def sess(token: bytes):
            body = struct.pack("<HBBIIHHQ", 25, 0, 1, 0, 0, 88, len(token), 0) + token
            return self._call(CMD_SESSION, body, ok=(STATUS_SUCCESS, STATUS_MORE_PROCESSING))
        st, data, sid = sess(spnego_init(ntlm_negotiate()))
        if st != STATUS_MORE_PROCESSING:
            raise SmbError(0, "Неожиданный ответ сервера при входе.")
        self.session_id = sid
        off, ln = struct.unpack_from("<HH", data, 64 + 4)
        challenge = data[off:off + ln]
        auth, base_key = ntlm_authenticate(challenge, user, password, domain)
        st, data, _ = sess(spnego_resp(auth))
        flags = struct.unpack_from("<H", data, 64 + 2)[0]
        if required:                                           # сервер требует подпись всех пакетов
            if flags & 0x3:
                raise SmbError(0, "Сервер требует подпись, а гостевой вход её не поддерживает: укажите логин и пароль.")
            self.sign_key = base_key

    def tree_connect(self, share: str) -> None:
        path = f"\\\\{self.host}\\{share}".encode("utf-16le")
        body = struct.pack("<HHHH", 9, 0, 72, len(path)) + path
        _, data, _ = self._call(CMD_TREE, body)
        self.tree_id = HDR.unpack_from(data, 0)[10]

    # ---- файловые операции
    def _create(self, path: str, directory: bool) -> bytes:
        name = path.replace("/", "\\").strip("\\").encode("utf-16le")
        access, options = (0x00100081, 0x1) if directory else (0x00120089, 0x40)
        body = struct.pack("<HBBIQQIIIIIHHII", 57, 0, 0, 2, 0, 0, access, 0, 7, 1, options, 120, len(name), 0, 0)
        _, data, _ = self._call(CMD_CREATE, body + (name or b"\0"))
        return data[64 + 64:64 + 80]

    def _close(self, fid: bytes) -> None:
        try:
            self._call(CMD_CLOSE, struct.pack("<HHI16s", 24, 0, 0, fid))
        except (SmbError, OSError):
            pass

    def list_dir(self, path: str = "") -> List[Entry]:
        fid = self._create(path, True)
        out: List[Entry] = []
        try:
            first = True
            while True:
                pattern = "*".encode("utf-16le")
                body = struct.pack("<HBBI16sHHI", 33, 0x03, 1 if first else 0, 0, fid, 96, len(pattern), 65536) + pattern
                first = False
                try:
                    _, data, _ = self._call(CMD_QUERY_DIR, body)
                except SmbError as e:
                    if e.status == STATUS_NO_MORE_FILES:
                        break
                    raise
                off, ln = struct.unpack_from("<HI", data, 64 + 2)
                buf, pos = data[off:off + ln], 0
                while True:
                    nxt = struct.unpack_from("<I", buf, pos)[0]
                    wtime = struct.unpack_from("<Q", buf, pos + 24)[0]
                    size = struct.unpack_from("<Q", buf, pos + 40)[0]
                    attrs, nlen = struct.unpack_from("<II", buf, pos + 56)
                    name = buf[pos + 94:pos + 94 + nlen].decode("utf-16le", "replace")
                    if name not in (".", ".."):
                        out.append(Entry(name, bool(attrs & FILE_ATTR_DIRECTORY), size,
                                         max(0.0, (wtime - EPOCH_DIFF) / 10_000_000)))
                    if not nxt:
                        break
                    pos += nxt
        finally:
            self._close(fid)
        return out

    def open_file(self, path: str) -> Tuple[bytes, int]:
        """→ (идентификатор файла, размер)."""
        name = path.replace("/", "\\").strip("\\").encode("utf-16le")
        body = struct.pack("<HBBIQQIIIIIHHII", 57, 0, 0, 2, 0, 0, 0x00120089, 0, 7, 1, 0x40, 120, len(name), 0, 0)
        _, data, _ = self._call(CMD_CREATE, body + name)
        size = struct.unpack_from("<Q", data, 64 + 48)[0]
        return data[64 + 64:64 + 80], size

    def read(self, fid: bytes, offset: int, length: int) -> bytes:
        length = min(length, self.MAX_READ)
        body = struct.pack("<HBBIQ16sIIIHHB", 49, 0, 0, length, offset, fid, 1, 0, 0, 0, 0, 0)
        try:
            _, data, _ = self._call(CMD_READ, body)
        except SmbError as e:
            if e.status == STATUS_END_OF_FILE:
                return b""
            raise
        doff = data[64 + 2]
        dlen = struct.unpack_from("<I", data, 64 + 4)[0]
        return data[doff:doff + dlen]

    def read_file(self, fid: bytes, size: int, start: int = 0) -> Iterator[bytes]:
        pos = start
        while pos < size:
            chunk = self.read(fid, pos, min(self.MAX_READ, size - pos))
            if not chunk:
                break
            pos += len(chunk)
            yield chunk

    def close_file(self, fid: bytes) -> None:
        self._close(fid)


def connect(host: str, port: int, user: str, password: str, share: str, timeout: float = 20.0) -> SmbClient:
    """Открывает сессию и подключается к шаре. user вида «ДОМЕН\\имя» или «имя@домен» разбирается."""
    domain = ""
    if "\\" in user or ";" in user:
        domain, user = user.replace(";", "\\", 1).split("\\", 1)
    elif "@" in user:
        user, domain = user.split("@", 1)
    c = SmbClient(host, port, timeout)
    try:
        c.connect()
        c.login(user or "guest", password, domain)
        c.tree_connect(share)
    except BaseException:
        c.close()
        raise
    return c
