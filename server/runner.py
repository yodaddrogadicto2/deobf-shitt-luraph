"""
Motor unificado: elige y ejecuta los dos motores de deobfuscación.

  caomod -> engines/caomod  (Node + Python): Luraph v14.x y v15
  lc     -> engines/lc      (Python): Luraph v14.7/14.8/14.9 dedicados,
                             v15, IronBrew 1 y traza genérica

Estrategia "auto": según la versión detectada prueba los motores en orden y
devuelve el primer resultado válido. Si ninguno da código, devuelve la traza
de comportamiento (si alguno la produjo).

Memoria: un trabajo usa ~120 MB + 0.75 MB por KB de script (medido: 148 KB ->
206 MB, 500 KB -> 494 MB, 1 MB -> 835 MB, 1.6 MB -> 1.3 GB; la mayor parte es
el reconstructor en Python). Si un paso se queda sin RAM se reintenta una vez
solo en la máquina (sin otros trabajos) y, si aun así no cabe, se pasa a la
traza, que usa ~3 veces menos memoria.
"""
import contextlib
import os
import re
import shutil
import signal
import subprocess
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ENGINES = os.path.join(ROOT, "engines")
CAOMOD = os.path.join(ENGINES, "caomod")
LC = os.path.join(ENGINES, "lc")

PYTHON = os.environ.get("PYTHON_BIN", "python3")
NODE = os.environ.get("NODE_BIN", "node")

HEADER = re.compile(r"Luraph Obfuscator v(\d+)(?:\.(\d+))?")
SCRIPT_ERROR = re.compile(r"run status: script error: ([^\n]+)")
OOM_TEXT = ("MemoryError", "heap out of memory", "not enough memory", "Cannot allocate memory",
            "std::bad_alloc", "out of memory",
            "can't start new thread")   # el reconstructor abre un hilo con 256 MB de pila
OOM_MARK = "[!] sin memoria (OOM)"


# --- memoria ----------------------------------------------------------------

def memory_limit_mb():
    """RAM disponible para el contenedor: MEMORY_MB, límite del cgroup o la RAM total."""
    env = os.environ.get("MEMORY_MB")
    if env and env.isdigit():
        return int(env)
    for path in ("/sys/fs/cgroup/memory.max", "/sys/fs/cgroup/memory/memory.limit_in_bytes"):
        try:
            with open(path) as f:
                v = f.read().strip()
            if v.isdigit() and int(v) < 1 << 50:
                return int(v) // 1048576
        except OSError:
            pass
    try:
        with open("/proc/meminfo") as f:
            for line in f:
                if line.startswith("MemTotal:"):
                    return int(line.split()[1]) // 1024
    except OSError:
        pass
    return 1024


def estimate_mb(nbytes):
    return int(120 + 0.75 * nbytes / 1024)


def _oom_kills():
    """Contador de procesos matados por falta de memoria en el cgroup (None si no se puede leer)."""
    for path in ("/sys/fs/cgroup/memory.events", "/sys/fs/cgroup/memory/memory.oom_control"):
        try:
            with open(path) as f:
                for line in f:
                    k, _, v = line.partition(" ")
                    if k == "oom_kill":
                        return int(v)
        except (OSError, ValueError):
            pass
    return None


def _oom_first():
    """En los subprocesos: si el kernel tiene que matar algo por falta de RAM, que sea el
    motor y no el servidor."""
    try:
        with open("/proc/self/oom_score_adj", "w") as f:
            f.write("1000")
    except OSError:
        pass


# --- detección y plan ---------------------------------------------------------

def detect(source):
    """(kind, version): kind = luraph14 | luraph15 | other."""
    m = HEADER.search(source[:4096])
    if m:
        major = m.group(1)
        ver = major + ("." + m.group(2) if m.group(2) else "")
        if major == "14":
            return "luraph14", ver
        if major == "15":
            return "luraph15", ver
        return "other", "luraph " + ver
    head = source.lstrip()[:20000]
    if head.startswith("local init = (function(...") and "return({" in head:
        return "luraph14", "14.x"
    if head.startswith("return({") and "bit32" in source[:100000]:
        return "luraph14", "14.x"
    if head.startswith("return setmetatable({") and (
            re.search(r"\[\d+\]=(bit32|buffer|string|table|math)\.\w+", head) or "LPH" in source[:200000]):
        return "luraph15", "15.x"
    return "other", None


def plan(kind, version, engine="auto"):
    """Lista de pasos (nombre, función, es_traza) a intentar en orden."""
    lc14 = version if version in ("14.7", "14.8", "14.9") else None
    steps = {
        "caomod": ("caomod", lambda w, i, t: run_caomod(w, i, t), False),
        "caomod_trace": ("caomod-trace", lambda w, i, t: run_caomod(w, i, t, trace=True), True),
        "lc14": ("lc-v14", lambda w, i, t: run_lc14(w, i, t, lc14), False),
        "lc14_trace": ("lc-v14-trace", lambda w, i, t: run_lc14(w, i, t, lc14, trace=True), True),
        "lc": ("lc", lambda w, i, t: run_lc(w, i, t), False),
        "lc_trace": ("lc-trace", lambda w, i, t: run_lc(w, i, t, trace=True), True),
    }
    # La traza solo se entrega si se pide explícitamente con engine=trace.
    if engine == "caomod":
        order = ["caomod"]
    elif engine == "lc":
        order = ["lc14"] if kind == "luraph14" and lc14 else ["lc"]
    elif engine == "trace":
        order = ["caomod_trace", "lc_trace"] if kind != "other" else ["lc_trace"]
    elif kind == "luraph14":
        order = ["caomod"] + (["lc14"] if lc14 else []) + ["lc"]
    elif kind == "luraph15":
        order = ["caomod", "lc"]
    else:
        order = ["lc"]
    return [steps[k] for k in order]


# --- ejecución ----------------------------------------------------------------

def _run(cmd, cwd, timeout, env=None):
    """Ejecuta en su propio grupo de procesos; lo mata entero si se pasa de tiempo.
    Marca el log con OOM_MARK si el kernel mató algo por falta de memoria."""
    e = dict(os.environ)
    e.update(env or {})
    e["PYTHONDONTWRITEBYTECODE"] = "1"
    before = _oom_kills()
    p = subprocess.Popen(cmd, cwd=cwd, env=e, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                         start_new_session=True, preexec_fn=_oom_first)
    timed_out = False
    try:
        out, _ = p.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
        try:
            os.killpg(p.pid, signal.SIGKILL)
        except OSError:
            pass
        out, _ = p.communicate()
    log = out.decode("utf-8", "replace")
    after = _oom_kills()
    if timed_out:
        log += "\n[!] timeout (%ss)" % int(timeout)
    if (before is not None and after is not None and after > before) or any(s in log for s in OOM_TEXT) \
            or (before is None and not timed_out and p.returncode in (-9, 137)):
        log += "\n" + OOM_MARK
    return p.returncode, log


def _read(path):
    if not os.path.exists(path):
        return ""
    with open(path, "rb") as f:
        data = f.read()
    for enc in ("utf-8", "latin-1"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            pass
    return data.decode("latin-1", "replace")


def run_caomod(work, inp, timeout, trace=False):
    out = os.path.join(work, "caomod_trace.lua" if trace else "caomod_out.lua")
    cmd = [NODE, os.path.join(CAOMOD, "deob.js"), inp, "-o", out, "--timeout", str(min(int(timeout), 300))]
    if trace:
        cmd.append("--no-devirt")
    code, log = _run(cmd, CAOMOD, timeout)
    return _read(out), log, ("trace" if trace else _kind_from_log(log))


def run_lc14(work, inp, timeout, version, trace=False):
    if not version:
        return "", "[!] versión v14 desconocida (sin header): lc necesita 14.7/14.8/14.9", None
    out = os.path.join(work, "lc14_trace.lua" if trace else "lc14_out.lua")
    cmd = [PYTHON, "-I", os.path.join(LC, "cli.py"), inp, "-o", out, "--engine", version,
           "--timeout", str(min(int(timeout), 300))]
    if trace:
        cmd.append("--no-devirt")
    code, log = _run(cmd, LC, timeout)
    return _read(out), log, ("trace" if trace else _kind_from_log(log))


def run_lc(work, inp, timeout, trace=False):
    cmd = [PYTHON, "-I", os.path.join(LC, "deob.py"), inp]
    if trace:
        cmd.append("--no-devirt")
    out = os.path.join(os.path.dirname(inp), "output", os.path.basename(inp))
    if os.path.exists(out):
        os.remove(out)
    code, log = _run(cmd, LC, timeout)
    return _read(out), log, ("trace" if trace else _kind_from_log(log))


def _kind_from_log(log):
    low = log.lower()
    if "payload-attributed recovery" in low:
        return "recovered"      # caomod v14: el payload sacado de la traza, ya sin la VM
    if "re-tracing without devirtualization" in low or "behaviour trace" in low \
            or "falling back to the trace" in low or "writing the behaviour trace instead" in low:
        return "trace"
    return "devirtualized"


def looks_valid(text):
    """Descarta salidas vacías o que siguen siendo la VM de Luraph."""
    t = text.strip()
    if not t:
        return False
    body = "\n".join(l for l in t.splitlines() if not l.lstrip().startswith("--")).strip()
    if not body:
        return False
    if body.startswith("return({") or body.startswith("return setmetatable({"):
        return False
    if "This file was protected using Luraph" in t[:300]:
        return False
    return True


def script_error(attempts):
    """Último error que lanzó el script mismo al correr (no un fallo del motor)."""
    for a in reversed(attempts):
        found = SCRIPT_ERROR.findall(a.get("log", ""))
        if found:
            return found[-1].strip()
    return None


# --- punto de entrada -----------------------------------------------------------

def deobfuscate(source, engine="auto", timeout=600, log_limit=6000, exclusive=None):
    """`source`: bytes del script tal cual (sin recodificar: los obfuscadores
    guardan datos binarios en strings). `timeout` es el total de los intentos.
    `exclusive`: context manager que espera a que este trabajo sea el único en
    la máquina; se usa para reintentar un paso que se quedó sin memoria."""
    t0 = time.time()
    if isinstance(source, str):
        source = source.encode("utf-8")
    kind, version = detect(source.decode("latin-1"))
    work = tempfile.mkdtemp(prefix="deob-")
    inp = os.path.join(work, "input.lua")
    with open(inp, "wb") as f:
        f.write(source)
    attempts = []
    fallback = None
    oom_full = False            # un paso completo ya se quedó sin RAM estando solo
    try:
        for name, fn, is_trace in plan(kind, version, engine):
            if fallback and is_trace:
                continue        # ya hay una traza: no hace falta otra
            if oom_full and not is_trace:
                attempts.append({"engine": name, "ok": False, "skipped": "sin RAM suficiente para reconstruir"})
                continue
            tries = 0
            while True:
                left = timeout - (time.time() - t0)
                if left < 15:
                    attempts.append({"engine": name, "ok": False, "error": "sin tiempo restante"})
                    break
                s = time.time()
                ctx = exclusive() if (tries and exclusive) else contextlib.nullcontext()
                with ctx:
                    try:
                        text, log, how = fn(work, inp, timeout - (time.time() - t0))
                    except Exception as exc:  # noqa: BLE001
                        text, log, how = "", "%s: %s" % (type(exc).__name__, exc), None
                oom = OOM_MARK in log
                ok = looks_valid(text) and not oom
                if ok and how == "trace" and engine != "trace":
                    ok = False      # el motor cayó a la traza por su cuenta: solo se entrega si se pidió engine=trace
                attempts.append({"engine": name, "ok": ok, "kind": how, "oom": oom, "alone": bool(tries),
                                 "seconds": round(time.time() - s, 1), "log": log[-log_limit:]})
                if oom and not tries and exclusive:
                    tries += 1          # reintento solo en la máquina, aunque haya que esperar
                    continue
                if oom and not is_trace:
                    oom_full = True
                break
            last = attempts[-1]
            if last.get("ok") and last.get("kind") != "trace":
                return _result(True, text, name, how, kind, version, attempts, t0, len(source))
            if last.get("ok") and fallback is None:
                fallback = (text, name, how)
        if fallback:
            return _result(True, fallback[0], fallback[1], fallback[2], kind, version, attempts, t0, len(source))
        return _result(False, "", None, None, kind, version, attempts, t0, len(source))
    finally:
        shutil.rmtree(work, ignore_errors=True)


def _result(ok, text, engine, how, kind, version, attempts, t0, nbytes):
    err = script_error(attempts)
    res = {
        "success": ok,
        "output": text,
        "engine": engine,
        "result_kind": how,          # devirtualized | recovered | trace
        "detected": {"kind": kind, "version": version},
        "script_error": err,         # error que lanzó el script al correr (si hubo)
        "seconds": round(time.time() - t0, 1),
        "memory_estimate_mb": estimate_mb(nbytes),
        "attempts": attempts,
    }
    warnings = []
    if any(a.get("oom") for a in attempts) and (not ok or how == "trace"):
        warnings.append("No alcanzó la RAM para reconstruir el código (se estiman ~%d MB para este "
                        "script); usa una máquina con más memoria para el resultado completo."
                        % estimate_mb(nbytes))
    if how == "trace":
        warnings.append("Es solo la traza de comportamiento: muestra lo que el script hizo en esta "
                        "ejecución, no su código completo.")
        if err:
            warnings.append("El script se detuvo con un error (%s). Si la traza solo tiene "
                            "comprobaciones de entorno (AttributeChanged, GetService...), son las de "
                            "Luraph al arrancar, no el script: el script real no llegó a correr." % err)
    elif err and ok:
        warnings.append("El script lanzó un error al correr: %s" % err)
    if not ok and err:
        warnings.append("El script se detuvo con un error: %s" % err)
    res["warnings"] = warnings
    return res
