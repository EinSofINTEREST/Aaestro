"""Fixed ULID keys for repository declarations and ad-hoc test declarations (#1137).

저장소의 에이전트 · 그래프 선언은 ULID 가 키다 (옛 이름은 ``display_name``).
테스트 사이에서 키가 갈리지 않게 실행마다 만들지 않고 고정값으로 둔다.
"""

from __future__ import annotations

# 에이전트 — 옛 이름은 각 manifest 의 metadata.display_name
CLAUDE_CODE = "01mahhb0e23cht4wvny9h03mfe"
ECHO = "01mahhb0e4j6r9zyyk12jnj3wx"
PERMISSION_AGENT = "01mahhb0e6ky6d72f9t5p2frj1"
PLANNER = "01mahhb0e8wr7ksc8j61hcqqw0"
RESEARCHER = "01mahhb0eaer0t736vv14ktctf"
WRITER = "01mahhb0ec1fe7jhz6v2hb62sg"

# 그래프
DRAFT_REVIEW = "01mahhb0ef2m7fx1gfzbye4drh"
FEED_MONITOR = "01mahhb0ehs2zmpt23xmn5c2r1"
MEMORY_MAINTENANCE = "01mahhb0ek27dddz746t5h572t"
PERMISSIONS = "01mahhb0en79wdega0wggbks4p"
RESEARCH_PIPELINE = "01mahhb0eqs7775ke3eyh7cr37"

# 이름 없는 임시 선언용 범용 키
KEY_1 = "01mahj90mpzf78eznspjfh50mb"
KEY_2 = "01mahj90mr4te6qxrag7fszmwb"
KEY_3 = "01mahj90mt1yk1nqqqtn0yms3f"
KEY_4 = "01mahj90mwz95fhbhg87smdtrz"
KEY_5 = "01mahj90my3316n1gma1r1dxpw"
KEY_6 = "01mahj90n0qfve8zmkbwwc744j"
KEY_7 = "01mahj90n2n2q5w4fv5nztbywg"
KEY_8 = "01mahj90n4cybr4044ckckpdw9"

# 옛 이름 → 키 — 이름으로 저장소 선언을 여는 헬퍼용 (선언의 display_name 과 같다)
BY_NAME = {
    "claude-code": CLAUDE_CODE,
    "echo": ECHO,
    "permission-agent": PERMISSION_AGENT,
    "planner": PLANNER,
    "researcher": RESEARCHER,
    "writer": WRITER,
    "draft-review": DRAFT_REVIEW,
    "feed-monitor": FEED_MONITOR,
    "memory-maintenance": MEMORY_MAINTENANCE,
    "permissions": PERMISSIONS,
    "research-pipeline": RESEARCH_PIPELINE,
}
