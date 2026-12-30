# Multi-stage build for `paradoc-serve` cloud deployments.
#
# Stage 1: build the frontend SPA bundle.
# Stage 2: solve the `serve` pixi environment from pixi.lock so the runtime
#          deps in this image are 1:1 with the local pixi env (no pip, no
#          PyPI extras, just conda-forge via the lockfile).

ARG PIXI_VERSION=0.68.0

FROM node:20-alpine AS frontend-build
WORKDIR /frontend
COPY src/frontend/package.json src/frontend/package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY src/frontend/ ./
# `build:serve` uses vite.config.serve.ts — split chunks, no singlefile
# inlining. The default `build` (and `build:standalone`) still emit the
# self-contained 6.8 MiB index.html for offline/emailable docs.
RUN npm run build:serve


FROM ghcr.io/prefix-dev/pixi:${PIXI_VERSION} AS runtime
WORKDIR /app

# Solve and materialise the pinned `serve` env first so source-only edits
# don't bust the heavy conda layer cache. The lockfile is the single
# source of truth and every dep resolves from conda-forge, so no sibling
# checkouts or extra apt packages are needed here.
COPY pixi.toml pixi.lock pyproject.toml ./
# The bytecode is compiled here because the server's user can't write it:
# without it every start compiles the packages again.
RUN pixi install --environment serve --locked \
    && .pixi/envs/serve/bin/python -m compileall -q -j 0 .pixi/envs/serve/lib/python3.12/site-packages

# Source last for cache friendliness. PYTHONPATH points at src/ so the
# package is importable without a separate editable install.
COPY src/paradoc /app/src/paradoc
RUN .pixi/envs/serve/bin/python -m compileall -q src/paradoc

# Static SPA bundle from stage 1, served alongside the API by Traefik.
COPY --from=frontend-build /frontend/dist /app/static

# The server's own user. Everything in /app stays root's, so the server can't
# change its code. It writes to /tmp (copies of databases from S3) and, when
# documents are kept in a local folder, to /data/bundle. The chart's
# `podSecurityContext` has the same numbers.
RUN groupadd --gid 10001 paradoc \
    && useradd --uid 10001 --gid 10001 --create-home --shell /usr/sbin/nologin paradoc \
    && install -d -o 10001 -g 10001 /data/bundle

# Build identity. The CI workflow passes --build-arg BUILD_SHA=$GITHUB_SHA
# (and BUILD_TAG / BUILD_TIME) so the running pod can self-report what
# image it is via /api/info — useful for the About panel in the UI and
# when debugging "is my fix actually live yet?".
ARG BUILD_SHA=unknown
ARG BUILD_TAG=unknown
ARG BUILD_TIME=unknown

ENV PATH=/app/.pixi/envs/serve/bin:$PATH \
    CONDA_PREFIX=/app/.pixi/envs/serve \
    PYTHONPATH=/app/src \
    PARADOC_BUNDLE=/data/bundle \
    PARADOC_STATIC_DIR=/app/static \
    PARADOC_HOST=0.0.0.0 \
    PARADOC_PORT=8000 \
    PARADOC_BUILD_SHA=$BUILD_SHA \
    PARADOC_BUILD_TAG=$BUILD_TAG \
    PARADOC_BUILD_TIME=$BUILD_TIME

EXPOSE 8000

# Numeric, so that Kubernetes can check `runAsNonRoot`.
USER 10001:10001

# The environment's python directly, exec'd so that PID 1 gets SIGTERM under
# Kubernetes: `pixi run` stays as its parent. The `serve` environment has no
# activation scripts, only PATH and CONDA_PREFIX. Args are passed through
# the shell so the env-var defaults above can be overridden per-deploy.
ENTRYPOINT ["sh", "-c", "exec python -m paradoc.serve.cli \"$PARADOC_BUNDLE\" --host \"$PARADOC_HOST\" --port \"$PARADOC_PORT\" \"$@\"", "--"]
