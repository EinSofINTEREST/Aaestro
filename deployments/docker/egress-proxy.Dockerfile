# aaestro/egress-proxy — 에이전트 네트워크 밖으로 나가는 유일한 길 (03 Egress, #293)
#
# **모델 API 키를 비롯한 외부 자격증명은 이 컨테이너만 갖는다.** 에이전트는 신원만 내밀고,
# 프록시가 요청마다 레지스트리 판정을 받아 목적지로 보내거나 막는다. 도구를 실행하지 않는다.
#
# runtime-common 의 같은 휠을 쓴다 — 갈라두면 agentd 와 프록시가 서로 다른 판정 클라이언트를
# 실행하게 된다. 에이전트 몫 (a2a · mcp · 모델 SDK) 은 싣지 않는다 (#433)
ARG BASE_TAG=0.1.0
FROM aaestro/runtime-wheels:${BASE_TAG} AS wheels
FROM aaestro/runtime-common:${BASE_TAG}

USER root
RUN --mount=type=bind,from=wheels,source=/wheels,target=/wheels \
    --mount=type=bind,source=deployments/docker,target=/src/docker \
    pip install "$(ls /wheels/aaestro-*.whl)[egress]" \
    && python /src/docker/prune_image_sources.py egress
USER 1000:1000

# 8080: CONNECT 터널 / 8081: provider 종단
EXPOSE 8080 8081

HEALTHCHECK --interval=10s --timeout=3s --start-period=10s --retries=3 \
    CMD ["python", "-c", "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8081/v1/providers', timeout=3).status == 200 else 1)"]

ENTRYPOINT ["python", "-m", "aaestro.egress"]
