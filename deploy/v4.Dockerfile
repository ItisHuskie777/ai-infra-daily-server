# The two images of version 4, built from the root of the repository:
#
#   docker build -f deploy/v4.Dockerfile --target runtime -t aid-runtime .
#   docker build -f deploy/v4.Dockerfile --target content -t aid-content .
#
# `runtime` runs migrate, serve, deliver, maintain and admin. `content` runs the content
# command and holds the embedding model, about 2 GB; `--build-arg WITH_BROWSER=1` adds
# Chromium for the sources that need a person's cookie. Neither holds tests, scripts or
# a tool that installs packages. Both run as user 10001 with a read-only root
# filesystem, given a writable /tmp.
#
# The version 3 server is built by deploy/Dockerfile.

FROM ghcr.io/astral-sh/uv:0.13.7@sha256:96f40d3904aad8d0bd010539001d36c8e2188b981e1334471a90c4a1d93bb490 AS uv

FROM python:3.14.11-slim-trixie@sha256:6d1ef73b35eb9aa9e2e268517bc82e2e8ec7a74dbac397b46c70b020331084d0 AS base
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PATH="/srv/aid/.venv/bin:$PATH"
WORKDIR /srv/aid
RUN useradd --uid 10001 --no-create-home --home-dir /tmp --shell /usr/sbin/nologin aid

FROM base AS build
COPY --from=uv /uv /usr/local/bin/
ENV UV_LINK_MODE=copy \
    UV_COMPILE_BYTECODE=1 \
    UV_PYTHON_DOWNLOADS=never
COPY pyproject.toml uv.lock ./

# What fastembed and playwright bring and nothing else needs. A unit test compares the
# list with the lock file.
FROM build AS runtime-build
ENV LEFT_OUT="charset-normalizer colorama fastembed filelock flatbuffers fsspec greenlet hf-xet huggingface-hub loguru mmh3 onnxruntime packaging pillow playwright protobuf py-rust-stemmers pyee pyyaml requests tokenizers tqdm urllib3 win32-setctime"
# hadolint ignore=SC2046,SC2086
RUN uv sync --frozen --no-dev --no-install-project \
    $(printf -- '--no-install-package %s ' ${LEFT_OUT})
COPY README.md ./
COPY app app
# hadolint ignore=SC2046,SC2086
RUN uv sync --frozen --no-dev $(printf -- '--no-install-package %s ' ${LEFT_OUT}) \
    && python -m compileall -q app

FROM build AS content-dependencies
RUN uv sync --frozen --no-dev --no-install-project

FROM content-dependencies AS content-build
COPY README.md ./
COPY app app
RUN uv sync --frozen --no-dev && python -m compileall -q app

# Only the modules that load the model, so that other edits keep this layer.
FROM content-dependencies AS model
COPY app/__init__.py app/logging.py app/redaction.py app/settings.py app/vectors.py app/
COPY app/adapters/embeddings.py app/adapters/
ARG EMBEDDING_MODEL=BAAI/bge-m3
ENV FASTEMBED_CACHE_PATH=/opt/models
RUN python -c "import asyncio; from app.adapters.embeddings import FastembedEmbeddings; asyncio.run(FastembedEmbeddings('${EMBEDDING_MODEL}').embed(['warm']))" \
    && chmod -R a+rX /opt/models

FROM base AS content
ARG WITH_BROWSER=0
ARG EMBEDDING_MODEL=BAAI/bge-m3
# The model is in the image, so nothing is fetched when it loads.
ENV EMBEDDING_MODEL=${EMBEDDING_MODEL} \
    FASTEMBED_CACHE_PATH=/opt/models \
    HF_HUB_OFFLINE=1 \
    PLAYWRIGHT_BROWSERS_PATH=/opt/playwright
COPY --from=model /opt/models /opt/models
COPY --from=content-build /srv/aid/.venv .venv
RUN if [ "${WITH_BROWSER}" = 1 ]; then playwright install --with-deps chromium; fi
COPY --from=content-build /srv/aid/pyproject.toml ./
COPY --from=content-build /srv/aid/app app
COPY migrations migrations
COPY templates templates
USER 10001:10001
CMD ["aid", "content", "--once"]

FROM base AS runtime
COPY --from=runtime-build /srv/aid/.venv .venv
COPY --from=runtime-build /srv/aid/pyproject.toml ./
COPY --from=runtime-build /srv/aid/app app
COPY migrations migrations
COPY templates templates
USER 10001:10001
EXPOSE 8000 9090
CMD ["aid", "--help"]
