# syntax=docker/dockerfile:1
# llm-gateway image: non-root, no build tools, pinned base image and dependencies.
ARG PYTHON_IMAGE=python:3.12-slim@sha256:191083cdf6c7bda8c76158983163ead5d5cf7b77cf3033e805bb0f5296f51b4b

FROM ${PYTHON_IMAGE} AS build
ENV PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1
WORKDIR /build
COPY pyproject.toml constraints.txt ./
COPY src ./src
RUN python -m venv /opt/venv \
 && /opt/venv/bin/pip install -c constraints.txt . \
 && /opt/venv/bin/pip check

FROM ${PYTHON_IMAGE}
ENV PATH=/opt/venv/bin:$PATH \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1
RUN groupadd --system --gid 10001 gateway \
 && useradd --system --uid 10001 --gid gateway --no-create-home --shell /usr/sbin/nologin gateway
# Targeted security patch: CVE-2026-124851 (zstd, DSA-6657-1). The pinned base image still ships
# libzstd1 1.5.7+dfsg-1; Debian's fix is only in trixie-security. Upgrades this one package to
# exactly the fixed version (no other package changes) and removes the APT lists in the same
# layer. The build now needs the Debian archive, and fails loudly if that exact version leaves
# it. REMOVE this step when the base-image digest above ships libzstd1 >= 1.5.7+dfsg-1+deb13u1;
# review it at every base-image bump. (If the base ships a NEWER version, apt refuses the
# downgrade and the build fails; if it ships exactly this version, the step is a silent no-op.)
# See docs/ci.md.
RUN apt-get update \
 && apt-get install -y --no-install-recommends --only-upgrade libzstd1=1.5.7+dfsg-1+deb13u1 \
 && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY --from=build /opt/venv /opt/venv
COPY alembic.ini ./
COPY migrations ./migrations
COPY config ./config
USER 10001:10001
EXPOSE 8080
CMD ["python", "-m", "llm_gateway"]
