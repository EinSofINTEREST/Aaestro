"""Channel gateway — messenger conversations as run submissions and direct requests (#366).

채널 게이트웨이. 외부 메신저 메시지를 그래프 run 제출 · direct 요청으로 바꾸는 경계 프로세스다.
이 패키지는 ``aaestro.core`` · ``aaestro.observability`` · ``aaestro.resilience`` ·
``aaestro.catalog`` · ``aaestro.config`` 와 공통 의존성만 import 한다 — control plane · 에이전트
쪽 패키지는 싣지 않는다 (``tests/unit/channels/test_import_boundary.py``).
"""
