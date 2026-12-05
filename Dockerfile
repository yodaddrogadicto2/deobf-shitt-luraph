# ---------- 1) Compila Luau (luau + luau-ast) para Linux, con el parche de vectores ----------
FROM debian:bookworm-slim AS luau
ARG LUAU_TAG=0.739
RUN apt-get update && apt-get install -y --no-install-recommends \
        git ca-certificates cmake ninja-build g++ python3 \
    && rm -rf /var/lib/apt/lists/*
RUN git clone -q --depth 1 --branch ${LUAU_TAG} https://github.com/luau-lang/luau.git /luau
COPY docker/patch_luau.py /patch_luau.py
RUN python3 /patch_luau.py /luau \
 && cmake -S /luau -B /luau/b -G Ninja -DCMAKE_BUILD_TYPE=Release -DLUAU_BUILD_TESTS=OFF \
        "-DCMAKE_CXX_FLAGS_RELEASE=-O2 -DNDEBUG" "-DCMAKE_C_FLAGS_RELEASE=-O2 -DNDEBUG" \
        -DCMAKE_EXE_LINKER_FLAGS=-static \
 && cmake --build /luau/b --target Luau.Repl.CLI Luau.Ast.CLI --parallel \
 && strip /luau/b/luau /luau/b/luau-ast

# ---------- 2) Imagen final: Python + Node + los dos motores + la API ----------
FROM python:3.12-slim-bookworm
RUN apt-get update && apt-get install -y --no-install-recommends nodejs \
    && rm -rf /var/lib/apt/lists/* \
    && useradd -m -u 10001 deob
WORKDIR /app
COPY engines /app/engines
COPY server /app/server
COPY --from=luau /luau/b/luau /luau/b/luau-ast /app/engines/caomod/bin/
COPY --from=luau /luau/b/luau /luau/b/luau-ast /app/engines/lc/bin/
RUN chown -R deob:deob /app
USER deob
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 PORT=8080
EXPOSE 8080
CMD ["python3", "/app/server/app.py"]
