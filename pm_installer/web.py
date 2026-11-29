"""Веб-интерфейс управления облаками: открывается с телефона/ПК из той же Wi-Fi сети.

Доступ по PIN (показывается на экране консоли). Без внешних зависимостей: http.server из stdlib.
"""
import dataclasses
import hmac
import json
import logging
import os
import secrets
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import List, Optional
from urllib.parse import parse_qs

from . import __version__, updater
from .clouds import available_providers
from .errors import InstallerError
from .urls import mask_url
from .settings import CONFLICT_POLICIES, cloud_title

log = logging.getLogger("pm_installer.web")

DEFAULT_PORT = 8765
MAX_BODY = 64 * 1024
MAX_FAILS, LOCK_SECONDS = 5, 30


def local_ip() -> Optional[str]:
    """IP консоли в локальной сети (пакеты не отправляются — UDP connect лишь выбирает интерфейс)."""
    for target in ("10.255.255.255", "8.8.8.8"):
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect((target, 9))
            ip = s.getsockname()[0]
            if ip and not ip.startswith("127."):
                return ip
        except OSError:
            pass
        finally:
            s.close()
    return None


class WebError(Exception):
    def __init__(self, msg: str, code: int = 400):
        super().__init__(msg)
        self.code = code


class WebServer:
    def __init__(self, settings, store, profiles, root: str = "/", port: Optional[int] = None, pin: Optional[str] = None):
        self.settings, self.store, self.profiles, self.root = settings, store, profiles, root
        self.port = int(port or os.environ.get("PM_WEB_PORT") or DEFAULT_PORT)
        self.pin = pin or f"{secrets.randbelow(10000):04d}"
        self.lock = threading.RLock()
        self.sessions: set = set()
        self.fails = 0
        self.locked_until = 0.0
        self.httpd: Optional[ThreadingHTTPServer] = None
        self.thread: Optional[threading.Thread] = None

    # ---- жизненный цикл
    @property
    def running(self) -> bool:
        return self.httpd is not None

    def url(self) -> Optional[str]:
        ip = local_ip()
        return f"http://{ip}:{self.port}/" if ip else None

    def start(self) -> None:
        if self.httpd:
            return
        server = self
        last = None
        for p in range(self.port, self.port + 10):          # порт занят — берём следующий
            try:
                self.httpd = ThreadingHTTPServer(("0.0.0.0", p), type("H", (_Handler,), {"app": server}))
                self.port = p
                break
            except OSError as e:
                last = e
        if not self.httpd:
            raise InstallerError(f"Не удалось открыть порт {self.port}: {last}")
        self.httpd.daemon_threads = True
        self.thread = threading.Thread(target=self.httpd.serve_forever, kwargs={"poll_interval": 0.3}, daemon=True)
        self.thread.start()
        log.info("Веб-интерфейс: порт %d", self.port)

    def stop(self) -> None:
        httpd, self.httpd = self.httpd, None
        if httpd:
            httpd.shutdown()
            httpd.server_close()
            self.sessions.clear()
            log.info("Веб-интерфейс остановлен")

    # ---- авторизация
    def login(self, pin: str) -> Optional[str]:
        now = time.time()
        if now < self.locked_until:
            raise WebError("Слишком много попыток. Подождите полминуты.", 429)
        if hmac.compare_digest(pin.strip().encode(), self.pin.encode()):
            self.fails = 0
            sid = secrets.token_hex(16)
            self.sessions.add(sid)
            return sid
        self.fails += 1
        if self.fails >= MAX_FAILS:
            self.fails, self.locked_until = 0, now + LOCK_SECONDS
        return None

    # ---- данные
    def state(self) -> dict:
        with self.lock:
            st = self.settings
            return {
                "version": __version__,
                "clouds": [dict(c, title=cloud_title(c), shown=mask_url(c["url"])) for c in st.clouds],
                "types": [["auto", "Авто"]] + [[k, v] for k, v in available_providers()],
                "settings": {"firmware": st.firmware, "conflict_policy": st.conflict_policy,
                             "keep_downloads": st.keep_downloads, "update_url": st.update_url},
                "update_source": updater.source_label(st.update_url),
                "firmwares": [["auto", "Авто"]] + [[k, p.label] for k, p in self.profiles.items()],
                "policies": list(CONFLICT_POLICIES),
            }

    def _entry(self, d: dict) -> dict:
        url = str(d.get("url", "")).strip()
        name = str(d.get("name", "")).strip()[:80]
        cloud = str(d.get("cloud") or "auto")
        if not url or len(url) > 2000 or " " in url or ("." not in url and "://" not in url):
            raise WebError("Укажите ссылку на облако (например https://disk.yandex.ru/d/…).")
        if cloud != "auto" and cloud not in dict(available_providers()):
            raise WebError("Неизвестный тип облака.")
        return {"name": name, "url": url, "cloud": cloud}

    def _save(self) -> None:
        try:
            self.store.save(self.settings)
        except InstallerError as e:
            raise WebError(f"Не удалось сохранить: {e}", 500)

    def _index(self, i) -> int:
        try:
            i = int(i)
        except (TypeError, ValueError):
            raise WebError("Неверный номер.", 404)
        if not 0 <= i < len(self.settings.clouds):
            raise WebError("Облако не найдено (список изменился — обновите страницу).", 404)
        return i

    def add_cloud(self, d: dict) -> None:
        e = self._entry(d)
        with self.lock:
            if any(c["url"] == e["url"] for c in self.settings.clouds):
                raise WebError("Такая ссылка уже есть в списке.", 409)
            self.settings.clouds.append(e)
            self._save()

    def update_cloud(self, i, d: dict) -> None:
        e = self._entry(d)
        with self.lock:
            i = self._index(i)
            self.settings.clouds[i] = e
            self._save()

    def delete_cloud(self, i) -> None:
        with self.lock:
            del self.settings.clouds[self._index(i)]
            self._save()

    def move_cloud(self, i, delta: int) -> None:
        with self.lock:
            i = self._index(i)
            j = i + (-1 if delta < 0 else 1)
            if 0 <= j < len(self.settings.clouds):
                c = self.settings.clouds
                c[i], c[j] = c[j], c[i]
                self._save()

    def update_settings(self, d: dict) -> None:
        with self.lock:
            st = self.settings
            if "conflict_policy" in d:
                if d["conflict_policy"] not in CONFLICT_POLICIES:
                    raise WebError("Неверная политика конфликтов.")
                st.conflict_policy = d["conflict_policy"]
            if "keep_downloads" in d:
                st.keep_downloads = bool(d["keep_downloads"])
            if "update_url" in d:
                u = str(d["update_url"] or "").strip()
                if u and not updater.github_repo(u) and not u.startswith(("http://", "https://")):
                    raise WebError("Источник обновлений: «владелец/репозиторий», ссылка на GitHub или https-адрес VERSION.json.")
                st.update_url = u
            if "firmware" in d:
                if d["firmware"] != "auto" and d["firmware"] not in self.profiles:
                    raise WebError("Неизвестная прошивка.")
                st.firmware = d["firmware"]
            self._save()

    def check_update(self, apply: bool = False) -> dict:
        from .httpfallback import default_session
        try:
            info = updater.check(default_session(), self.settings.update_url)
            out = {"ok": True, "current": __version__, "latest": info.version, "newer": info.newer,
                   "notes": info.notes, "source": updater.source_label(self.settings.update_url)}
            if apply:
                if not info.newer:
                    return dict(out, applied=False)
                files = updater.run_update(default_session(), info, self.store.home / "backup")
                return dict(out, applied=True, files=len(files))
            return out
        except InstallerError as e:
            return {"ok": False, "error": str(e)}
        except Exception as e:  # noqa: BLE001
            log.exception("Обновление")
            return {"ok": False, "error": f"Непредвиденная ошибка: {e}"}

    def check_cloud(self, d: dict) -> dict:
        """Проверка ссылки: читает корень папки облака, ничего не скачивая."""
        from .installer import PortInstaller
        e = self._entry(d)
        with self.lock:
            st = dataclasses.replace(self.settings, url=e["url"], cloud=e["cloud"])
        inst = PortInstaller(st, self.profiles, root=self.root, temp_default=self.store.default_temp)
        try:
            provider, dirs, files = inst.open_dir()
        except InstallerError as ex:
            return {"ok": False, "error": str(ex)}
        except Exception as ex:  # noqa: BLE001
            log.exception("Проверка ссылки")
            return {"ok": False, "error": f"Непредвиденная ошибка: {ex}"}
        return {"ok": True, "provider": provider.label, "folders": len(dirs), "archives": len(files),
                "examples": [f.name for f in files[:5]]}


class _Handler(BaseHTTPRequestHandler):
    app: WebServer
    server_version = "CloudPortInstaller"
    protocol_version = "HTTP/1.0"

    def log_message(self, fmt, *args):
        log.debug("%s " + fmt, self.address_string(), *args)

    # ---- утилиты
    def _send(self, code: int, body: bytes, ctype: str = "application/json; charset=utf-8", extra=()):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        for k, v in extra:
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _json(self, obj, code: int = 200):
        self._send(code, json.dumps(obj, ensure_ascii=False).encode("utf-8"))

    def _sid(self) -> str:
        for part in self.headers.get("Cookie", "").split(";"):
            k, _, v = part.strip().partition("=")
            if k == "pmsid":
                return v
        return ""

    def _authed(self) -> bool:
        return self._sid() in self.app.sessions

    def _body(self) -> bytes:
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            n = 0
        if n > MAX_BODY:
            raise WebError("Слишком большой запрос.", 413)
        return self.rfile.read(n) if n else b""

    def _same_origin(self) -> bool:
        origin = self.headers.get("Origin")
        return not origin or origin.split("://", 1)[-1] == self.headers.get("Host", "")

    # ---- маршруты
    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if path == "/":
            self._send(200, (PAGE if self._authed() else LOGIN.replace("{MSG}", "")).encode("utf-8"),
                       "text/html; charset=utf-8")
        elif path == "/api/state":
            if not self._authed():
                return self._json({"error": "Нужен вход."}, 401)
            self._json(self.app.state())
        else:
            self._json({"error": "Не найдено."}, 404)

    def do_POST(self):
        self._dispatch("POST")

    def do_PUT(self):
        self._dispatch("PUT")

    def do_DELETE(self):
        self._dispatch("DELETE")

    def _dispatch(self, method: str):
        path = self.path.split("?", 1)[0]
        try:
            body = self._body()
            if path == "/login" and method == "POST":
                return self._login(body)
            if not self._authed():
                return self._json({"error": "Нужен вход."}, 401)
            if not self._same_origin() or self.headers.get("X-Requested-With") != "pm":
                return self._json({"error": "Запрос отклонён."}, 403)
            data = json.loads(body.decode("utf-8")) if body else {}
            if not isinstance(data, dict):
                raise WebError("Ожидался объект JSON.")
            parts = [p for p in path.split("/") if p]
            app = self.app
            if parts == ["api", "clouds"] and method == "POST":
                app.add_cloud(data)
            elif parts == ["api", "check"] and method == "POST":
                return self._json(app.check_cloud(data))
            elif parts == ["api", "update"] and method == "POST":
                return self._json(app.check_update(bool(data.get("apply"))))
            elif parts == ["api", "settings"] and method == "PUT":
                app.update_settings(data)
            elif len(parts) == 3 and parts[:2] == ["api", "clouds"] and method == "PUT":
                app.update_cloud(parts[2], data)
            elif len(parts) == 3 and parts[:2] == ["api", "clouds"] and method == "DELETE":
                app.delete_cloud(parts[2])
            elif len(parts) == 4 and parts[:2] == ["api", "clouds"] and parts[3] in ("up", "down") and method == "POST":
                app.move_cloud(parts[2], -1 if parts[3] == "up" else 1)
            else:
                return self._json({"error": "Не найдено."}, 404)
            self._json(app.state())
        except WebError as e:
            self._json({"error": str(e)}, e.code)
        except (ValueError, UnicodeDecodeError):
            self._json({"error": "Неверный формат запроса."}, 400)
        except Exception:  # noqa: BLE001
            log.exception("Ошибка веб-запроса")
            self._json({"error": "Внутренняя ошибка."}, 500)

    def _login(self, body: bytes):
        form = parse_qs(body.decode("utf-8", "replace"))
        try:
            sid = self.app.login((form.get("pin") or [""])[0])
        except WebError as e:
            return self._send(e.code, LOGIN.replace("{MSG}", str(e)).encode("utf-8"), "text/html; charset=utf-8")
        if not sid:
            return self._send(401, LOGIN.replace("{MSG}", "Неверный PIN.").encode("utf-8"), "text/html; charset=utf-8")
        self._send(303, b"", "text/plain", [("Location", "/"),
                                            ("Set-Cookie", f"pmsid={sid}; HttpOnly; SameSite=Strict; Path=/")])


LOGIN = """<!doctype html><html lang="ru"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Cloud Port Installer</title>
<style>body{margin:0;font:18px system-ui,sans-serif;background:#14161c;color:#e8eaf0;display:grid;place-items:center;min-height:100vh}
form{background:#1e222b;padding:24px;border-radius:14px;width:min(86vw,320px)}h1{font-size:20px;margin:0 0 6px}
p{color:#9aa3b5;font-size:14px}input,button{width:100%;box-sizing:border-box;font-size:22px;padding:12px;margin-top:10px;border-radius:10px;border:0}
input{background:#0f1116;color:#fff;text-align:center;letter-spacing:8px}button{background:#4f8cff;color:#fff}
.e{color:#ff7b7b;font-size:14px;min-height:18px}</style></head><body>
<form method="post" action="/login"><h1>Cloud Port Installer</h1><p>Введите PIN с экрана консоли</p>
<input name="pin" inputmode="numeric" autocomplete="off" maxlength="8" autofocus><div class="e">{MSG}</div>
<button>Войти</button></form></body></html>"""

PAGE = """<!doctype html><html lang="ru"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Cloud Port Installer</title>
<style>
:root{--bg:#14161c;--card:#1e222b;--fg:#e8eaf0;--dim:#9aa3b5;--acc:#4f8cff;--ok:#5ad18a;--err:#ff7b7b;--line:#2c3140}
@media(prefers-color-scheme:light){:root{--bg:#f3f5f9;--card:#fff;--fg:#1b1f2a;--dim:#5d667a;--line:#dde2ec}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--fg);font:16px system-ui,sans-serif}
main{max-width:720px;margin:0 auto;padding:16px}h1{font-size:22px;margin:8px 0}h2{font-size:17px;margin:0 0 10px}
.card{background:var(--card);border:1px solid var(--line);border-radius:14px;padding:14px;margin:12px 0}
.row{display:flex;gap:8px;flex-wrap:wrap;align-items:center}.dim{color:var(--dim);font-size:14px;word-break:break-all}
button{font:inherit;border:0;border-radius:9px;padding:8px 12px;background:var(--acc);color:#fff}
button.g{background:transparent;color:var(--fg);border:1px solid var(--line)}button.d{background:var(--err)}
input,select{width:100%;font:inherit;padding:10px;border-radius:9px;border:1px solid var(--line);background:var(--bg);color:var(--fg);margin:4px 0 10px}
label{font-size:14px;color:var(--dim)}.msg{min-height:20px;font-size:14px}.ok{color:var(--ok)}.err{color:var(--err)}
.t{font-weight:600}.sp{flex:1}
</style></head><body><main>
<h1>Cloud Port Installer <span class="dim" id="ver"></span></h1>
<div class="msg" id="msg"></div>
<div id="list"></div>
<div class="card"><h2 id="ftitle">Добавить облако</h2>
<label>Название (необязательно)</label><input id="fname" maxlength="80" placeholder="Мои порты">
<label>Ссылка на папку или архив</label><input id="furl" placeholder="https://disk.yandex.ru/d/…" autocapitalize="off" autocorrect="off">
<label>Тип облака</label><select id="ftype"></select>
<div class="row"><button id="fsave">Добавить</button><button class="g" id="fcheck">Проверить ссылку</button>
<button class="g" id="fcancel" hidden>Отмена</button></div><div class="msg" id="fmsg"></div></div>
<div class="card"><h2>Обновление программы</h2>
<div class="dim" id="usrc"></div>
<label>Источник (пусто — репозиторий проекта; или «владелец/репозиторий» GitHub, или адрес VERSION.json)</label>
<input id="uurl" placeholder="ai7en/CloudyBackpack-" autocapitalize="off" autocorrect="off">
<div class="row"><button class="g" id="ucheck">Проверить обновление</button><button id="uapply" hidden>Установить</button></div>
<div class="msg" id="umsg"></div></div>
<div class="card"><h2>Подключение по SMB / FTP</h2>
<label>Протокол</label><select id="bproto"><option value="smb">SMB (сетевая папка)</option><option value="ftp">FTP</option></select>
<label>Адрес сервера (IP или имя) и порт, если нестандартный</label>
<div class="row"><input id="bhost" style="flex:3" placeholder="192.168.1.10" autocapitalize="off"><input id="bport" style="flex:1" placeholder="порт"></div>
<label>Логин и пароль (можно пусто — гость/anonymous)</label>
<div class="row"><input id="buser" style="flex:1" autocapitalize="off" autocomplete="off"><input id="bpass" style="flex:1" type="password" autocomplete="new-password"></div>
<label>SMB: шара и папка (games/ports) · FTP: путь (/ports)</label><input id="bpath" autocapitalize="off">
<div class="row"><button class="g" id="bbuild">Подставить в форму добавления</button></div>
<div class="dim">Пароль сохраняется в settings.json открытым текстом (на экране и в журнале скрывается).</div></div>
<div class="card"><h2>Настройки</h2>
<label>Прошивка</label><select id="sfw"></select>
<label>При конфликте имён</label><select id="spol"></select>
<div class="row"><input type="checkbox" id="skeep" style="width:auto;margin:0"><label for="skeep" style="font-size:16px;color:var(--fg)">Хранить скачанные архивы</label></div>
<div class="row" style="margin-top:10px"><button id="ssave">Сохранить настройки</button></div></div>
</main><script>
const $=id=>document.getElementById(id);let S=null,edit=null;
const POL={ask:"Спрашивать",overwrite:"Перезаписывать",skip:"Пропускать",backup:"С резервной копией"};
function say(t,c,el){el=$(el||"msg");el.textContent=t||"";el.className="msg "+(c||"")}
async function api(m,p,b){const r=await fetch(p,{method:m,headers:{"X-Requested-With":"pm","Content-Type":"application/json"},body:b?JSON.stringify(b):undefined});
 if(r.status==401){location.reload();throw 0}const j=await r.json();if(!r.ok)throw new Error(j.error||"Ошибка");return j}
function opt(sel,pairs,val){sel.innerHTML="";for(const[k,v]of pairs){const o=document.createElement("option");o.value=k;o.textContent=v;if(k==val)o.selected=true;sel.appendChild(o)}}
function btn(t,cls,fn){const b=document.createElement("button");b.textContent=t;if(cls)b.className=cls;b.onclick=fn;return b}
function render(){$("ver").textContent="v"+S.version;const L=$("list");L.innerHTML="";
 if(!S.clouds.length){L.innerHTML='<div class="card dim">Облаков пока нет — добавьте первое ниже.</div>'}
 S.clouds.forEach((c,i)=>{const d=document.createElement("div");d.className="card";
  const t=document.createElement("div");t.className="t";t.textContent=c.title;
  const u=document.createElement("div");u.className="dim";u.textContent=(c.cloud=="auto"?"Авто":(S.types.find(x=>x[0]==c.cloud)||[0,c.cloud])[1])+" · "+c.shown;
  const r=document.createElement("div");r.className="row";r.style.marginTop="10px";
  r.append(btn("Проверить","g",()=>check(c,"msg")),btn("Изменить","g",()=>startEdit(i)),btn("↑","g",()=>act("POST","/api/clouds/"+i+"/up")),
   btn("↓","g",()=>act("POST","/api/clouds/"+i+"/down")),Object.assign(document.createElement("span"),{className:"sp"}),
   btn("Удалить","d",()=>{if(confirm("Удалить «"+c.title+"»?"))act("DELETE","/api/clouds/"+i)}));
  d.append(t,u,r);L.appendChild(d)});
 opt($("ftype"),S.types,edit!=null?S.clouds[edit].cloud:"auto");
 opt($("sfw"),S.firmwares,S.settings.firmware);opt($("spol"),S.policies.map(p=>[p,POL[p]||p]),S.settings.conflict_policy);
 $("skeep").checked=S.settings.keep_downloads;$("uurl").value=S.settings.update_url||"";$("usrc").textContent="Источник: "+S.update_source+" · установлена v"+S.version}
async function act(m,p,b){try{S=await api(m,p,b);render();say("Готово","ok")}catch(e){say(e.message,"err")}}
function startEdit(i){edit=i;const c=S.clouds[i];$("ftitle").textContent="Изменить облако";$("fname").value=c.name;$("furl").value=c.url;
 $("fsave").textContent="Сохранить";$("fcancel").hidden=false;render();$("fname").scrollIntoView({behavior:"smooth"})}
function reset(){edit=null;$("ftitle").textContent="Добавить облако";$("fname").value="";$("furl").value="";$("fsave").textContent="Добавить";$("fcancel").hidden=true;render()}
$("fcancel").onclick=reset;
$("fsave").onclick=async()=>{const b={name:$("fname").value,url:$("furl").value,cloud:$("ftype").value};
 try{S=await api(edit==null?"POST":"PUT",edit==null?"/api/clouds":"/api/clouds/"+edit,b);say("Сохранено","ok","fmsg");reset()}catch(e){say(e.message,"err","fmsg")}};
async function check(c,el){say("Проверяю ссылку…","",el);try{const r=await api("POST","/api/check",c);
 say(r.ok?"Облако: "+r.provider+" · папок: "+r.folders+" · архивов: "+r.archives+(r.examples.length?" ("+r.examples.join(", ")+")":""):r.error,r.ok?"ok":"err",el)}catch(e){say(e.message,"err",el)}}
$("fcheck").onclick=()=>check({name:$("fname").value,url:$("furl").value,cloud:$("ftype").value},"fmsg");
$("ssave").onclick=()=>act("PUT","/api/settings",{firmware:$("sfw").value,conflict_policy:$("spol").value,keep_downloads:$("skeep").checked});
$("bbuild").onclick=()=>{const pr=$("bproto").value,h=$("bhost").value.trim(),u=$("buser").value,pw=$("bpass").value;
 let path=$("bpath").value.trim().replace(/^[/]+/,"").split("/").map(encodeURIComponent).join("/");
 if(!h){say("Укажите адрес сервера","err");return}
 if(pr=="smb"&&!path){say("Для SMB укажите шару (например games/ports)","err");return}
 const cred=u?encodeURIComponent(u)+(pw?":"+encodeURIComponent(pw):"")+"@":"";
 $("furl").value=pr+"://"+cred+h+($("bport").value.trim()?":"+$("bport").value.trim():"")+"/"+path;
 $("ftype").value=pr;if(!$("fname").value)$("fname").value=pr.toUpperCase()+" "+h;$("furl").scrollIntoView({behavior:"smooth"});say("Ссылка подставлена — нажмите «Добавить» или «Проверить ссылку»","ok","fmsg")};
$("ucheck").onclick=async()=>{say("Проверяю…","","umsg");$("uapply").hidden=true;
 try{await api("PUT","/api/settings",{update_url:$("uurl").value});const r=await api("POST","/api/update",{});
  if(!r.ok){say(r.error,"err","umsg");return}
  if(r.newer){say("Доступна v"+r.latest+" (сейчас v"+r.current+"). "+(r.notes||""),"ok","umsg");$("uapply").hidden=false}
  else say("Установлена последняя версия (v"+r.current+").","ok","umsg")}catch(e){say(e.message,"err","umsg")}};
$("uapply").onclick=async()=>{say("Скачиваю и устанавливаю…","","umsg");$("uapply").hidden=true;
 try{const r=await api("POST","/api/update",{apply:true});
  say(r.ok?(r.applied?"Обновлено файлов: "+r.files+". Перезапустите приложение на консоли.":"Обновление не требуется."):r.error,r.ok?"ok":"err","umsg")}catch(e){say(e.message,"err","umsg")}};
api("GET","/api/state").then(s=>{S=s;render()}).catch(e=>say(e.message,"err"));
</script></body></html>"""
