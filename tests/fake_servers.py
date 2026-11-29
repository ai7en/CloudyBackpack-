"""Тестовые серверы FTP и SMB2 (минимальные, только чтение) для проверки клиентов без сети."""
import hashlib
import hmac
import socket
import socketserver
import struct
import threading

from pm_installer import smb2


def _tree_lookup(fs, path):
    path = path.strip("/")
    return fs.get(path)


# ------------------------------------------------------------------ FTP
class FtpServer:
    """fs: {"dir": None (папка), "dir/file.zip": b"..."}; корень всегда есть."""

    def __init__(self, fs, user="bob", password="pw", anonymous=False, support_rest=True):
        self.fs, self.user, self.password, self.anon, self.rest_ok = fs, user, password, anonymous, support_rest
        self.retr_log = []
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(5)
        self.port = self.sock.getsockname()[1]
        self.alive = True
        threading.Thread(target=self._accept, daemon=True).start()

    def close(self):
        self.alive = False
        self.sock.close()

    def _accept(self):
        while self.alive:
            try:
                c, _ = self.sock.accept()
            except OSError:
                return
            threading.Thread(target=self._serve, args=(c,), daemon=True).start()

    def _list(self, path):
        path = path.strip("/")
        names = {}
        for k, v in self.fs.items():
            if path and not k.startswith(path + "/"):
                continue
            rest = k[len(path) + 1:] if path else k
            head = rest.split("/")[0]
            names[head] = names.get(head) or ("/" in rest or v is None)
        lines = []
        for n, is_dir in sorted(names.items()):
            if is_dir:
                lines.append(f"drwxr-xr-x 2 u g 4096 Jan  1 12:00 {n}")
            else:
                full = f"{path}/{n}" if path else n
                lines.append(f"-rw-r--r-- 1 u g {len(self.fs[full])} Jan  1 12:00 {n}")
        return "\r\n".join(lines) + ("\r\n" if lines else "")

    def _serve(self, c):
        f = c.makefile("rwb")

        def say(s):
            f.write((s + "\r\n").encode("utf-8"))
            f.flush()
        say("220 fake ftp")
        user, ok, pasv, rest = None, False, None, 0
        while True:
            line = f.readline().decode("utf-8", "replace").strip()
            if not line:
                break
            cmd, _, arg = line.partition(" ")
            cmd = cmd.upper()
            if cmd == "USER":
                user = arg
                say("331 password")
            elif cmd == "PASS":
                ok = (user == self.user and arg == self.password) or (self.anon and user == "anonymous")
                say("230 ok" if ok else "530 Login incorrect")
            elif not ok and cmd != "QUIT":
                say("530 login first")
            elif cmd == "TYPE":
                say("200 ok")
            elif cmd == "PASV":
                if pasv:
                    pasv.close()
                pasv = socket.socket()
                pasv.bind(("127.0.0.1", 0))
                pasv.listen(1)
                p = pasv.getsockname()[1]
                say(f"227 Entering Passive Mode (127,0,0,1,{p >> 8},{p & 255})")
            elif cmd == "MLSD":
                say("500 unsupported")
            elif cmd == "SIZE":
                v = self.fs.get(arg.strip("/"))
                say(f"213 {len(v)}" if v is not None else "550 no such file")
            elif cmd == "REST":
                if self.rest_ok:
                    rest = int(arg)
                    say("350 restarting")
                else:
                    say("502 REST not implemented")
            elif cmd == "LIST":
                path = arg.strip("/")
                if path and self.fs.get(path, 1) is not None:
                    say("550 not a directory")
                    continue
                say("150 here")
                d, _ = pasv.accept()
                d.sendall(self._list(path).encode("utf-8"))
                d.close()
                pasv.close()
                say("226 done")
            elif cmd == "RETR":
                data = self.fs.get(arg.strip("/"))
                if data is None:
                    say("550 no such file")
                    continue
                self.retr_log.append((arg, rest))
                say("150 sending")
                d, _ = pasv.accept()
                d.sendall(data[rest:])
                d.close()
                pasv.close()
                rest = 0
                say("226 done")
            elif cmd == "QUIT":
                say("221 bye")
                break
            else:
                say("500 ?")
        if pasv:
            pasv.close()
        c.close()


# ------------------------------------------------------------------ SMB2
STATUS_LOGON_FAILURE, STATUS_BAD_NETWORK_NAME, STATUS_NOT_FOUND = 0xC000006D, 0xC00000CC, 0xC0000034


class SmbServer:
    """shares: {"share": {"dir": None, "dir/a.zip": b"…"}}. require_signing — подпись обязательна."""

    def __init__(self, shares, user="bob", password="pw", domain="", require_signing=False):
        self.shares, self.user, self.password, self.domain = shares, user, password, domain
        self.require_signing = require_signing
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(5)
        self.port = self.sock.getsockname()[1]
        self.alive = True
        self.requests = []
        threading.Thread(target=self._accept, daemon=True).start()

    def close(self):
        self.alive = False
        self.sock.close()

    def _accept(self):
        while self.alive:
            try:
                c, _ = self.sock.accept()
            except OSError:
                return
            threading.Thread(target=self._serve, args=(c,), daemon=True).start()

    @staticmethod
    def _recv(c, n):
        buf = b""
        while len(buf) < n:
            ch = c.recv(n - len(buf))
            if not ch:
                raise EOFError
            buf += ch
        return buf

    def _serve(self, c):
        st = {"fids": {}, "share": None, "key": None, "chal": None, "authed": False}
        try:
            while True:
                n = struct.unpack(">I", b"\0" + self._recv(c, 4)[1:])[0]
                pkt = self._recv(c, n)
                self._handle(c, pkt, st)
        except (EOFError, OSError):
            pass
        finally:
            c.close()

    def _reply(self, c, pkt, status, body, sid=None, tid=0):
        h = smb2.HDR.unpack_from(pkt, 0)
        out = smb2.HDR.pack(b"\xfeSMB", 64, 1, status, h[4], 32, 0x1, 0, h[8], 0, tid, sid if sid is not None else h[11],
                            b"\0" * 16) + body
        c.sendall(b"\0" + struct.pack(">I", len(out))[1:] + out)

    def _files(self, st):
        return self.shares[st["share"]]

    def _handle(self, c, pkt, st):
        h = smb2.HDR.unpack_from(pkt, 0)
        cmd, flags, sid = h[4], h[6], h[11]
        body = pkt[64:]
        self.requests.append(cmd)
        if cmd not in (smb2.CMD_NEGOTIATE, smb2.CMD_SESSION) and self.require_signing:
            sig = pkt[48:64]
            zeroed = pkt[:48] + b"\0" * 16 + pkt[64:]
            good = st["key"] and (flags & 8) and hmac.new(st["key"], zeroed, hashlib.sha256).digest()[:16] == sig
            if not good:
                return self._reply(c, pkt, 0xC0000022, b"\x09\0\0\0")
        if cmd == smb2.CMD_NEGOTIATE:
            sec = b"\x60\x00"
            resp = struct.pack("<HHHHI", 65, 3 if self.require_signing else 1, 0x0210, 0, 0)
            resp = struct.pack("<HHHH16sIIIIQQHHI", 65, 3 if self.require_signing else 1, 0x0210, 0, b"G" * 16, 0,
                               1 << 20, 1 << 20, 1 << 20, 0, 0, 128, len(sec), 0) + sec
            return self._reply(c, pkt, 0, resp)
        if cmd == smb2.CMD_SESSION:
            off, ln = struct.unpack_from("<HH", body, 12)
            tok = pkt[off:off + ln]
            i = tok.find(b"NTLMSSP\0")
            mtype = struct.unpack_from("<I", tok, i + 8)[0]
            if mtype == 1:
                st["chal"] = b"\x01\x02\x03\x04\x05\x06\x07\x08"
                info = struct.pack("<HH", 7, 8) + struct.pack("<Q", 132000000000000000) + struct.pack("<HH", 0, 0)
                msg = (b"NTLMSSP\0" + struct.pack("<I", 2) + struct.pack("<HHI", 0, 0, 56)
                       + struct.pack("<I", 0xE2898215) + st["chal"] + b"\0" * 8
                       + struct.pack("<HHI", len(info), len(info), 56) + b"\0" * 8 + info)
                blob = smb2.spnego_resp(msg)
                resp = struct.pack("<HHHH", 9, 0, 72, len(blob)) + blob
                return self._reply(c, pkt, smb2.STATUS_MORE_PROCESSING, resp, sid=0x1234)
            m = tok[i:]
            fld = lambda o: struct.unpack_from("<HHI", m, o)
            nl, _, no = fld(20)
            dl, _, do = fld(28)
            ul, _, uo = fld(36)
            nt = m[no:no + nl]
            user = m[uo:uo + ul].decode("utf-16le")
            domain = m[do:do + dl].decode("utf-16le")
            key = smb2.ntowfv2(self.password, user, domain)
            proof = nt[:16]
            expect = hmac.new(key, st["chal"] + nt[16:], hashlib.md5).digest()
            if user != self.user or domain != self.domain or proof != expect:
                return self._reply(c, pkt, STATUS_LOGON_FAILURE, b"\x09\0\0\0\0\0\0\0")
            st["key"] = hmac.new(key, proof, hashlib.md5).digest()
            return self._reply(c, pkt, 0, struct.pack("<HHHH", 9, 0, 72, 0))
        if cmd == smb2.CMD_TREE:
            off, ln = struct.unpack_from("<HH", body, 4)
            path = pkt[off:off + ln].decode("utf-16le")
            share = path.split("\\")[-1]
            if share not in self.shares:
                return self._reply(c, pkt, STATUS_BAD_NETWORK_NAME, b"\x09\0\0\0")
            st["share"] = share
            return self._reply(c, pkt, 0, struct.pack("<HBBIII", 16, 1, 0, 0, 0, 0x1F01FF), tid=7)
        files = self._files(st) if st["share"] else {}
        if cmd == smb2.CMD_CREATE:
            options = struct.unpack_from("<I", body, 40)[0]
            noff, nlen = struct.unpack_from("<HH", body, 44)
            name = pkt[noff:noff + nlen].decode("utf-16le").replace("\\", "/").strip("/")
            is_dir = name == "" or files.get(name, 1) is None
            if (name and name not in files) or (options & 1 and not is_dir):
                return self._reply(c, pkt, STATUS_NOT_FOUND, b"\x09\0\0\0\0\0\0\0")
            fid = struct.pack("<QQ", len(st["fids"]) + 1, 99)
            st["fids"][fid] = name
            size = 0 if is_dir else len(files[name])
            resp = struct.pack("<HBBIQQQQQQII16sII", 89, 0, 0, 1, 0, 0, 0, 0, size, size, 0x10 if is_dir else 0x20, 0,
                               fid, 0, 0) + b"\0"
            return self._reply(c, pkt, 0, resp, tid=h[10])
        if cmd == smb2.CMD_QUERY_DIR:
            fid = body[8:24]
            fl = body[3]
            name = st["fids"].get(fid, "")
            if not fl & 1:
                return self._reply(c, pkt, smb2.STATUS_NO_MORE_FILES, b"\x09\0\0\0\0\0\0\0")
            prefix = name + "/" if name else ""
            seen = {}
            for k, v in files.items():
                if k.startswith(prefix) and k != name:
                    head = k[len(prefix):].split("/")[0]
                    seen[head] = seen.get(head) or ("/" in k[len(prefix):] or v is None)
            ents = [(".", True, 0), ("..", True, 0)]
            for n, d in sorted(seen.items()):
                ents.append((n, d, 0 if d else len(files[prefix + n])))
            buf = b""
            for idx, (n, d, size) in enumerate(ents):
                nm = n.encode("utf-16le")
                e = struct.pack("<IIQQQQQQIIIBB", 0, 0, 0, 0, 133000000000000000, 0, size, size, 0x10 if d else 0x20,
                                len(nm), 0, 0, 0) + b"\0" * 24 + nm
                e += b"\0" * (-len(e) % 8)
                if idx < len(ents) - 1:
                    e = struct.pack("<I", len(e)) + e[4:]
                buf += e
            return self._reply(c, pkt, 0, struct.pack("<HHI", 9, 72, len(buf)) + buf)
        if cmd == smb2.CMD_READ:
            length, offset = struct.unpack_from("<IQ", body, 4)
            fid = body[16:32]
            data = files[st["fids"][fid]][offset:offset + length]
            if not data:
                return self._reply(c, pkt, smb2.STATUS_END_OF_FILE, b"\x09\0\0\0\0\0\0\0")
            return self._reply(c, pkt, 0, struct.pack("<HBBIII", 17, 80, 0, len(data), 0, 0) + data)
        if cmd == smb2.CMD_CLOSE:
            return self._reply(c, pkt, 0, b"\x3c\0" + b"\0" * 58)
        self._reply(c, pkt, 0xC00000BB, b"\x09\0\0\0")
