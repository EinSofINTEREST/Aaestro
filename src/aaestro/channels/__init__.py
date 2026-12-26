"""Channel gateway — messenger conversations handed to control plane sessions (#366 · #1166).

채널 게이트웨이. 외부 메신저 메시지를 대화의 control plane 세션에 넘기는 경계 프로세스다.
이 패키지는 ``aaestro.core`` · ``aaestro.observability`` · ``aaestro.resilience`` ·
``aaestro.catalog`` · ``aaestro.config`` 와 공통 의존성만 import 한다 — control plane · 에이전트
쪽 패키지는 싣지 않는다 (``tests/unit/channels/test_import_boundary.py``).
"""
