"""
API HTTP del deobfuscador (solo biblioteca estándar de Python, sin dependencias).

Todo vive bajo una ruta secreta (SECRET_PATH). Cualquier otra ruta responde
404 vacío, así que la web no se ve desde fuera ni la indexan buscadores.

Variables de entorno:
  PORT            puerto (Railway lo pone solo)
  SECRET_PATH     prefijo secreto, p.ej. "k7Qm2xV9" -> https://tu-app/k7Qm2xV9/...
  API_KEYS        claves separadas por coma (header X-API-Key o ?key=)
  WORKERS         trabajos a la vez (por defecto: núcleos de CPU)
  JOB_TIMEOUT     segundos máximos por trabajo (por defecto 600)
  MAX_SCRIPT_MB   tamaño máximo del script (por defecto 8)
  MAX_QUEUE       trabajos en cola como máximo (por defecto 50)
  WAIT_MAX        segundos que espera una petición con wait=true (por defecto 100)
  JOB_TTL         segundos que se guardan los resultados (por defecto 3600)
  MEMORY_MB       RAM de la máquina en MB (por defecto se lee del contenedor)
"""
import contextlib
import hmac
import json
import os
import secrets
import sys
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import runner  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))


def _env_int(name, default):
    try:
        return int(os.environ.get(name, default))
    except ValueError:
        return default


PORT = _env_int("PORT", 8080)
# Valores fijos por defecto (las variables de entorno los reemplazan si se definen).
DEFAULT_SECRET_PATH = "SYEmKMBaglWNrTfx"
DEFAULT_API_KEY = "PENEDEOBFLURAPHGG9377JXVJSkdgk"

SECRET = (os.environ.get("SECRET_PATH") or DEFAULT_SECRET_PATH).strip("/")
KEYS = [k.strip() for k in (os.environ.get("API_KEYS") or DEFAULT_API_KEY).split(",") if k.strip()]
WORKERS = max(1, _env_int("WORKERS", os.cpu_count() or 1))
JOB_TIMEOUT = _env_int("JOB_TIMEOUT", 600)
MAX_BYTES = _env_int("MAX_SCRIPT_MB", 8) * 1024 * 1024
MAX_QUEUE = _env_int("MAX_QUEUE", 50)
WAIT_MAX = _env_int("WAIT_MAX", 100)
JOB_TTL = _env_int("JOB_TTL", 3600)

if not SECRET:
    SECRET = secrets.token_urlsafe(12)
    print("[!] SECRET_PATH no definido; usando uno temporal: /%s (cambia en cada reinicio)" % SECRET, flush=True)
if not KEYS:
    KEYS = [secrets.token_urlsafe(24)]
    print("[!] API_KEYS no definido; clave temporal: %s (cambia en cada reinicio)" % KEYS[0], flush=True)

PREFIX = "/" + SECRET

# ---------------------------------------------------------------------------
# Planificador: cada trabajo lanza el motor como subproceso en esta máquina
# (su CPU y su RAM). Entra un trabajo nuevo solo si hay núcleo libre (WORKERS)
# y si su RAM estimada cabe junto a los que ya corren; un trabajo grande espera
# hasta poder correr solo. Si un paso se queda sin RAM, el trabajo pide la
# máquina para él solo (exclusive) y lo reintenta, aunque tarde más.

MEMORY_MB = runner.memory_limit_mb()
MEM_BUDGET = max(256, int(MEMORY_MB * 0.9) - 100)    # lo que queda para los motores

JOBS = {}
JOBS_LOCK = threading.Lock()
QUEUE = []                      # ids en orden de llegada
COND = threading.Condition()
STATE = {"running": 0, "reserved": 0, "exclusive": 0}


def _can_start(est):
    if STATE["exclusive"] or STATE["running"] >= WORKERS:
        return False
    return STATE["running"] == 0 or STATE["reserved"] + est <= MEM_BUDGET


EXCL = threading.Lock()


@contextlib.contextmanager
def _exclusive():
    """Espera a que este trabajo sea el único corriendo y bloquea la entrada de otros.
    Mientras espera no cuenta como "corriendo", así dos trabajos que lo piden a la
    vez se turnan en lugar de esperarse uno al otro."""
    with COND:
        STATE["running"] -= 1
        STATE["exclusive"] += 1
        COND.notify_all()
    EXCL.acquire()
    try:
        with COND:
            COND.wait_for(lambda: STATE["running"] == 0)
            STATE["running"] += 1
        yield
    finally:
        EXCL.release()
        with COND:
            STATE["exclusive"] -= 1
            COND.notify_all()


def _run_job(job):
    try:
        res = runner.deobfuscate(job.pop("_source"), engine=job["engine"], timeout=JOB_TIMEOUT,
                                 exclusive=_exclusive)
        job["result"] = res
        job["status"] = "done" if res["success"] else "failed"
    except Exception as exc:  # noqa: BLE001
        job["result"] = {"success": False, "error": "%s: %s" % (type(exc).__name__, exc)}
        job["status"] = "failed"
    job["finished"] = time.time()
    with COND:
        STATE["running"] -= 1
        STATE["reserved"] -= job["est"]
        COND.notify_all()
    job["event"].set()


def _dispatcher():
    while True:
        with COND:
            COND.wait_for(lambda: QUEUE and _can_start(JOBS[QUEUE[0]]["est"]))
            job = JOBS[QUEUE.pop(0)]
            STATE["running"] += 1
            STATE["reserved"] += job["est"]
        job["status"] = "running"
        job["started"] = time.time()
        threading.Thread(target=_run_job, args=(job,), daemon=True).start()


def _janitor():
    while True:
        time.sleep(60)
        now = time.time()
        with JOBS_LOCK:
            for k in [k for k, j in JOBS.items() if j.get("finished") and now - j["finished"] > JOB_TTL]:
                del JOBS[k]


def submit(source, engine):
    pending = sum(1 for j in JOBS.values() if j["status"] in ("queued", "running"))
    if pending >= MAX_QUEUE:
        return None
    job_id = uuid.uuid4().hex
    job = {"id": job_id, "status": "queued", "engine": engine, "created": time.time(),
           "_source": source, "event": threading.Event(), "size": len(source),
           "est": runner.estimate_mb(len(source))}
    with COND:
        with JOBS_LOCK:
            JOBS[job_id] = job
        QUEUE.append(job_id)
        COND.notify_all()
    return job


def public(job, with_logs=False):
    out = {"id": job["id"], "status": job["status"], "engine_requested": job["engine"],
           "queued_seconds": round((job.get("started") or time.time()) - job["created"], 1)}
    res = job.get("result")
    if res:
        out.update({k: v for k, v in res.items() if k != "attempts"})
        att = res.get("attempts", [])
        out["attempts"] = att if with_logs else [{k: v for k, v in a.items() if k != "log"} for a in att]
    else:
        ahead = sum(1 for j in JOBS.values() if j["status"] == "queued" and j["created"] < job["created"])
        out["position"] = ahead
        out["memory_estimate_mb"] = job["est"]
        if job["est"] > MEM_BUDGET:
            out["note"] = ("script grande (~%d MB de RAM estimados, la máquina tiene %d MB): corre solo "
                           "y, si no cabe, falla (usa engine=trace para la traza)" % (job["est"], MEMORY_MB))
    return out


# ---------------------------------------------------------------------------

with open(os.path.join(HERE, "docs.html"), encoding="utf-8") as _f:
    DOCS = _f.read()


class Handler(BaseHTTPRequestHandler):
    server_version = "nginx"
    sys_version = ""

    def log_message(self, fmt, *args):
        # sin rutas en los logs (no filtrar la ruta secreta)
        sys.stderr.write("%s %s\n" % (self.command, args[1] if len(args) > 1 else ""))

    # -- utilidades --------------------------------------------------------
    def _send(self, code, body=b"", ctype="application/json; charset=utf-8", extra=None):
        if isinstance(body, (dict, list)):
            body = json.dumps(body, ensure_ascii=False).encode("utf-8")
        elif isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Robots-Tag", "noindex, nofollow, noarchive")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, X-API-Key")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _nothing(self):
        self._send(404, b"", "text/plain")

    def _route(self):
        u = urlparse(self.path)
        if u.path == "/robots.txt":
            self._send(200, "User-agent: *\nDisallow: /\n", "text/plain")
            return None, None
        if u.path != PREFIX and not u.path.startswith(PREFIX + "/"):
            self._nothing()
            return None, None
        return u.path[len(PREFIX):] or "/", parse_qs(u.query, keep_blank_values=True)

    def _authed(self, qs):
        key = self.headers.get("X-API-Key") or (qs.get("key") or [""])[0]
        return any(hmac.compare_digest(key, k) for k in KEYS)

    def _base_url(self):
        proto = self.headers.get("X-Forwarded-Proto", "http")
        host = self.headers.get("X-Forwarded-Host") or self.headers.get("Host", "localhost")
        return "%s://%s%s" % (proto, host, PREFIX)

    # -- métodos -----------------------------------------------------------
    def do_OPTIONS(self):
        path, _ = self._route()
        if path is not None:
            self._send(204)

    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        path, qs = self._route()
        if path is None:
            return
        if path in ("/", "/docs"):
            self._send(200, DOCS.replace("{{BASE}}", self._base_url()), "text/html; charset=utf-8")
            return
        if path == "/health":
            busy = sum(1 for j in JOBS.values() if j["status"] == "running")
            queued = sum(1 for j in JOBS.values() if j["status"] == "queued")
            self._send(200, {"ok": True, "workers": WORKERS, "running": busy, "queued": queued,
                             "cpus": os.cpu_count(), "memory_mb": MEMORY_MB,
                             "memory_reserved_mb": STATE["reserved"],
                             "max_script_kb_full": int((MEM_BUDGET - 120) / 0.75)})
            return
        if not self._authed(qs):
            self._send(401, {"error": "API key inválida o ausente (header X-API-Key o ?key=)"})
            return
        parts = path.strip("/").split("/")
        if len(parts) >= 3 and parts[0] == "api" and parts[1] == "jobs":
            job = JOBS.get(parts[2])
            if not job:
                self._send(404, {"error": "trabajo no encontrado (o expirado)"})
                return
            if len(parts) == 4 and parts[3] == "raw":
                if job["status"] in ("queued", "running"):
                    self._send(202, "-- todavía procesando\n", "text/plain; charset=utf-8")
                else:
                    res = job.get("result") or {}
                    self._send(200 if res.get("success") else 422, res.get("output") or "",
                               "text/plain; charset=utf-8",
                               {"Content-Disposition": 'inline; filename="deobfuscated.lua"'})
                return
            self._send(200, public(job, with_logs="logs" in qs))
            return
        self._send(404, {"error": "ruta no encontrada"})

    def do_POST(self):
        path, qs = self._route()
        if path is None:
            return
        if not self._authed(qs):
            self._send(401, {"error": "API key inválida o ausente (header X-API-Key o ?key=)"})
            return
        if path.rstrip("/") not in ("/api/deobfuscate", "/api/deobf"):
            self._send(404, {"error": "ruta no encontrada"})
            return
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0:
            self._send(400, {"error": "cuerpo vacío: manda el script"})
            return
        if length > MAX_BYTES:
            self._send(413, {"error": "script demasiado grande (máx %d MB)" % (MAX_BYTES // 1048576)})
            return
        raw = self.rfile.read(length)
        ctype = (self.headers.get("Content-Type") or "").lower()
        opts = {k: v[0] for k, v in qs.items()}
        if "application/json" in ctype:
            try:
                data = json.loads(raw.decode("utf-8"))
            except ValueError:
                self._send(400, {"error": "JSON inválido"})
                return
            source = str(data.get("script") or data.get("source") or "").encode("utf-8")
            for k in ("engine", "wait", "format", "logs"):
                if k in data:
                    opts[k] = str(data[k]).lower()
        else:
            source = raw         # bytes tal cual
        if not source.strip():
            self._send(400, {"error": "script vacío"})
            return
        engine = opts.get("engine", "auto")
        if engine not in ("auto", "caomod", "lc", "trace"):
            self._send(400, {"error": "engine debe ser auto, caomod, lc o trace"})
            return
        job = submit(source, engine)
        if job is None:
            self._send(503, {"error": "cola llena, intenta en un momento"}, extra={"Retry-After": "30"})
            return
        wait = opts.get("wait", "true") not in ("false", "0", "no")
        if wait:
            job["event"].wait(WAIT_MAX)
        if opts.get("format") == "raw" and job["status"] in ("done", "failed"):
            res = job.get("result") or {}
            self._send(200 if res.get("success") else 422, res.get("output") or "",
                       "text/plain; charset=utf-8", {"X-Job-Id": job["id"]})
            return
        code = 200 if job["status"] in ("done", "failed") else 202
        body = public(job, with_logs=opts.get("logs") in ("true", "1"))
        if code == 202:
            body["poll"] = "%s/api/jobs/%s" % (self._base_url(), job["id"])
        self._send(code, body)


def main():
    threading.Thread(target=_dispatcher, daemon=True).start()
    threading.Thread(target=_janitor, daemon=True).start()
    srv = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    srv.daemon_threads = True
    print("[+] escuchando en :%d con %d workers (CPU: %s, RAM: %d MB, scripts de hasta ~%d KB "
          "se reconstruyen completos)" % (PORT, WORKERS, os.cpu_count(), MEMORY_MB,
                                          (MEM_BUDGET - 120) / 0.75), flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
