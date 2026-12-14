"""Общий LAN-сервер для party-игр (только stdlib + qrcode).

Запуск:  python server.py [порт]
  ПК (ведущий экран):   http://localhost:<порт>/
  Телефоны (игроки):    http://<LAN-IP>:<порт>/p   (QR: /qr.svg)

Модель: ведущий (host.html на ПК) — единственный, кто держит логику игры.
  Телефон  --POST /act {id, data}-->  сервер  --SSE {"type":"action",id,data}-->  ведущий
  Ведущий  --POST /state {public, private:{id:{...}}}-->  сервер  --SSE {"type":"state",public,me}-->  каждый телефон
SSE ведущего также получает {"type":"connect",id} / {"type":"disconnect",id} и при подключении {"type":"hello",phones:[ids]}.
Новый/переподключившийся телефон сразу получает последнее состояние.
"""
import http.server, json, threading, queue, socket, pathlib, sys, urllib.parse, io, time

PORT = int(sys.argv[1]) if len(sys.argv) > 1 else 8081
WEB = pathlib.Path(sys.argv[2]) if len(sys.argv) > 2 else pathlib.Path(__file__).parent / "web"

lock = threading.Lock()
host_qs = []                 # очереди SSE ведущих
phone_qs = {}                # id -> [queues]
state = {"public": None, "private": {}}


def lan_ip():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("10.255.255.255", 1))
        return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        s.close()


PHONE_URL = f"http://{lan_ip()}:{PORT}/p"


def qr_svg(text):
    import qrcode
    q = qrcode.QRCode(border=2); q.add_data(text); q.make(fit=True)
    m = q.get_matrix(); n = len(m)
    d = "".join(f"M{x} {y}h1v1h-1z" for y, r in enumerate(m) for x, v in enumerate(r) if v)
    return (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {n} {n}" shape-rendering="crispEdges">'
            f'<rect width="{n}" height="{n}" fill="#fff"/><path d="{d}" fill="#111"/></svg>')


def to_host(msg):
    with lock:
        qs = list(host_qs)
    for q in qs:
        q.put(msg)
    return len(qs)


def phone_view(pid):
    return {"type": "state", "public": state["public"], "me": (state["private"] or {}).get(pid)}


TYPES = {".html": "text/html; charset=utf-8", ".js": "text/javascript; charset=utf-8",
         ".css": "text/css; charset=utf-8", ".svg": "image/svg+xml", ".png": "image/png",
         ".json": "application/json; charset=utf-8", ".mp3": "audio/mpeg", ".wav": "audio/wav"}


class H(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def send(self, code, body, ctype="application/json; charset=utf-8"):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def file(self, rel):
        p = (WEB / rel).resolve()
        if WEB.resolve() not in p.parents or not p.is_file():
            return self.send(404, "not found", "text/plain; charset=utf-8")
        self.send(200, p.read_bytes(), TYPES.get(p.suffix, "application/octet-stream"))

    def do_GET(self):
        u = urllib.parse.urlparse(self.path)
        qs = urllib.parse.parse_qs(u.query)
        if u.path in ("/", "/host"):
            return self.file("host.html")
        if u.path in ("/p", "/p/"):
            return self.file("phone.html")
        if u.path == "/ver":
            v = max((p.stat().st_mtime for p in WEB.glob("*.*") if p.is_file()), default=0)
            return self.send(200, json.dumps({"v": int(v)}))
        if u.path == "/time":
            return self.send(200, json.dumps({"t": time.time() * 1000}))
        if u.path == "/info":
            return self.send(200, json.dumps({"phoneUrl": PHONE_URL}))
        if u.path == "/qr.svg":
            return self.send(200, qr_svg(PHONE_URL), "image/svg+xml")
        if u.path == "/events":
            return self.events(qs.get("role", ["phone"])[0], qs.get("id", [""])[0])
        if u.path.startswith("/static/"):
            return self.file(u.path[len("/static/"):])
        self.send(404, "not found", "text/plain; charset=utf-8")

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        try:
            body = json.loads(self.rfile.read(n) or b"{}")
        except ValueError:
            return self.send(400, '{"ok":false}')
        if self.path == "/act":
            pid = str(body.get("id", ""))[:64]
            if not pid:
                return self.send(400, '{"ok":false}')
            got = to_host({"type": "action", "id": pid, "data": body.get("data")})
            return self.send(200 if got else 503, json.dumps({"ok": bool(got)}))
        if self.path == "/state":
            with lock:
                state["public"] = body.get("public")
                state["private"] = body.get("private") or {}
                items = [(pid, list(qs)) for pid, qs in phone_qs.items()]
            for pid, qs in items:
                v = phone_view(pid)
                for q in qs:
                    q.put(v)
            return self.send(200, '{"ok":true}')
        self.send(404, '{"ok":false}')

    def events(self, role, pid):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "keep-alive")
        self.end_headers()
        try:
            self.wfile.write(b"retry: 1000\n\n"); self.wfile.flush()
        except OSError:
            return
        q = queue.Queue()
        with lock:
            if role == "host":
                host_qs.append(q)
                q.put({"type": "hello", "phones": [k for k, v in phone_qs.items() if v]})
            else:
                pid = pid[:64] or "anon"
                first = not phone_qs.get(pid)
                phone_qs.setdefault(pid, []).append(q)
                q.put(phone_view(pid))
        if role != "host" and first:
            to_host({"type": "connect", "id": pid})
        try:
            while True:
                try:
                    msg = q.get(timeout=5)
                    data = "data: " + json.dumps(msg, ensure_ascii=False) + "\n\n"
                except queue.Empty:
                    data = ": ping\n\n"
                self.wfile.write(data.encode("utf-8"))
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            pass
        finally:
            gone = False
            with lock:
                if role == "host":
                    if q in host_qs:
                        host_qs.remove(q)
                else:
                    lst = phone_qs.get(pid, [])
                    if q in lst:
                        lst.remove(q)
                    gone = not lst
            if role != "host" and gone:
                to_host({"type": "disconnect", "id": pid})


if __name__ == "__main__":
    srv = http.server.ThreadingHTTPServer(("0.0.0.0", PORT), H)
    srv.daemon_threads = True
    print(f"Ведущий (ПК):  http://localhost:{PORT}/", flush=True)
    print(f"Телефоны:      {PHONE_URL}", flush=True)
    srv.serve_forever()
