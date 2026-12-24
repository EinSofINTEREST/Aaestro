# aaestro/agent-base — 모든 에이전트 이미지의 출발점 (02 Container Standards)
# = aaestro/runtime-common + pyproject extra [agent]
#
# 에이전트별 이미지는 이 base 를 FROM 으로 확장하고 manifest 와 추가 의존성만
# 얹는다. agentd 는 여기에 이미 들어있다.
ARG BASE_TAG=0.1.0
FROM aaestro/runtime-wheels:${BASE_TAG} AS wheels
FROM aaestro/runtime-common:${BASE_TAG}

# 에이전트 몫 (a2a · mcp · 모델 SDK) 만 더한다 — langgraph · docker 같은 control plane 의존은 없다 (#433)
USER root
RUN --mount=type=bind,from=wheels,source=/wheels,target=/wheels \
    --mount=type=bind,source=deployments/docker,target=/src/docker \
    pip install "$(ls /wheels/aaestro-*.whl)[agent]" \
    && python /src/docker/prune_image_sources.py agent

ENV AAESTRO_MANIFEST=/app/manifest.yaml

WORKDIR /app

# read-only rootfs 전제 — 쓰기가 필요한 경로는 runtime-common 의 /tmp 와 여기 둘 뿐이고,
# 런타임이 tmpfs 로 마운트한다 (02 Security 3)
VOLUME ["/workspace"]

# artifact 스코프 볼륨의 고정 마운트 지점 (01 Scoped Resources). 새 named volume 은 이미지의 같은 경로
# 디렉토리 내용과 소유권을 물려받는다 — 여기서 1000 소유로 만들어 두어야 uid 1000 이 쓸 수 있다 (#719)
RUN mkdir -p /artifacts/local /artifacts/group /artifacts/global \
    && chown -R 1000:1000 /artifacts

USER 1000:1000

EXPOSE 8080

# Docker healthcheck 는 /v1/health 를 직접 호출한다 — 무인증인 이유 (02 API Rules 4).
# 이미지에 curl 을 넣지 않기 위해 표준 라이브러리로 확인한다
HEALTHCHECK --interval=10s --timeout=3s --start-period=15s --retries=3 \
    CMD ["python", "-c", "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8080/v1/health', timeout=3).status == 200 else 1)"]

ENTRYPOINT ["python", "-m", "aaestro.agentd"]
