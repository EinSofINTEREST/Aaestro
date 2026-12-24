# aaestro/channel-gateway — 외부 메신저 대화를 run 제출 · direct invoke 로 잇는 경계 프로세스 (#366)
#
# **플랫폼 토큰 (Slack · Telegram) 은 이 컨테이너만 갖는다.** control plane 에는 채널 범위 토큰으로
# 세 라우트 (배포 목록 · run 제출 · direct invoke) 만 닿는다. 에이전트 몫 (a2a · mcp · 모델 SDK) 과
# control plane 몫 (langgraph · docker) 은 싣지 않는다 — runtime-common 의 같은 휠에 extra 만 더한다
ARG BASE_TAG=0.1.0
FROM aaestro/runtime-wheels:${BASE_TAG} AS wheels
FROM aaestro/runtime-common:${BASE_TAG}

USER root
RUN --mount=type=bind,from=wheels,source=/wheels,target=/wheels \
    --mount=type=bind,source=deployments/docker,target=/src/docker \
    pip install "$(ls /wheels/aaestro-*.whl)[channels]" \
    && python /src/docker/prune_image_sources.py channels

# 받은 메시지 기록 (sqlite) 의 자리 — named volume 은 마운트 지점의 소유권을 물려받으므로
# 이미지 안에 uid 1000 소유로 만들어 둔다. 재시작을 넘기려면 운영자가 볼륨을 마운트한다
RUN install -d -o 1000 -g 1000 /var/lib/aaestro

# 채널 선언 (channels/<name>.yaml) 을 읽는다 — 읽기만 하므로 read-only 로 마운트한다
ENV AAESTRO_REPO_ROOT=/repo \
    AAESTRO_CHANNEL_STORE=/var/lib/aaestro/channels.db

USER 1000:1000

# HTTP 서버는 metrics 뿐이다 — liveness 만 본다 (플랫폼 · control plane 도달은 보지 않는다)
EXPOSE 9090

HEALTHCHECK --interval=10s --timeout=3s --start-period=10s --retries=3 \
    CMD ["python", "-c", "import os,urllib.request,sys; port=os.environ.get('AAESTRO_METRICS_PORT', '9090'); sys.exit(0 if urllib.request.urlopen(f'http://127.0.0.1:{port}/metrics', timeout=3).status == 200 else 1)"]

ENTRYPOINT ["python", "-m", "aaestro.channels"]
