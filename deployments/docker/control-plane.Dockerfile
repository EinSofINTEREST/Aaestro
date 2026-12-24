# aaestro/control-plane — control plane (API · 웹 UI · 오케스트레이터 · runtime) 프로세스 (#1096)
#
# runtime-common 의 같은 휠에 extra `[control]` 만 더한다 (#433). 에이전트 컨테이너를 띄우려면
# Docker 소켓을 마운트해야 한다 — **그 마운트는 호스트 root 와 같은 권한이다** (runbooks/site.md).
# 프로세스는 non-root 로 돌고, 소켓 접근은 운영자가 docker 그룹 gid 를 `group_add` 로 준다.
ARG BASE_TAG=0.1.0
FROM aaestro/runtime-wheels:${BASE_TAG} AS wheels
FROM aaestro/runtime-common:${BASE_TAG}

USER root
# control plane 은 전체 설치 — allowlist 로 자르지 않는다
RUN --mount=type=bind,from=wheels,source=/wheels,target=/wheels \
    pip install "$(ls /wheels/aaestro-*.whl)[control]"

# 저장소 (run · 배포 · 권한 · 재료 · 빌드, sqlite) 의 자리 — named volume 은 마운트 지점의 소유권을
# 물려받으므로 이미지 안에 uid 1000 소유로 만들어 둔다
RUN install -d -o 1000 -g 1000 /var/lib/aaestro

USER 1000:1000

EXPOSE 8700

# 무인증 /v1/health 로 liveness 를 본다 — 포트는 설정 (orchestrator.control_port) 을 따른다
HEALTHCHECK --interval=10s --timeout=3s --start-period=20s --retries=3 \
    CMD ["python", "-c", "import os,urllib.request,sys; port=os.environ.get('AAESTRO_ORCHESTRATOR__CONTROL_PORT', '8700'); sys.exit(0 if urllib.request.urlopen(f'http://127.0.0.1:{port}/v1/health', timeout=3).status == 200 else 1)"]

ENTRYPOINT ["python", "-m", "aaestro.orchestrator"]
