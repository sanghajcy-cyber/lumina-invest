# syntax=docker/dockerfile:1
# Lumina 앱 이미지(O1-C). 하나의 Dockerfile, 대상 두 개:
#   runtime(기본, 운영) : docker build --target runtime --build-context wheelhouse=<휠 폴더> ...
#   test(시험 전용)     : docker build --target test    --build-context wheelhouse=<휠 폴더> --build-context wheelhouse_dev=<시험 휠 폴더> ...
# 재현성: 기반 digest 고정, apt 는 snapshot.debian.org 시점 고정(서명 검증 유지), Python 은 해시 lock + 사전 확보 휠만(--no-index, sdist 금지, 해석 금지).
# 절차·갱신: docs/BUILD_AND_RELEASE.md, docs/DEPENDENCY_LOCK.md

ARG PYTHON_BASE=python:3.12.16-slim-trixie@sha256:191083cdf6c7bda8c76158983163ead5d5cf7b77cf3033e805bb0f5296f51b4b
FROM ${PYTHON_BASE} AS base
# 기반 이미지(docker-library python 3.12.16-slim-trixie, 2026-11-24 빌드)의 Debian 스냅숏 시점과 같게 둔다
ARG APT_SNAPSHOT=20261123T000000Z
WORKDIR /app

# System deps (판은 APT_SNAPSHOT 시점으로 고정. 저장소 서명 검증은 그대로, 오래된 Release 허용만 켠다)
RUN printf 'Types: deb\nURIs: https://snapshot.debian.org/archive/debian/%s\nSuites: trixie trixie-updates\nComponents: main\nSigned-By: /usr/share/keyrings/debian-archive-keyring.gpg\nCheck-Valid-Until: no\n\nTypes: deb\nURIs: https://snapshot.debian.org/archive/debian-security/%s\nSuites: trixie-security\nComponents: main\nSigned-By: /usr/share/keyrings/debian-archive-keyring.gpg\nCheck-Valid-Until: no\n' \
        "$APT_SNAPSHOT" "$APT_SNAPSHOT" > /etc/apt/sources.list.d/debian.sources \
    && apt-get update \
    && apt-get install -y --no-install-recommends curl libgomp1 ca-certificates \
    && rm -rf /var/lib/apt/lists/*

# Amazon RDS CA bundle: 저장소에 고정한 사본(공식 출처·SHA256·유효기간은 docs/BUILD_AND_RELEASE.md). 원격 다운로드하지 않는다
COPY docker/certs/rds-global-bundle.crt /usr/local/share/ca-certificates/rds-global-bundle.crt
RUN echo "90a6f1a7978a1b1b096dca6c57511ca48d3b8cf052f8e704baf358f34ea2f21b  /usr/local/share/ca-certificates/rds-global-bundle.crt" | sha256sum -c - \
    && update-ca-certificates

# Python deps (운영 lock 만. 해시 필수, 사전 확보 휠만, 의존성 해석 금지)
COPY requirements.txt requirements.lock ./
RUN --mount=type=bind,from=wheelhouse,target=/wheels \
    pip install --no-cache-dir --disable-pip-version-check --no-index --find-links /wheels \
        --require-hashes --no-deps --only-binary=:all: -r requirements.lock \
    && pip check

# ── 시험 전용(운영 이미지에 포함되지 않음) ─────────────────────────────
FROM base AS test
COPY requirements-dev.lock ./
RUN --mount=type=bind,from=wheelhouse_dev,target=/wheels \
    pip install --no-cache-dir --disable-pip-version-check --no-index --find-links /wheels \
        --require-hashes --no-deps --only-binary=:all: -r requirements-dev.lock \
    && pip check
COPY app/ ./app/
COPY public/ ./public/
COPY prompts/ ./prompts/
COPY alembic/ ./alembic/
COPY alembic.ini pytest.ini ./
COPY tests/ ./tests/
COPY scripts/ ./scripts/
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
CMD ["python", "-m", "pytest", "-p", "no:cacheprovider"]

# ── 운영(기본 대상) ───────────────────────────────────────────────
FROM base AS runtime
COPY app/ ./app/
COPY public/ ./public/
COPY prompts/ ./prompts/
COPY alembic/ ./alembic/
COPY alembic.ini ./alembic.ini

# Data directory (CSV files mounted at runtime)
RUN mkdir -p data && chmod -R 777 data

ARG GIT_COMMIT=unknown
LABEL org.opencontainers.image.revision="${GIT_COMMIT}" \
      org.opencontainers.image.source="lumina-invest (git archive)" \
      lumina.base.ref="python:3.12.16-slim-trixie@sha256:191083cdf6c7bda8c76158983163ead5d5cf7b77cf3033e805bb0f5296f51b4b" \
      lumina.apt.snapshot="20261123T000000Z" \
      lumina.lock.file="requirements.lock"

EXPOSE 8000

ENV PYTHONUNBUFFERED=1

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
