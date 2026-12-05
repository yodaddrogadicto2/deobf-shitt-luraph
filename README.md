# deobf-api

Dos deobfuscadores unidos en un solo servicio con API HTTP, oculto tras una ruta secreta.

| Motor | Origen | Cubre |
|---|---|---|
| `caomod` | caomod2077/Deobfuscator-Luraph-V15 (MIT) | Luraph v14.7 · v14.8 · v14.9 · v15 |
| `lc` | larpcorrupt/luraph-v15-v14.x-deobfuscator | Luraph v14.7–14.9 (motores propios), v15, IronBrew 1, traza genérica |

`engine=auto` detecta la versión y prueba en este orden:

- **Luraph v14.x** → caomod → lc v14 → lc
- **Luraph v15** → caomod → lc
- **Otro (IronBrew, desconocido)** → lc

Devuelve el primer resultado que ya no sea la VM de Luraph. **La traza de comportamiento nunca se usa en `auto`**: solo se entrega con `engine=trace`. Si ningún motor logra devirtualizar, la respuesta es `success: false`.

Probado (Linux, Luau 0.739 parcheado):

| Muestra | Resultado | Tiempo |
|---|---|---|
| v14.7 | caomod ✔ (lc ✔) | ~30 s |
| v14.8 | caomod ✔ (lc ✘) | ~54 s |
| v14.9 | caomod ✔ (lc ✘) | ~35 s |
| v15 (JumpForAnimals, 500 KB) | caomod ✔ devirtualizado, 7,200 líneas | ~59 s |
| IronBrew 1 | lc ✔ devirtualizado | ~3 s |

## Desplegar en Railway

1. Sube esta carpeta a un repo **privado** de GitHub.
2. En Railway: **New Project → Deploy from GitHub repo**. Detecta el `Dockerfile` solo; el primer build tarda unos 5 min porque compila Luau.
3. La ruta secreta y la clave ya vienen fijas en `server/app.py`, así que no hace falta configurar nada:
   - Ruta: `SYEmKMBaglWNrTfx`
   - Clave (header `X-API-Key`): `PENEDEOBFLURAPHGG9377JXVJSkdgk`
   - Si defines las variables `SECRET_PATH` o `API_KEYS` en Railway, reemplazan esos valores. **Mantén el repo privado:** la clave está en el código.
   - Variables opcionales: `WORKERS` (por defecto, los núcleos de CPU), `JOB_TIMEOUT` (600), `MAX_SCRIPT_MB` (8), `MAX_QUEUE` (50), `WAIT_MAX` (100).
4. **Settings → Networking → Generate Domain**.
5. La documentación queda en `https://TU-DOMINIO.up.railway.app/SYEmKMBaglWNrTfx/docs` y la API en `https://TU-DOMINIO.up.railway.app/SYEmKMBaglWNrTfx/api/deobfuscate`. Cualquier otra ruta responde 404 vacío y `robots.txt` bloquea a los buscadores.

Para generar valores aleatorios: `python3 -c "import secrets;print(secrets.token_urlsafe(16))"`

## RAM y scripts grandes

Medido con el motor caomod (pico de RAM de todo el proceso):

| Script | RAM | Tiempo (2 vCPU) |
|---|---|---|
| 148 KB (v14.9) | 206 MB | 40 s |
| 500 KB (v15) | 494 MB | 58 s |
| 1.07 MB (v15) | 835 MB | 156 s |
| 1.62 MB (v15) | 1.3 GB | 309 s |

La regla es ~120 MB + 0.75 MB por KB. Casi todo es el reconstructor de código (Python); la traza sola usa unas 3 veces menos.

- El servidor lee la RAM real del contenedor (o `MEMORY_MB`) y solo arranca un trabajo si su RAM estimada cabe junto a los que ya corren. Los grandes esperan a correr solos.
- Si un motor se queda sin RAM (el kernel lo mata, `MemoryError`, etc.), el trabajo espera a quedar solo en la máquina y lo reintenta una vez. Si sigue sin caber, falla con `success: false` y un aviso en `warnings` (usa `engine=trace` si quieres la traza, que gasta ~3 veces menos RAM).
- Los subprocesos tienen `oom_score_adj=1000`, así que si falta RAM el kernel mata al motor y no al servidor.
- No se puede reconstruir "por partes": la VM de Luraph se descifra entera en un solo proceso y el reconstructor arma el script como un árbol de funciones anidadas.

Con 512 MB (Railway Free) se reconstruyen completos los scripts de hasta ~320 KB. Los más grandes fallan con aviso; con `engine=trace` sale la traza.

## CPU

Cada trabajo corre como subproceso (Luau + Python/Node) en la máquina donde está el contenedor, y `WORKERS` trabajos van en paralelo. En Railway usa el CPU de Railway; más vCPU en el plan significa más trabajos a la vez.

Para usar el CPU de **otro servidor** (por ejemplo el VPS donde corre tu bot), corre la misma imagen ahí:

```
docker build -t deobf-api .
docker run -d -p 8080:8080 deobf-api
```

El bot llama a `http://localhost:8080/SYEmKMBaglWNrTfx/api/deobfuscate`.

## Vercel y Lovable

- **Vercel** no sirve para el motor. Sus funciones serverless cortan a los 60–300 s, no dejan correr binarios nativos de larga duración como `luau` y no mantienen procesos vivos.
- **Lovable** solo hospeda el frontend y funciones edge de Supabase; no puede correr Luau/Python.

En los dos casos, la web llama a la API de Railway (ejemplos en `/docs`).

## Local sin Docker

Necesitas Python 3.10+, Node 18+, cmake, ninja y g++. Compila Luau con `python3 docker/patch_luau.py` siguiendo los pasos del `Dockerfile`, copia `luau` y `luau-ast` a `engines/caomod/bin/` y `engines/lc/bin/`, y luego:

```
python3 server/app.py
```
