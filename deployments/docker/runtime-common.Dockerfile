# aaestro/runtime-common — 모든 역할 이미지 (agent-base · egress-proxy · memory-service) 의 출발점 (#433)
#
# 공통 런타임 (pyproject 의 공통 dependencies + 프레임워크 휠) 만 담는다. 역할 이미지는 이 위에서
# **같은 휠** 로 자기 extras 만 더한다 — 휠을 따로 구우면 agentd · 프록시 · Memory Service 가 서로 다른
# 판정 클라이언트를 실행하게 된다.
# 휠은 이 스테이지 (`--target wheels`, aaestro/runtime-wheels) 에만 있다 — 역할 이미지가 BuildKit 마운트로
# 읽어 설치하므로 최종 이미지의 어느 레이어에도 휠 zip 이 남지 않는다 (zipimport 로 우회되지 않게, #434)
FROM python:3.12-slim AS wheels

ENV PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /build

COPY pyproject.toml README.md ./
COPY src/ ./src/
# 공통 의존성만 /install 에 둔다 — aaestro 자체 (패키지 · dist-info · 콘솔 스크립트) 는 역할 이미지가
# allowlist 로 잘라 설치한다 (image-sources.toml)
RUN pip wheel --no-deps --wheel-dir /wheels . \
    && pip install --prefix=/install /wheels/aaestro-*.whl \
    && rm -rf /install/lib/python3*/site-packages/aaestro /install/lib/python3*/site-packages/aaestro-*.dist-info /install/bin/aaestro \
    && ! find /install -path '*/site-packages/aaestro*' -print -quit | grep -q .

FROM python:3.12-slim

# uid/gid 를 고정한다 — 볼륨 소유권이 호스트와 예측 가능하게 맞물려야 한다
RUN groupadd --gid 1000 agent \
    && useradd --uid 1000 --gid 1000 --create-home --shell /usr/sbin/nologin agent

COPY --from=wheels /install /usr/local

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

# read-only rootfs 전제 — 어느 역할이든 /tmp 는 쓸 수 있어야 한다 (런타임이 tmpfs 로 덮을 수 있다)
VOLUME ["/tmp"]

USER 1000:1000
