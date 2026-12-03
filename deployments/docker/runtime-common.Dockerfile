# aaestro/runtime-common — 모든 역할 이미지 (agent-base · egress-proxy · memory-service) 의 출발점 (#433)
#
# 공통 런타임 (pyproject 의 공통 dependencies + 프레임워크 휠) 만 담는다. 역할 이미지는 이 위에서
# **같은 휠** 로 자기 extras 만 더한다 — 휠을 따로 구우면 agentd · 프록시 · Memory Service 가 서로 다른
# 판정 클라이언트를 실행하게 된다.
FROM python:3.12-slim AS builder

ENV PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /build

COPY pyproject.toml README.md ./
COPY src/ ./src/
RUN pip wheel --no-deps --wheel-dir /wheels . \
    && pip install --prefix=/install /wheels/aaestro-*.whl

FROM python:3.12-slim

# uid/gid 를 고정한다 — 볼륨 소유권이 호스트와 예측 가능하게 맞물려야 한다
RUN groupadd --gid 1000 agent \
    && useradd --uid 1000 --gid 1000 --create-home --shell /usr/sbin/nologin agent

COPY --from=builder /install /usr/local
# 역할 이미지가 `pip install "<휠>[extra]"` 로 같은 휠의 extras 를 더한다
COPY --from=builder /wheels /wheels

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

# read-only rootfs 전제 — 어느 역할이든 /tmp 는 쓸 수 있어야 한다 (런타임이 tmpfs 로 덮을 수 있다)
VOLUME ["/tmp"]

USER 1000:1000
