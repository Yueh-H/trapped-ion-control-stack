# syntax=docker/dockerfile:1.7

# Platform-specific manifest digests, verified for linux/amd64 on 2026-08-12.
FROM ghcr.io/astral-sh/uv@sha256:dfd1e6972e100ca2fbf1f391effc3dd4aa57f319bf03c3e321e0a3f3341ed5af AS uv
FROM ubuntu@sha256:019e8eb29a85e74d64925745884f2ec79aa27e3feab36353d24656f4d6b89467

ARG DEBIAN_FRONTEND=noninteractive
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        bash \
        ca-certificates \
        coreutils \
        diffutils \
        findutils \
        git \
        gzip \
        libdbus-1-3 \
        libegl1 \
        libfontconfig1 \
        libfreetype6 \
        libgl1 \
        libglib2.0-0t64 \
        libx11-xcb1 \
        libxcb-cursor0 \
        libxcb-icccm4 \
        libxcb-image0 \
        libxcb-keysyms1 \
        libxcb-randr0 \
        libxcb-render-util0 \
        libxcb-shape0 \
        libxcb-xfixes0 \
        libxcb-xkb1 \
        libxkbcommon0 \
        ripgrep \
        tar \
    && rm -rf /var/lib/apt/lists/*

COPY --from=uv /uv /uvx /usr/local/bin/

ENV LANG=C.UTF-8 \
    LC_ALL=C.UTF-8 \
    TZ=UTC \
    QT_QPA_PLATFORM=offscreen \
    UV_LINK_MODE=copy \
    UV_PYTHON_BIN_DIR=/usr/local/bin \
    UV_PYTHON_INSTALL_DIR=/opt/uv-python \
    UV_PYTHON_PREFERENCE=only-managed

RUN uv python install 3.11.15 3.12.13 3.13.15 3.14.7 \
    && python3.11 --version \
    && python3.12 --version \
    && python3.13 --version \
    && python3.14 --version

RUN groupadd --gid 10001 ci \
    && useradd --uid 10001 --gid 10001 --create-home --shell /bin/bash ci \
    && mkdir -p /work \
    && chown 10001:10001 /work

COPY linux-job.sh /usr/local/bin/tisl-linux-ci-job
COPY snapshot.sh /usr/local/bin/tisl-linux-ci-snapshot
RUN chmod 0755 /usr/local/bin/tisl-linux-ci-job /usr/local/bin/tisl-linux-ci-snapshot

USER 10001:10001
WORKDIR /work
ENTRYPOINT ["/usr/local/bin/tisl-linux-ci-job"]
