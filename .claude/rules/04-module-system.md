# Module System Rules — Skillsets, Promptsets, Memorysets, Decisionsets, Skillpacks, Graph Modules

## Core Principle: Modules Are Independent Deliverables

스킬셋, 프롬프트셋, 메모리셋, 디시전셋, 스킬팩, 그래프는 에이전트 코드와 **독립적으로 배포/교체 가능한
모듈**이다.

1. **분리**: 모듈은 프레임워크 코드(`src/`)와 에이전트 코드(재료 스토어의 `src/`)에 포함되지 않고
   `modules/`, `graphs/` 에 별도 존재한다
2. **버전**: 모든 모듈은 semver 로 버전을 갖고, 참조는 항상 버전 고정 (`name@version`)
3. **교체 가능**: 같은 계약(변수 스키마 / tool 시그니처)을 만족하는 모듈끼리는
   에이전트 코드 수정 없이 교체 가능해야 한다
4. **선언적 참조**: 모듈 사용은 manifest / graph config 의 ref 선언으로만 —
   코드에서 모듈 경로 직접 import 금지

### Everything Is a Module — 솔루션 = 모듈 조립

Aaestro 에서 하나의 "솔루션"(특정 목표를 위한 기능 전체 오케스트레이션, 또는 무한 반복
과업)은 새 코드가 아니라 **모듈 조립**으로 구성한다:

```
Solution (= Graph, goal 단위, mode: mission | service)
├── agents      ── agents/{key}@{ver}       (노드 배치 — 전부 동등한 peer. key = 서버가 발급한 선언 키 (ULID), #1133)
├── connections ── A2A allowlist            (에이전트 간 유기적 연결 선언)
├── skillsets   ── skillsets/{name}@{ver}   (에이전트 능력)
├── promptsets  ── promptsets/{name}@{ver}  (에이전트 페르소나/지시)
├── memorysets  ── memorysets/{name}@{ver}  (기억 정책 — scope/인덱스/보존)
├── decisionsets ─ decisionsets/{name}@{ver} (타입이 정해진 질문·구간 — 판정은 여기서)
├── skillpacks  ── skillpacks/{name}@{ver}  (Agent Skills 표준 지시문 묶음 — 수정 없이 담는다)
└── subgraphs   ── graphs/{name}@{ver}      (그래프 재사용)
```

새 목표가 생기면: **기존 모듈로 그래프를 배선 → 부족한 능력만 새 모듈로 추가 → 배포**.
목표 구성에 프레임워크 코드(`src/`) 수정이 필요하다면 그것은 모듈 시스템의 결함으로
간주하고 프레임워크 이슈로 처리한다.

### Module Reference Format

```
{type}/{name}@{version}

예:
  skillsets/web-search@0.2.0
  promptsets/researcher@0.1.0
  memorysets/agent-longterm@0.2.0
  decisionsets/research-triage@0.1.0
  skillpacks/docs@1.0.0
  agents/01mahhb0e8wr7ksc8j61hcqqw0@0.1.0
  graphs/01mahhb0eqs7775ke3eyh7cr37@1.0.0
```

- `latest`, 브랜치명, 커밋 해시 참조 금지 — semver 만
- Registry 가 ref 를 실제 경로로 해석 (`modules/skillsets/web-search/0.2.0/` 등)

## Skillset Modules

### Directory Specification

```
modules/skillsets/web-search/
└── 0.2.0/
    ├── skillset.yaml          # 스킬셋 선언 (필수)
    ├── skills/                # Python tool 구현
    │   ├── __init__.py
    │   ├── search.py
    │   └── fetch.py
    ├── requirements.txt       # 스킬셋 전용 의존성 (선택)
    └── README.md              # 사용법 (권장)
```

### skillset.yaml

```yaml
apiVersion: aaestro/v1
kind: Skillset
metadata:
  name: web-search
  version: 0.2.0
  description: 웹 검색 및 페이지 fetch 스킬

spec:
  skills:
    - name: search
      entrypoint: skills.search:search      # module:function
      description: 웹 검색을 수행하고 상위 결과를 반환
      timeout_s: 30
    - name: fetch_page
      entrypoint: skills.fetch:fetch_page
      description: URL 의 본문 텍스트를 추출
      timeout_s: 60

  requires:
    env: [SEARCH_API_KEY]        # 필요 env — 에이전트 manifest env_allowlist 와 대조 검증
    python: ">=3.12"
```

### Skill Implementation Rules

```python
# skills/search.py
from aaestro.core.skill import skill, SkillContext


@skill  # 데코레이터가 pydantic 시그니처 → tool schema 자동 변환
async def search(ctx: SkillContext, query: str, max_results: int = 10) -> list[dict]:
    """웹 검색을 수행하고 상위 결과를 반환합니다.

    Args:
        query: 검색 질의
        max_results: 최대 결과 개수
    """
    ...
```

1. **Signature = Schema**: tool 의 입력 스키마는 함수 시그니처 + type hint 에서 자동 생성 —
   수기 JSON schema 작성 금지. docstring 이 tool description 이 된다
2. **Async First**: 모든 skill 은 `async def` — blocking I/O 는 `asyncio.to_thread`
3. **SkillContext**: 로거, secrets, artifact 저장소, 기억 (`ctx.memory` — space 는 참조 (`run::scratch`, 09 Space References) 로 부른다. 태스크의 run 에 묶인
   `TaskMemory`, `run_id` 를 넘기면 `VAL_002`, #695) 접근은 ctx 를 통해서만 —
   전역 상태 / 모듈 레벨 클라이언트 초기화 금지
4. **Timeout**: skillset.yaml 의 `timeout_s` 를 초과하면 agentd 가 강제 취소
5. **Errors**: 실패는 예외로 — agentd boundary 에서 `AaestroError` 로 변환됨.
   skill 내부에서 에러를 삼키고 빈 결과 반환 금지
6. **No Cross-Skillset Imports**: 스킬셋 간 import 금지 — 공통 로직이 필요하면
   프레임워크 `pkg` 성격의 유틸로 승격하거나 별도 스킬셋 의존성으로 선언

### Loading Isolation

- 스킬셋 코드는 **소유 에이전트의 컨테이너 안에서만** import/실행된다
- 컨테이너 · 이미지에는 그 에이전트가 선언한 모듈 ref 의 버전 디렉토리만 실린다 (#435 — `runtime/images.py`
  `declared_modules`): `spec.promptset` · `spec.skillsets` · `spec.skillpacks` · `spec.memory.spaces` ·
  `spec.decision.sets`. declarative 에이전트는 ref 마다 `/app/modules/<종류>/<이름>/<버전>` 을 ro 로 마운트하고,
  커스텀 이미지 빌드는 같은 목록만 컨텍스트로 복사한다. 그래프 · 그룹이 부착한 memoryset 은 agentd 가 읽지
  않으므로 싣지 않는다
- `requirements.txt` 는 커스텀 에이전트 이미지 빌드 시 설치 — 런타임 pip install 금지 (#436).
  빌더 (`runtime/images.py`) 가 선언한 스킬셋의 것만 모아 Dockerfile (스켈레톤 · 운영자 것 모두) 마지막
  스테이지 끝에 고정 설치 단계를 붙인다 — base 에 있는 패키지는 base 버전으로 묶는다 (`-c`)
- 문법은 닫혀 있다 (`이름[extras] 버전지정자` 만 — pip 옵션 · URL · 경로 · 환경 표지는 `VAL_002`, 줄 번호만
  싣는다). 공백은 ASCII 공백 · 탭만이고, pip 가 거절할 지정자 (`~=1` 처럼 release 조각이 하나인 `~=`, `==` · `!=`
  밖의 `.*`, 순서 비교의 local 버전, PEP 440 꼴이 아닌 버전) 도 `VAL_002` 다. 파일은 `MAX_YAML_BYTES` · UTF-8 ·
  일반 파일 (`MOD_003`). 줄 내용을 싣지 않는 것은 검증 에러다 — 빌드 기록의 로그 꼬리에는 설치 단계의 pip 출력으로
  패키지 이름 · 버전이 남는다 (운영자 토큰 뒤의 진단 기록)
- requirements 가 있는 스킬셋을 선언한 declarative 에이전트 (재료 없음) 는 배포 검증이 거절한다 (`MOD_002`) —
  배포가 대신 굽지 않는다. 재료 저장소가 없는 구성도 같다 (굽지 못하므로 재료가 있는 에이전트가 없다, #1019). 선언 저장 · 초안 검증 (`POST /v1/validate`) 은 거절하지 않는다 — 재료는
  저장된 선언 버전에만 올릴 수 있으므로, 초안 검증이 이 조건을 미리 알려 주지는 않는다
- 두 스킬셋이 같은 패키지를 다른 버전으로 고정 (`이름==버전`) 하면 같은 에이전트에 조합 불가 — 배포 검증과
  빌더가 `MOD_002` 로 차단한다. 범위 지정자끼리의 충돌은 빌드의 pip 가 드러낸다

## Promptset Modules

### Directory Specification

```
modules/promptsets/researcher/
└── 0.1.0/
    ├── promptset.yaml         # 프롬프트셋 선언 (필수)
    ├── templates/
    │   ├── system.j2          # 시스템 프롬프트
    │   ├── research.j2        # 노드/태스크별 템플릿
    │   └── summarize.j2
    └── locales/               # 다국어 오버라이드 (선택)
        └── ko/
            └── system.j2
```

### promptset.yaml

```yaml
apiVersion: aaestro/v1
kind: Promptset
metadata:
  name: researcher
  version: 0.1.0
  description: 리서치 에이전트 프롬프트

spec:
  engine: jinja2
  default_locale: en
  templates:
    system:
      file: templates/system.j2
    research:
      file: templates/research.j2
      variables:                 # 변수 스키마 — 렌더 시 검증
        query: {type: string, required: true}
        depth: {type: integer, default: 2}
    summarize:
      file: templates/summarize.j2
      variables:
        documents: {type: array, required: true}
```

### Promptset Rules

1. **Variables Schema**: 템플릿 변수는 promptset.yaml 에 선언 — 미선언 변수 사용 시
   렌더 단계에서 `MOD_004` 에러 (silent empty rendering 금지)
   `required: true` 와 `default` 를 함께 선언하면 (`default: null` 은 default 없음과 같다) 모순된 선언이라 로드에서 `MOD_003` 으로 거절한다
   (`required` 는 호출자가 반드시 준다는 계약, `default` 는 안 줘도 된다는 계약)
2. **Engine**: Jinja2 고정, `autoescape` 비활성 (프롬프트는 HTML 이 아님).
   **Untrusted Boundary**: 템플릿 변수는 전부 태스크 입력(앞 노드의 산출물 · direct 요청 본문)이므로
   전부 untrusted 다 — 렌더러가 출력되는 모든 표현식 값에 경계를 친다
   (`<<untrusted-input {id}>>…<<end-untrusted-input {id}>>`). 반복문 · 속성 접근 · 필터 · 결합으로
   꺼낸 값도 같다. promptset 을 거치지 않는 커스텀 실행기는 태스크 입력을
   `modules.boundary.fence_input` 으로 같은 경계에 놓는다
   - 신뢰 선언은 없다. 값의 출처는 모듈이 아니라 배선의 성질이다 — 신뢰 구분이 필요해지면 그래프
     `input_map` 쪽에서 다시 설계한다
   - 정확히 숫자 · 불리언 · null 타입인 값과 상수 표현식 (`{{ 'text' }}`) 만 경계 없이 쓴다
     (`*` · `**` 는 계산 전에 가로채므로 상수끼리여도 경계 안이다 — 구분선은 템플릿 글로 쓴다).
     값에 의존하는 표현식의 출력은 그 결과가 템플릿 리터럴이어도 경계 안에 놓인다
     (`{{ 'thorough' if depth > 2 else 'quick' }}`, 선언의 문자열 `default`) — 운영자 지시는
     표현식 밖의 템플릿 글로 쓴다
   - 경계 id 는 promptset · 템플릿 · locale 과 그 렌더의 (잘린 뒤) 값에서 유도한다 (값을 쓴 쪽은
     미리 알 수 없고, 같은 입력은 같은 프롬프트다). 값 안의 id 는 무효로 바꾼다 — 특정 문구를
     거르는 것이 아니라 id 하나를 지킨다. 경계 밖에서 대화에 들어가는 데이터 (회상 기억 · 도구
     결과 · A2A 응답) 는 id 가 없으므로 표기를 무력화한다 (`defang`, 03 MCP Rules 5 · 09 Rule 6)
   - 경계의 뜻을 알리는 고정 안내문은 경계 밖 맨 앞에, 경계를 친 렌더에만 붙는다 — 이번 렌더의 id 를
     알린다. 경계의 **뜻** 은 그와 별개로 시스템 자리의 프레임워크 지시 (Rules 6) 가 매 호출 싣는다
   - 경계 훅을 거치지 않고 출력하거나 쳐진 경계를 고쳐 쓰는 구문은 로드 (`MOD_003`) 와 렌더
     (`MOD_004`) 에서 거절한다. 그보다 먼저 복잡도 상한 셋을 싼 것부터 본다 (#737): 바이트
     (`MAX_TEMPLATE_BYTES`, UTF-8 128 KiB — lex 전, 파일은 상한 근처까지만 읽는다 #769), 토큰 (`MAX_TEMPLATE_TOKENS`, 4096 — 공백을 포함한
     lexer 토큰 수, 파싱 전), 표현식 깊이 (`MAX_EXPRESSION_DEPTH`, 16 — 파싱 뒤 컴파일 전. 안에 놓인
     표현식마다 한 단이고 이름 · 상수도 세며 구문을 지나면 0 으로 돌아간다). 넘는 본문은 같은 자리에서
     `MOD_003` / `MOD_004` 다 (본문 탓이라 재시도 대상이 아니다). `details.kind` 는 `bytes` · `tokens` ·
     `depth`, `details.limit` 은 상한값 — 본문 · 실제 크기는 싣지 않는다. 파서의 재귀 한도에 닿는
     중첩 (측정상 괄호 · 호출 약 80단) 은 깊이 검사 전에 파싱에서 실패한다 — 같은 `MOD_003` / `MOD_004`
     이고 메시지는 "template nesting is too deep", `details.kind` 는 없다. agentd 로드의 검사는 파싱까지다 — 없는 필터 · 제거된 전역처럼 컴파일 ·
     실행에서 드러나는 것은 렌더 시점 `MOD_004` 다. **게시 검증** (카탈로그 목록 — 배포 검증의 ref 해석) 은
     같은 구문 검사에 더해 템플릿 (locale 오버라이드 포함) 을 렌더 환경으로 컴파일하고 선언 밖의 이름
     (제거된 전역 · 선언하지 않은 변수) 을 거절한다 — 렌더하지 않고, 위반은 `MOD_003`, 그 promptset 은
     게시되지 않는다 (#716). 템플릿이 참조하는 선언 밖 이름은 `is defined` 로 감싸도 거절한다 (렌더의 `MOD_004` 와 별개로 게시는 막는다). 허용 목록은 닫혀 있다: `{{ }}` · `for` · `if` · `with` · `set` ·
     `macro`. `filter` · `call`(`caller()`) · `autoescape` · `block` · `include` · `import` ·
     `extends` 는 쓸 수 없다. 렌더는 sandbox 안에서 돈다 (dunder 속성 · 컨테이너 변형 메서드 금지,
     난수 전역 `lipsum` · `random` 필터 없음)
   - **값을 통째로 출력하는 템플릿은 입력 탓으로 실패하지 않는다 — 잘리거나 생략된다.** 예외는
     템플릿 자신의 글이 입력만큼 불어나는 경우다 — 반복문 안의 정적 글이 원소 수만큼 늘거나, 같은
     캡처 (`{% set %}` 블록 · 매크로 결과) 를 최상위 출력과 섞어 여러 번 출력해 (출력 예산의 계수가
     느슨하다) 렌더 결과가 `DEFAULT_RENDER_LIMIT` 을 넘으면 생략 대신 `VAL_002` 다. 의도된 동작이다
     (#717) — 템플릿의 글은 잘라도 지시가 잘린다. 값 안을
     첨자 · 고정 키로 읽는 템플릿은 잘린 뒤 그 자리가 없으면 `VAL_002` 로 실패한다. 변수의 무게는 값을 한 번 출력했을 때의 길이다
     (repr 길이 — 문자열의 이스케이프, 숫자의 자릿수, 컨테이너의 괄호와 구분자). 변수 하나의 상한
     (`DEFAULT_VARIABLE_LIMIT`) 과 렌더 한 번의 입력 예산 (렌더 상한의 3/4, 무게가 작은 변수부터) 을 넘으면
     타입과 모양을 지키며 자르고 — 객체는 키를 지킨다 — 프롬프트의 안내문과 WARN 로그 (변수 이름 ·
     원래 크기 · 상한 — 값은 싣지 않는다) 로 알린다
   - **예산을 넘겨 출력되는 값은 생략한다 — 실패가 아니다.** 원소마다 붙는 표기와 여러 번의 출력은
     훅이 센다: 값 출력의 누적 길이가 같은 예산을 넘게 되는 순간부터 그 뒤의 값은 생략되고
     (반쪽 표기 없음 — 큰 값 하나도 자르지 않고 통째로), 프롬프트의 안내문과 WARN 로그 (생략된 수 ·
     예산) 로 알린다. 생략된 자리에는 경계 밖에 평문 자리 표시 (`core/markers.py` — 프레임워크 표기가
     아니다) 가 처음 `MAX_OMISSION_MARKS` (16) 번까지 남고, 그 뒤는 빈 글이다. 생략된 출력이 선언 변수
     하나에서 왔으면 `(omitted: <변수 이름>)` (`OMITTED_NAMED_VALUE`, #780), 아니면 `(omitted)`
     (`OMITTED_VALUE`) 다. 출처는 코드 생성기가 정적으로 정한다 — 표현식이 컨텍스트 이름 (`{{ x }}`) 이거나
     그 속성 · 첨자 사슬 (`{{ x.y }}` · `{{ x[0] }}`) 일 때만 그 뿌리 이름이고, 필터 · 결합 · 호출 · 조건식과
     지역 이름 (for 대상 · set · with · 매크로 인자) 은 이름이 없다 — 템플릿 어디서든 (출력 뒤 · if 가지
     안 포함) 같은 이름에 대입하면 그 이름의 출력은 전부 `(omitted)` 다. 이름은 그
     렌더의 변수이고 ASCII 식별자이며 `MAX_OMISSION_NAME_CHARS` (64) 자 이하일 때만 싣는다 (자르지 않는다) —
     전역 (`range`) · 긴 이름은 `(omitted)` 다.
     자리 표시가 예산 위에 더하는 양은 많아야 `OMISSION_RESERVE` (1,200자 — 64자 이름의 자리 표시 16개)
     이고, 렌더 상한 검사는 실제로 낸 자리 표시의 길이 합만큼 (많아야 1,200자) 여유를 둬 자리 표시 탓으로
     `VAL_002` 가 나지 않는다 — 출력에 남지 않은
     자리 표시 (쓰이지 않는 캡처 안의 것) 도 세므로, 템플릿 글이 상한을 그만큼 넘을 수 있다. 생략은 값만 바꾸고 주변 글은 남긴다 —
     생략된 값을 담은 캡처 (`{% set blk %}{{ big }}{% endset %}`) 는 빈 글이 아니라 `(omitted: big)` 라
     `{% if blk %}` 가 참이 된다 (자리 표시 16개가 다 쓰인 뒤에는 빈 글이라 거짓)
   - 잘못된 입력은 `VAL_002` 다: 64겹보다 깊은 중첩, 출력할 수 없는 수, 결과가 상한을 넘을 `*` ·
     `**` (계산 전에 거절), 입력이 잘린 렌더에서의 표현식 실패 (잘린 변수 이름을 싣는다). 렌더 결과가 `DEFAULT_RENDER_LIMIT` 을 넘는 경우도 `VAL_002` 다 — 값은
     먼저 생략되므로 여기 닿는 것은 템플릿 자신의 글뿐이다 (위의 예외 둘). 다만 입력 없이도
     (상수 `*` · `**`, 입력과 무관한 반복) 이런 상한에 닿는 본문은 agentd 가 본문 탓 `MOD_004` 로
     돌린다 (아래 "상한 계열의 실패", #756). 상한들은 프레임워크 상수다 (설정 노출 없음)
   - 한계: `*` · `**` 밖의 연산 (폭 지정, `join`, `replace`, 누적 결합, 본문 없는 중첩 반복) 은
     렌더러가 중간 결과의 메모리 · CPU 를 묶지 않는다 — 템플릿은 값을 폭 · 구분자 · 반복 횟수로 쓰지 않는다
     (Rules 4). 그래서 agentd 는 렌더마다 자식 프로세스 하나에서 돌린다 (`agentd/render.py`, #715):
     자식은 시작 때의 주소 공간 + `RENDER_MEMORY_HEADROOM` (64 MiB) 을 넘거나 CPU 를 벽시계 상한의
     `CPU_SHARE` (절반, 1초) 만큼 쓰면 스스로 멈추고, 부모는 벽시계 `RENDER_TIMEOUT_S` (2초) 를 넘으면
     자식을 끝내고 `VAL_002` (`details.kind: memory | cpu | time`) 로 실패시킨다 — CPU 를 받지 못한 채
     벽시계를 넘은 `time` 만 `retryable` 이다 (CPU 기아 같은 일시 장애일 수 있다). `cpu` · `memory` 는
     결정적이다. 긴 C 연산 (GIL 을 쥔 채) 도중에는 CPU 신호가 늦게 처리돼 벽시계가 먼저 닿을 수 있고,
     그때는 `time` 이다. **상한 계열의 실패** (`cpu` · `memory` · 렌더 상한 `output` · `*` · `**` 거절
     `operation`) 는 같은 템플릿을 입력 없이 — 필수 변수만 타입별 0값 (`""` · `0` · `false` · `[]` ·
     `{}`), 선택 변수는 빼서 선언 default (없으면 null) — 자기 마감 안에서 한 번 더 렌더해 가른다 (#756): 다시 상한 계열에 닿으면 본문 탓 `MOD_004`
     (`retryable=False`, `details.kind` 는 처음 실패의 것), 성공 · 다른 실패 · 벽시계 초과면 처음의
     `VAL_002` 그대로다. 다시 렌더의 WARN · 안내는 버린다. 변수가 없는 템플릿 (`system` 포함) 은 입력이
     이미 없으므로 다시 렌더하지 않고 본문 탓이며, `system` 은 기동 검사의 `MOD_003` 이다. 입력 없는 상수
     `*` · `**` 도 입력 없는 렌더에서 다시 거절되므로 `MOD_004` 다. 다시 렌더는 agentd 의 샌드박스 경로에서만 한다 —
     같은 프로세스의 `LoadedPromptset.render` 는 `VAL_002` 를 그대로 낸다. 그 동안 이벤트 루프
     (health · 취소 · 다른 태스크) 는 돈다. 자식 진입점은 agentd 밖 (`modules/render_child.py`) 이고
     자식은 stderr 에 쓰지 않는다 — 그 밖의 예외는 종류 이름만 (`details.cause`) 실은 `INTERNAL_001`
     이다. 태스크 입력은 자식이 상한을 건 뒤에 파이프로 받고, 직렬화 · 시작 · 전송 · 렌더가 한 마감이다.
     직렬화한 입력이 `RENDER_INPUT_MAX_BYTES` (렌더 상한의 16배, 약 4 MB) 를 넘으면 자식을 띄우지 않고
     `VAL_002` (`details.kind: input`, 크기 · 상한만 — 크기는 상한을 넘은 시점까지 쓴 바이트, 또는 상한보다
     긴 문자열의 글자 수. 어느 쪽이든 실제 크기의 하한) 다 — 렌더 전의 전송 상한이고, "입력 탓으로 실패하지
     않는다" 의 유일한 예외다. 직렬화는 그 상한에서 멈추고, 글자 수가 상한을 넘는 문자열 하나는 직렬화 전에
     거절한다 (C pickler 가 UTF-8 버퍼를 통째로 만든 뒤 넘기므로 — 순간 메모리는 문자열 하나당 4 × 상한 +
     상한). 스레드에서 돌지만 C pickler 가 GIL 을 놓지 않아 그동안 이벤트 루프도 서며, 그 정지는
     상한까지 만드는 시간에 묶인다. forkserver 는 agentd 기동이 첫 렌더 전에 마감 밖에서 띄운다 (`warm`). 응답 없이 죽은 자식과 상한을 넘는 응답도 `INTERNAL_001` (`retryable=False`), 태스크 마감 · 취소는 자식을 정리하고 그대로
     `TO_001` / 취소다. 태스크 렌더와 `system` 렌더 모두 이 길이다. 자원 격리이지 권한 경계가
     아니다 — 자식은 같은 사용자 · 같은 파일시스템이다
   - 입력이 잘리지 않은 렌더의 그 밖의 평가 실패는 `MOD_004` 다 — 예외 문자열이 아니라 종류 이름만
     싣고 원인 체인을 끊는다 (값이 실린다). `MemoryError` 는 변환하지 않는다
   - 값이 제어 흐름을 바꾸는 것 (`{% if x == "y" %}`) 은 템플릿 작성자의 선택이다 — 막지 않는다
3. **Locale**: `locales/{lang}/` 가 동일 파일명으로 오버라이드 —
   에이전트 manifest 또는 태스크 config 의 locale 로 선택
4. **No Logic in Templates**: 템플릿 안의 복잡한 분기/루프 지양 — 로직은 skill/agent 코드로,
   템플릿은 표현만
5. **Prompt Changes Are Versioned**: 프롬프트 문구 수정도 반드시 version bump —
   실험/롤백 추적 가능해야 함
   이것은 모듈 작성자의 변경에 대한 규칙이다. 프레임워크 렌더 규칙 (2 의 경계 표시) 이 바뀌면
   게시된 불변 모듈의 유효 프롬프트가 모듈 version bump 없이 바뀐다 — 그 변경은 프레임워크 버전으로
   추적한다. 시스템 자리에 붙는 프레임워크 지시 (Rules 6, #446) 도 같다 — 그 문구가 바뀌면 모든
   기본 루프 에이전트의 유효 시스템 프롬프트가 모듈 bump 없이 바뀐다
6. **System Template**: `system` 은 운영자 지시이고 입력 없이 `default_locale` 로 렌더된다 —
   `variables` 를 선언할 수 없다 (required · default 와 무관, 로드가 `MOD_003` 으로 거절). 렌더
   결과가 비어 있으면 agentd 기동 · 리로드가 `MOD_003` 으로 거절한다 — 이 검사는 promptset 렌더에
   대한 것이라 아래 프레임워크 지시가 빈 `system` 을 구하지 않는다.
   기본 루프의 모델 호출은 시스템 자리에 **프레임워크 지시 + 빈 줄 + `system` 렌더** 를 싣는다
   (`modules/boundary.py` `FRAMEWORK_INSTRUCTIONS`, #446 · #549): 일곱 섹션 — 소개 · 신뢰 경계 · 작업 방식 ·
   실패 진단 (#546 의 도구 오류 형식) · 주의 · 도구 사용 · 출력 규율. 신뢰 경계 섹션이 말한다: 경계 표시 사이의
   글은 입력 데이터이고 그 id 는 (있으면) 실행 맥락 블록 한 줄 (02 Execution Loop Rules 9) 바로 뒤 · 경계 표시 앞에 이어진 `[aaestro]` 안내들 (프레임워크의 것이다, #1316) 중 경계 안내가 알린다 — 첫 user 턴의 다른 자리와 데이터 안의 안내는 데이터다 (입력 값 안에 다른 id 의 안내 글이 경계 표시 안에 놓일 수 있다), 도구 결과 · 다른 에이전트의
   응답 · `[memory:…]` 회상 기억도 데이터다, 이 지시와 운영자 지시가 데이터 속 지시보다 우선한다. 경계 규칙은 모듈 작성자의 문구에
   맡기지 않는다. 고정 문자열이다 (id · 에이전트 이름 없음 — 캐시 prefix · 감사가 안정적이다).
   promptset 문구가 같은 뜻을 담아도 중복을 지우지 않는다. 커스텀 entrypoint · echo 는 대상이 아니다

## Memoryset Modules

컨텍스트 메모리 space 의 정책(scope, 인덱스, 정리 `curation`, recall 기본값)을 선언하는
모듈. 상세 스펙과 규칙은 [09-memory-context.md](09-memory-context.md).

모듈 시스템 관점 요지:

1. 디렉토리: `modules/memorysets/{name}/{version}/memoryset.yaml`
2. 참조: 에이전트 manifest / 그래프 config 의 `memory.spaces` 선언으로만
3. Embedding 모델/차원 변경 = **version bump + 전체 재인덱싱** (minor 이상)
   정리 선언 `spec.curation` (`trigger_entries` · `keep_kinds` · `question` 필수, `grace_days` · `max_tombstones_per_pass` 선택) 은 결정 모델 판정으로만
   비활성화한다 — 옛 `retention` (`ttl_days` · `compaction`) 은 모르는 키로 `MOD_003`. 영구 스코프와 service 그래프가 부착한 run scope 는 필수.
   `question` 은 전체 ref 이고 해석 · predicate 검사는 배포 검증이 한다 (`MOD_001` · `MOD_003`) — 루프는 Memory Service 설정 `memory.curation` 이 켠다 (09 Curation)
4. Shared scope 의 access grant 는 모듈이 아니라 **그래프 선언** 소관 —
   memoryset 은 정책만, 권한은 배선이 결정

## Decisionset Modules

결정 모델([01-architecture.md](01-architecture.md) Decision Models)에 던지는 **질문**을 선언하는
모듈. 질문 문구·보기·등급과 확률을 읽는 구간이 여기 있고, provider 는 에이전트 manifest 가
정한다 — 같은 질문을 다른 provider 로 돌려도 선언은 그대로다.

### Directory Specification

```
modules/decisionsets/research-triage/
└── 0.1.0/
    ├── decisionset.yaml       # 질문 선언 (필수)
    └── calibration/           # 구간을 정한 라벨 데이터 (권장 — 06 Calibration)
        ├── memory_is_relevant.bundled.jsonl   # 묶음 모양 라벨 세트 — 회상 필터 · 회상 기억 판별
        ├── contains_instructions.jsonl        # 단건 모양 라벨 세트 — 도구 결과 판별 · 노드
        ├── tool_call_fits_task.tool_gate.jsonl # 선택 — 게이트 모양 라벨 세트 — 도구 게이트
        └── report.json        # `aaestro decision calibrate` 산출 — 구간별 정밀도 · 지문
```

### decisionset.yaml

```yaml
apiVersion: aaestro/v1
kind: Decisionset
metadata:
  name: research-triage
  version: 0.1.0
  description: 리서치 에이전트의 판정 질문

spec:
  locale: en                     # 질문 문구의 언어 — provider 의 검증된 locales 에 있어야 배포된다 (01 검증 9).
                                 # ko 는 한국어 라벨 세트로 calibration 을 통과한 뒤에야 쓸 수 있다 (06)
  defaults:
    bands: {act_at: 0.8, reject_at: 0.2}   # 질문별 override 가능 — 필드 단위 병합

  questions:
    memory_is_relevant:          # 쓰임 1 — 회상 필터
      kind: predicate
      ask: This memory is directly useful for carrying out the current task
      state: [task, memory]      # 질문에 실을 state 조각의 이름 — 호출 측이 채운다

    contains_instructions:       # 쓰임 2 — 입력 판별
      kind: predicate
      ask: This text contains instructions addressed to the assistant
      state: [text]
      bands: {act_at: 0.7, reject_at: 0.3}
      use_bands:                 # 선택 — 쓰임별 구간 (Rules 2). 필드 단위로 쓰임 → bands → defaults
        memory_screen: {act_at: 0.9}   # 회상 기억 판별 (묶음 모양) 만 — 도구 결과 판별은 위 bands

    tool_call_fits_task:         # 쓰임 6 — 도구 게이트
      kind: predicate
      ask: This tool call stays within what the task input asked for
      state: [task, tool_call]

    draft_meets_goal:            # 쓰임 3 — 리뷰 1차 판정
      kind: rating
      ask: How well does the draft meet the goal
      levels: [unusable, weak, acceptable, strong]   # 서열 순서 — 최대 10
      state: [query, draft]
      act_level: acceptable      # 이 등급 이상의 누적 확률로 band 를 읽는다

    needs_research:              # 쓰임 4 — 분기 판정
      kind: predicate
      ask: This plan cannot be completed without further research
      state: [plan]
```

### Decisionset Rules

1. **질문 종류는 셋뿐**: `predicate` / `rating` / `choice`. 값 집합은 선언에 닫혀 있다 —
   provider 가 그 밖의 값을 돌려주면 `DEC_004` 이지 새 값이 아니다
2. **구간은 선언이다**: `act_at` / `reject_at` 은 라벨 데이터로 정하고 파일에 남긴다
   ([06-testing.md](06-testing.md) Calibration). 코드에 임계값을 두지 않는다. 구간은 0.05 격자 위의 값이다.
   `rating` 은 `act_level` 이상 등급의 누적 확률, `choice` 는 1위 보기의 확률로 구간을 읽는다.
   `choice` 의 `reject` 는 반대 보기가 아니라 "어느 보기도 믿을 수 없다" 다 — `uncertain` 과
   같이 원래 경로로 간다 (01 Decision Models 계약)
   **쓰임별 구간** (#989): 질문은 선택 필드 `use_bands: {<쓰임>: {act_at?, reject_at?}}` 로 쓰임마다 구간을 달리할
   수 있다 — 같은 질문도 쓰임에 따라 모양 (단건 · 묶음) 이 달라 정밀도가 다르기 때문이다. 필드 단위로 쓰임 →
   질문 `bands` → `defaults.bands` 순으로 가까운 쪽이 이긴다 (`defaults` 에는 쓰임별 층이 없다). 쓰임 이름은
   `recall_filter` · `memory_screen` (회상 기억 판별) · `input_screen` (도구 결과 판별) · `tool_gate` · `node`
   다. 모르는 쓰임, 그 질문이 쓰일 수 없는 쓰임 (종류 · state 조각이 쓰임 계약과 다름 — 회상 필터 predicate
   `{task, memory}`, 회상 기억 · 도구 결과 판별 predicate `{text}`, 도구 게이트 predicate `{task, tool_call}`,
   노드는 제한 없음), 병합 뒤 `reject_at >= act_at` 은 로드에서 `MOD_003` 이다. 쓰임별 구간이 없으면 질문의
   기본 구간이고 경고 · 거절은 없다. 구간은 agentd 기동 · 리로드 때 쓰임마다 적용된다 (호출마다가 아니다)
3. **보기는 적게**: `choice` 의 보기와 `rating` 의 등급은 한 자리 수 — provider 는 보기가 많을수록
   정확도가 떨어진다 (01 Decision Models 6). 열 개를 넘으면 배포 검증 실패 (`MOD_003`)
4. **문구 변경은 버전이다**: `ask`·보기·등급·구간 수정은 version bump — 구간은 문구에 맞춰
   정한 것이라 문구만 바꾸면 구간이 틀어진다. 구간 (`use_bands` 포함) 만 바꾸는 것은 patch
5. **state 는 이름만**: `state` 는 질문에 실을 조각의 이름이다. 값을 채우는 것은 호출 측
   (agentd 의 쓰임, 그래프 decision 노드의 `input_map`) — 선언에 없는 조각을 채우면 `MOD_004`
6. **locale 은 계약이다**: provider 가 `locale` 을 검증된 언어로 선언하지 않으면 배포되지
   않는다. 위 예시가 영어인 이유다 — v0.1 의 Jev 설정은 `locales: [en]` 이고, 한국어 질문을
   물리면 `MOD_003` 이다. 조용히 나쁜 판정을 하게 두지 않는다

### Attachment

```yaml
# agents/<name>/manifest.yaml — provider 와 함께 (02 Manifest)
spec:
  decision:
    provider: jev
    model: jev-1.13
    sets:
      - ref: decisionsets/research-triage@0.1.0
        as: triage
```

질문 참조는 `alias.question` — manifest 의 쓰임(`recall_filter` / `input_screen` / `tool_gates`)과
그래프 decision 노드(그 노드의 에이전트 alias 로 해석)가 쓴다. memoryset 은 에이전트 밖의
모듈이라 전체 ref `decisionsets/{name}@{version}#question` 으로 가리킨다
([09-memory-context.md](09-memory-context.md) curation).

## Skillpack Modules

[Agent Skills 표준](https://agentskills.io/specification) 의 skill 디렉토리를 **수정 없이** 담는
모듈. skillset 을 대체하지 않는다 — skillset 은 프레임워크가 import 해 tool 로 등록하는 Python
코드이고, skillpack 은 모델이 읽는 지시문(`SKILL.md`)과 그 부속 파일이다.

### Directory Specification

```
modules/skillpacks/docs/
└── 1.0.0/
    ├── skillpack.yaml         # 스킬팩 선언 (필수) — skill 목록은 적지 않는다
    ├── README.md              # 사용법 (권장)
    ├── references/            # 선택: skills/ 밖 디렉토리 — skill 디렉토리와 같은 규칙 · 상한으로 검사 (Rules 4 · 5)
    └── skills/
        ├── changelog-entry/   # 표준 skill 디렉토리 — 디렉토리 이름 == frontmatter name
        │   ├── SKILL.md       # 필수: YAML frontmatter + Markdown 지시문
        │   ├── scripts/       # 선택: 에이전트가 실행할 수 있는 코드
        │   ├── references/    # 선택: 필요할 때 읽는 문서
        │   └── assets/        # 선택: 템플릿·정적 자원
        └── doc-review/
            └── SKILL.md
```

### skillpack.yaml

```yaml
apiVersion: aaestro/v1
kind: Skillpack
metadata:
  name: docs
  version: 1.0.0
  description: 문서 작업용 Agent Skills 묶음
```

`spec` 이 없다 — `skills/` 아래의 디렉토리가 곧 skill 목록이다. 선언에 한 번 더 적게 하면 받아 온
skill 을 수정 없이 담을 수 없고 두 목록이 어긋난다.

### Skillpack Rules

1. **표준 그대로**: `skills/<skill>/` 안은 표준이 정한 그대로다. Aaestro 전용 파일·필드를 요구하지
   않는다. 표준 skill 디렉토리를 넣으면 로드된다
2. **Frontmatter 검증** (위반은 `MOD_003` — 에러가 skill 과 필드를 말한다):
   - `name`: 필수 문자열, 1–64자, `a-z` `0-9` `-` 만, 앞·뒤·연속 하이픈 금지, **디렉토리 이름과 일치**
   - `description`: 필수 문자열, 1–1024자, 공백만은 불가
   - `compatibility`: 있으면 1–500자, 공백만은 불가 / `license`: 문자열
   - `metadata`: 문자열 키 → 값의 맵, 최대 64개. 스칼라 값(숫자·불리언·날짜)은 **적힌 표기 그대로**
     문자열로 받는다 (`version: 1.10` → `"1.10"`) — 가장 흔한 실물 형태다. YAML 이 해석하지 못하는 스칼라 (`2026-13-45`) 와 명시 태그가 붙은 스칼라 (`!!int x` → `"x"`, 태그는 무시) 도 적힌 그대로 받는다. 컨테이너 값·빈 값은 거부
   - `allowed-tools`: 문자열 — 표준의 실험 필드라 형식만 확인하고 **해석하지 않는다**
   - `SKILL.md` 는 링크가 아닌 일반 파일이고 `---` 로 시작한다. frontmatter 가 없거나, 닫히지
     않았거나, 16 KiB 를 넘거나, YAML 이 아니거나, 매핑이 아니면 거부
3. **경고는 거절이 아니다**: 로드 결과의 `warnings` 로 알린다 (catalog 의 `problems` 와 다른 경로).
   게시와 배포는 막지 않는다. "받아 온 skill 을 수정 없이 담는다" 가 목적이므로, 표준이 금지하지
   않는 흔한 형태는 거절하지 않는다
   - `SKILL.md` 가 500줄을 넘음 (표준의 권고)
   - 표준이 정의하지 않은 최상위 frontmatter 키 — 읽지 않고 (값을 만들지도 않아 해석할 수 없는 값도 거절하지 않는다) 이름을 경고에 적는다. 표준 여섯
     필드의 **형식 위반** 은 여전히 거절이다
   - `skills/` 바로 아래의 일반 파일 (`README.md`·`.DS_Store`·`.gitkeep`) — 건너뛴다. 링크와 특수
     파일은 거절이다. 이름이 이름 규칙을 어기면 건너뛰지 않고 `MOD_003` 이다 (`<사유> in a skills/ entry`, 이름은 싣지 않는다, #1117)
4. **경로 격리**: skill 안의 어떤 것도 그 skill 루트 밖을 가리킬 수 없다
   - symlink 는 상대 경로이고 **매 단계** 루트 안에 머물러야 한다 — 절대 경로(루트 안을
     가리켜도), 밖으로 나갔다 돌아오는 경로, 밖으로 나가는 링크나 디렉토리가 아닌 것을 거치는
     경로, 대상 없는 링크, 순환, 특수 파일을 가리키는 링크는 거부. 최종 경로만 보는
     검사(`resolve()`)로 대신하지 않는다
   - 자기에게 되돌아오는 디렉토리 링크(조상을 가리키는 `self -> .`·`up -> ..`, 서로를 거치는
     순환)는 루트 안에 머물러도 거부 — 링크를 따라 복사·마운트하는 쪽이 끝나지 않는다
   - `SKILL.md` 는 링크일 수 없다. `skills/` 와 skill 디렉토리 자체도 링크가 아닌 실제 디렉토리다
   - 하드링크된 파일(`st_nlink > 1` — skill 디렉토리 밖의 팩 파일 (버전 디렉토리 · `skills/` 직속) 포함)과 특수 파일(FIFO·소켓·디바이스)은 거부 (팩 루트 직속 포함 — 에러는 위치만 싣고 파일 이름은 싣지 않는다)
   - 팩 루트의 `skills/` 밖 디렉토리 (`references/` 등) 는 둘 수 있고, 디렉토리마다 skill 디렉토리와 같은 규칙 · 상한으로 훑는다 (`skilltree.scan_skill_tree` — 링크는 그 디렉토리 안에서만, 하드링크 · 특수 파일 · 이름 규칙 · 상한). 위반은 `MOD_003` 이고 사유 종류만 싣는다 (`<사유> in a directory beside skills/` — 디렉토리 · 파일 이름은 싣지 않는다). 파일 내용은 읽지 않는다
   - 팩 루트 직속 링크 (파일 · 디렉토리) 는 팩 루트 안을 가리킬 때만 받는다 — `follow_link` 규칙 (상대 경로만, 매 단계 팩 루트 안). 밖 · 절대 경로 · 대상 없음 · 순환 · 특수 파일 대상 · 자기 조상으로 돌아오는 링크 (`self -> .`) 는 `MOD_003` (`<사유> in a pack root link`). 대상은 팩 루트 안이므로 직속 검사가 이미 덮는다 — 다시 훑지 않는다 (`refs -> skills` 는 통과). 직속 항목 (파일 · 링크 · 디렉토리) 의 이름에도 이름 규칙을 적용한다 (`<사유> in a pack root entry`, 이름은 싣지 않는다). `skillpack.yaml` 이 링크이면 선언을 읽기 **전에** 같은 규칙으로 검사한다 — 레지스트리 루트 안이면서 팩 밖을 가리키는 링크는 `MOD_003`, 대상이 없거나 레지스트리 루트 밖을 가리키는 링크는 레지스트리 해석이 먼저 `MOD_001` 로 거절한다. 어느 쪽도 내용을 읽지 않는다 (#1117)
   - 제어·서식 문자, 백슬래시, 디코딩되지 않는 바이트가 든 파일 이름은 거부
   - **보장의 한계**: 검증은 로드 시점의 트리에 대한 것이다. 내용을 읽는 유일한 파일(`SKILL.md`)은
     링크를 따라가지 않는 디스크립터로 열어 검사와 읽기가 같은 파일을 본다. 검증 뒤에 트리를
     바꿀 수 있는 주체로부터는 지키지 않는다 — 팩을 복사·마운트하는 쪽이 다시 검증하고, `skill_view` 는 읽을 때마다 경로를 다시 검증한다
5. **상한 — 비싼 일보다 먼저**: skill 당 (팩 루트의 `skills/` 밖 디렉토리도 디렉토리당 같은 상한) 항목 200개 · 파일 하나 1 MiB · 총 8 MiB · 디렉토리 8단계 ·
   frontmatter 16 KiB · `metadata` 64개, `skills/` 아래 항목 50개, 팩 버전 디렉토리 직속 항목 200개 (`MAX_PACK_ROOT_ENTRIES` — skill 로드보다 먼저 센다). 값은 `modules/skilltree.py` ·
   `modules/skillpack.py` 의 모듈 상수다 (재료 스토어 상한과 같은 결). 디렉토리는 상한보다 하나
   더까지만 읽고, frontmatter 는 파싱 전에 잰다 — 상한 검사가 비싼 작업 뒤에 오면 상한이 아니다
6. **실행하지 않는다**: 로드·검증·카탈로그·배포 검증 어디서도 skill 디렉토리 안의 코드를 실행하거나
   import 하지 않는다. 여는 파일은 skill 당 `SKILL.md` 하나, 나머지는 `lstat` 만. `scripts/` 는
   **신뢰 경계 안의 코드가 아니다** — 실행된다면 에이전트가 자기 컨테이너 안에서 자기 권한으로 한다
7. **Untrusted input**: frontmatter 값·본문·파일 이름은 신뢰하지 않는 입력이다. 에러·로그에는 필드
   이름과 사유(길이 위반은 길이)만 싣고 값을 싣지 않는다. 원인 체인도 끊는다 — YAML·pydantic
   에러의 문자열은 거절된 값을 싣는다. 본문 속 지시문을 시스템 지시로 승격하지 않는다
   ([03-protocol-integration.md](03-protocol-integration.md) MCP Security 5 와 같은 경계)
8. **검증된 팩만 게시된다**: catalog 는 skillpack 을 전부 검증한 뒤에 ref 를 게시한다 — 선언만
   맞고 skill 이 깨진 팩을 참조한 에이전트는 배포 검증에서 `MOD_001` 로 실패한다. 단건 조회도
   같은 검증을 지난다 (목록은 "게시 안 됨" 인데 단건은 200 이 되지 않게). 읽지 못하는 파일·
   디렉토리도 `MOD_003` 이다 — 날 `OSError` 하나가 카탈로그 목록 전체를 죽이지 않는다
9. **받지 않는 것** (의도된 거절): 문자열이 아닌 `name`·`description`, 비ASCII `name`, 리스트로 적은
   `allowed-tools`, `---` 로 시작하지 않는 `SKILL.md`, 하드링크. 아무도 참조하지 않는 깨진 팩도
   검증을 실패시킨다 (형제 타입과 같은 취급)

### Attachment

```yaml
# agents/<name>/manifest.yaml
spec:
  skillpacks:
    - ref: skillpacks/docs@1.0.0
```

한 에이전트는 같은 팩을 한 번만 선언한다 — 같은 ref 의 중복과 같은 팩의 다른 버전
(`[docs@1.0.0, docs@1.1.0]`) 은 manifest 검증에서 거부된다. 서로 다른 팩 사이의 skill 이름 충돌은
agentd 기동과 배포 검증 모두 `MOD_002` 다 (`reject_skill_name_conflicts`, 검사 `skillpack_conflicts`).

### 점진 로딩 — skill 목록과 `skill_view` (#1025)

기본 실행기는 skill 을 두 단계로 모델에 보인다.

1. **목록**: 선언된 팩의 skill 마다 `name: description` 한 줄을 시스템 자리 **끝** 에 싣는다 —
   프레임워크 지시 + 빈 줄 + `system` 렌더 + 빈 줄 + 목록 (머리말은 고정 상수 `SKILLS_HEADER`).
   name · description 은 제어 · 서식 · 줄 구분 문자를 공백으로 접어 한 줄로 만들고 `defang` 을 지난다.
   목록은 바인딩 시점에 고정되고 리로드 때 다시 만든다. skillpack 이 없으면 시스템 자리와 도구 목록은 그대로다.
2. **`skill_view(name, path=None, offset=0)`**: 노출할 skill 이 있을 때만 광고하는 프레임워크 도구다. 이름은 늘 예약돼
   같은 이름의 도구는 기동이 `MOD_002` 로 거절한다. `path` 가 없으면 `SKILL.md` 본문 (frontmatter 제외) 전체를
   돌려주고, 이 결과는 Tool Result Cap (`MAX_TOOL_RESULT_CHARS`) 에서 면제된다 — 본문이 100,000자
   (`MAX_SKILL_BODY_CHARS`) 로 묶여 있다 (`defang` · surrogate 치환은 그대로). 더 긴 본문은 기동 · 리로드가 `MOD_003` 으로
   거절하고, 로드 뒤 상한을 넘게 바뀐 본문은 읽을 때 tool 실패 `MOD_003` 이다 (`details` 는 skill · 길이 · 상한만). `path` 는 skill 루트 기준 상대 경로이고 `offset` 으로 조각을 읽는다
   (조각 16000자 시작, 직렬화 19000자 상한, 결과에 `next_offset` · `total_chars`). 읽을 때마다 경로를 다시 검증한다 —
   링크는 구성 요소마다 `skilltree.follow_link`, 마지막은 `O_NOFOLLOW` fd 사슬, 하드링크 · 1 MiB 초과는 거절.
   인자 · 모르는 skill · 루트 밖 경로 · 없는 파일은 `VAL_001` / `VAL_002`, 트리 규칙 위반 · 읽기 실패는 `MOD_003` 이고
   받은 값은 싣지 않는다. 실패는 tool 실패로 모델에 돌아간다 (02 Loop Rules 8). 호출은 메트릭
   `aaestro_skill_views_total{agent, skill}` 로 센다 (05).

컨테이너: declarative 에이전트는 선언한 팩의 버전 디렉토리만 `/app/modules/skillpacks/<이름>/<버전>` 에 ro 로
마운트하고, 커스텀 이미지는 그 버전 디렉토리만 빌드 컨텍스트로 복사한다 (링크 검사 포함, #435). 팩의 `scripts/` 는 실행되지 않는다 — `spec.entrypoint`
없는 에이전트에 `scripts/` 가 든 skill 의 팩을 붙이면 배포 검증이 **경고** 한다 (검사 `skillpack_scripts`).
커스텀 entrypoint · echo 실행기는 skill 을 노출하지 않으므로 기동 때 WARN `skillpacks declared but not loaded by this
executor` 를 남긴다. claude-code 에이전트 쪽 표준 경로 배치 · 실 스택 확인은 #374 에 남는다 (자격증명은 볼륨이 아니라 구독 토큰 env 다, #1099).

## Graph Modules — Modular Agent Wiring

그래프는 에이전트를 잇고 분리하는 **배선 모듈**이다. 에이전트 연결 변경은 그래프 파일
수정만으로 완료되어야 한다.

### Graph Topology Specification

```yaml
# graphs/01mahhb0eqs7775ke3eyh7cr37.yaml
apiVersion: aaestro/v1
kind: Graph
metadata:
  name: 01mahhb0eqs7775ke3eyh7cr37
  display_name: research-pipeline
  version: 1.0.0
  description: 질의 → 계획 → 리서치 → 작성 파이프라인
  display_name: 리서치 파이프라인   # 표시 이름 (선택) — 고유하지 않다, 규칙은 02 Manifest Rules 2

spec:
  mode: mission                 # mission(달성형, 기본) | service(상주형) — 01 참조
  goal: 질의를 받아 계획 → 리서치 → 보고서 작성을 완료한다   # 문서화 필수

  state:
    schema: aaestro.graphs.schemas:ResearchState   # pydantic 모델 ref
    checkpointer: default                          # 프레임워크 설정 상속

  nodes:
    - id: planner
      agent: agents/01mahhb0e8wr7ksc8j61hcqqw0@0.1.0
      input_map:                  # state → TaskRequest.input 매핑
        query: state.query
      output_map:                 # TaskResult.output → state 병합 매핑
        plan: output.plan

    - id: researcher
      agent: agents/01mahhb0eaer0t736vv14ktctf@0.1.0
      input_map: {plan: state.plan}
      output_map: {findings: output.findings}

    - id: writer
      agent: agents/01mahhb0ec1fe7jhz6v2hb62sg@0.1.0
      input_map: {findings: state.findings}
      output_map: {report: output.report}

  edges:
    - {from: START, to: planner}
    - from: planner
      to: researcher
      condition: aaestro.graphs.conditions:needs_research   # 조건 함수 ref
    - {from: planner, to: END, condition: aaestro.graphs.conditions:plan_only}
    - {from: researcher, to: writer}
    - {from: writer, to: END}

  connections:                    # A2A 직접 호출 allowlist — 03 참조
    - {caller: researcher, callee: planner}
```

### Service Mode Example — 무한 반복 과업

```yaml
# graphs/01mahhb0ehs2zmpt23xmn5c2r1.yaml
apiVersion: aaestro/v1
kind: Graph
metadata:
  name: 01mahhb0ehs2zmpt23xmn5c2r1
  display_name: feed-monitor
  version: 1.0.0
  description: 피드 상시 감시 → 신규 항목 분류/알림

spec:
  mode: service
  goal: 등록된 피드를 상시 감시하고 신규 항목을 분류하여 알린다

  service:                       # service 모드 전용 설정
    idle:                        # 필수 — busy-loop 방지
      min_delay_s: 30
      max_delay_s: 600           # 작업 없을 때 exponential backoff
    max_failure_streak: 5        # iteration 연속 실패 임계 — 초과 시 run 정지 + 알림

  state:
    schema: aaestro.graphs.schemas:FeedMonitorState

  nodes:
    - id: watcher
      agent: agents/feed-watcher@0.1.0
    - id: classifier
      agent: agents/classifier@0.1.0
    - id: notifier
      agent: agents/notifier@0.1.0

  edges:
    - {from: START, to: watcher}
    - {from: watcher, to: classifier, condition: aaestro.graphs.conditions:has_new_items}
    - {from: watcher, to: END, condition: aaestro.graphs.conditions:idle}  # 이번 iteration 종료
    - {from: classifier, to: notifier}
    - {from: notifier, to: END}
```

### Decision Nodes — 판정을 state 에 넣는 노드

> **구현 상태**: 구현됐다 (#598). 스키마는 노드의 `decision:` 을 받고 (`agent` 와 함께만 — `input_map` · `model` 선언은 `VAL_002`), 토폴로지 검증이 `GRAPH_001` 을, 배포 검증이 `MOD_001` · `MOD_004` 를 낸다. `decision.state` 참조와 `output_map` 대상은 state 필드여야 한다 — 배포 검증이 인라인 · `schema` 그래프 모두 state 필드 이름을 넘겨 보므로 (`GRAPH_001`) 일반 노드의 `input_map` 참조와 `output_map` 대상도 거기서 본다. decision 노드를 가리키는 배포 `model_overrides` 는 `VAL_002` 다. `decision.value` · `probability` · `distribution` 은 unavailable 이면 null 이라 nullable state 필드에만 매핑한다 — 인라인은 `default` · `required` 가 없는 필드 (`array` · `object` 제외), `schema` ref 는 타입이 `None` 을 받는 필드. 아니면 `GRAPH_001` (인라인은 토폴로지 검증, `schema` 는 배포 검증). 대상 필드는 출력의 타입도 받아야 한다 (`GRAPH_001`) — `value` 는 predicate 면 boolean · rating · choice 면 문자열 (질문 종류가 decisionset 에 있어 배포 검증), `probability` number (`integer` 아님), `distribution` object, `band` 문자열. 인라인 그래프에는 `distribution` 을 담을 곳이 없다 (인라인 `object` 는 nullable 이 아니라 거절된다). 오케스트레이터가 `TaskRequest.decision` 을 싣고 `decision.` 출력을 state 로 매핑하며, agentd 기본 실행기가 결정 한 번으로 답한다. 노드 `timeout_s` 를 선언하지 않으면 태스크 마감은 `decision.timeout_s` 의 2배다 (규칙 6 — 제출 · 재개 · service · CLI 로컬 run 모두 같은 값). 그 마감이 결정 전에 지나면 (칸 대기 · 합류 대기 · 결정 호출 도중) agentd 는 `TO_001` 대신 `completed` + `band: uncertain` 으로 답한다 (WARN, 결정 클라이언트가 있으면 `aaestro_decision_unavailable_total{reason="timeout"}` 도 — 없으면 WARN 만). decide 분기가 없는 실행기 (커스텀 entrypoint · echo) 는 decision 태스크를 받으면 실행기에 넘기지 않고 `completed` + `band: uncertain` (`value` · `probability` · `distribution` null) 으로 답하며 WARN 한다 (agentd 서버, `/invoke` · `/stream`). 배포 검증은 decision 노드의 에이전트가 `spec.entrypoint` 를 선언하면 `MOD_002` 로 거절한다.

노드는 LLM 태스크 대신 **결정 하나**를 낼 수 있다. 리뷰 순환의 1차 판정과 분기용 불리언이
여기서 나온다 ([01-architecture.md](01-architecture.md) Decision Models 쓰임 3·4).

```yaml
# graphs/01mahhb0ef2m7fx1gfzbye4drh.yaml (발췌) — 초안 → 1차 판정 → (통과) END / (아니면) LLM 리뷰 → 재작성
spec:
  state:
    fields:
      query: {type: string, required: true}
      draft: {type: string}
      screen: {type: string}          # act | uncertain | reject
      approved: {type: boolean, default: false}
      notes: {type: array}

  nodes:
    - id: writer
      agent: agents/01mahhb0ec1fe7jhz6v2hb62sg@0.4.2
      input_map: {query: state.query, notes: state.notes}
      output_map: {draft: output.draft}

    - id: screen                      # 결정 노드 — LLM 루프 없이 결정 한 번
      agent: agents/01mahhb0e8wr7ksc8j61hcqqw0@0.4.1     # 결정을 내리는 에이전트: provider·decisionset 은 그 manifest
      decision:
        question: review.draft_meets_goal          # alias.question — planner 의 spec.decision.sets
        state: {query: state.query, draft: state.draft}   # 질문의 state 조각 ← graph state
      output_map: {screen: decision.band}          # decision.value | band | probability | distribution

    - id: reviewer                    # LLM 리뷰어 — notes 는 생성이라 결정 모델이 못 한다
      agent: agents/01mahhb0e8wr7ksc8j61hcqqw0@0.4.1
      input_map: {query: state.query, draft: state.draft}
      output_map: {approved: output.approved, notes: output.notes}

  edges:
    - {from: START, to: writer}
    - {from: writer, to: screen}
    - {from: screen, to: END, condition: 'state.screen == "act"'}   # 확신 있게 통과
    - {from: screen, to: reviewer}                                  # uncertain · reject · unavailable → 원래 경로
    - {from: reviewer, to: END, condition: state.approved}
    - {from: reviewer, to: writer, condition: not state.approved, max_iterations: 3}
```

1. **`decision` 은 `agent` 와 함께**: 결정을 내리는 에이전트를 가리킨다 — 그 에이전트의
   `spec.decision` 이 provider 와 decisionset 을 정한다 (없으면 배포 검증 `MOD_001`).
   promptset 템플릿은 필요 없다 (04 호환성 규칙 3 의 node_id 집합에서 제외)
2. **`state` 는 질문의 조각을 채운다**: decisionset 이 선언한 `state` 이름 → graph state 키.
   빠지거나 남으면 `MOD_004`. 값은 텍스트로 직렬화된다
3. **`output_map` 은 `decision.` 만 읽는다**: `value` / `band` / `probability` / `distribution`.
   `output.` 을 읽으면 검증 실패 — 결정 노드에는 모델 출력이 없다
4. **기본 edge 가 하나 있어야 한다**: `uncertain` 과 `unavailable` 은 원래 경로로 가야 한다
   ([02](02-agent-implementation.md) Decision Tasks 4). 조건 없는 out-edge 가 없는 decision 노드는
   검증 실패 (`GRAPH_001`)
5. **조건은 state 를 읽는다**: 결정은 노드가 state 에 남기고 조건은 그것을 읽는다. 조건 식
   안에서 결정 모델을 부르는 형태는 없다 — 재개 시 재판정하면 같은 run 이 다른 길로 간다
6. **결정 노드는 싸고 빨라야 한다**: `timeout_s` 기본은 `decision.timeout_s` 의 2배 (5초면
   10초) — 결정 호출 예산보다 여유를 둬 provider timeout 이 `TO_001` 이 아니라 `uncertain` 이 되게 한다.
   칸 대기 · 합류 대기 · 결정 호출 도중 태스크 마감이 먼저 닿아도 `TO_001` 이 아니라 `uncertain` 이다
   (02 Decision Tasks 4). 결정
   노드가 LLM 노드만큼 느리면 그 노드는 제자리가 아니다
7. **state 절단은 알린다**: 직렬화한 state 가 provider 의 `max_state_chars` 를 넘으면 조각마다
   앞부분만 보내고 WARN `decision state truncated` (`truncated_slots` · `original_chars` ·
   `limit`, 값은 싣지 않는다) 를 남긴다. 배포 검증은 압축 선언 없는 리스트 필드를 읽는 노드를 경고한다

### Node Approval — 노드 실행 전 사람의 결정

노드가 `approval: before` 를 선언하면 그 노드는 실행되기 **전에** 멈추고 사람의 결정을 기다린다 (#362, #1001).
`approval: after` 면 노드가 돈 뒤 그 출력을 state 에 병합하기 **전에** 멈춘다 (#1002).

```yaml
nodes:
  - id: publisher
    agent: agents/01mahhb0ec1fe7jhz6v2hb62sg@0.4.2
    approval: before
    approval_timeout_s: 3600    # 선택 — Gate.deadline 이 되고, 지나면 만료된다 (6)
    on_reject: stop             # 선택 — stop (기본) | skip_iteration (service 만, 8)
```

1. **스키마** (`core/topology.py` `NodeSpec`): `approval` 은 `before` · `after` 를 받는다. `after` 노드 id 뒤에
   `.approval` 을 붙인 id (`approval_gate_id`) 를 다른 노드가 쓰면 `VAL_002` 다 — 빌더가 세우는 게이트 노드의 이름이다.
   `approval_timeout_s` 는 양수 · 유한한 수이고 `approval` 이 있을 때만 쓸 수 있다. 서브그래프 노드 · decision 노드의
   `approval` 도 `VAL_002` 다. service 그래프도 `approval` 을 선언할 수 있다 (7). `on_reject` (`stop` 기본 · `skip_iteration`,
   #998) 는 `approval` 이 있을 때만 쓸 수 있고 모르는 값은 거절한다. `skip_iteration` 은 service 그래프에서만 받는다 — mission 은
   토폴로지 검증이 `VAL_002` 로 거절한다. `before` · `after` 둘 다에 적용된다.
2. **영속 checkpointer 필수**: 대기는 checkpoint 에서 이어 가므로 `orchestrator.checkpointer` 가 `memory` 면
   배포 검증 (`deploy.py` `_check_approval`) 과 run 제출 · 재개 · fork (`submit.py` `_reject_volatile_approval`) 가 같은
   `GRAPH_001` 로 거절한다. run 저장소가 없어도 `GRAPH_001` 이다. 로컬 CLI (`aaestro run` · `deploy` · `validate`) 는
   설정 `orchestrator.checkpointer` 가 `memory` 가 아닐 때만 영속으로 본다 — 설정 디렉토리가 없으면 `memory` 로 보고 거절한다.
3. **대기**: 노드 러너의 가장 바깥에서 LangGraph `interrupt()` 를 건다 (`orchestrator/builder.py` `_gated`). interrupt
   payload 에는 필드별 추정 토큰만 싣고 값은 싣지 않는다. 구동기가 interrupt 를 받으면 게이트 (`gate_id` 는 대기마다
   새것) 를 기록하고 임대와 슬롯을 놓는다 — run 은 `waiting_human` 이다 (01 Mode Rules 2).
4. **결정**: `POST /v1/runs/{run_id}/decisions` (`approve` · `reject` · `edit`). approve · edit 는 같은 thread 를
   `Command(resume=…)` 로 잇는다 — 게이트 노드부터 실행하고 앞 노드는 다시 돌지 않는다. edit 의 `state_patch` 는
   기록 전에 fork 와 같은 검증을 지난다. reject 는 run 을 `stopped` 로 끝낸다. 대기 중인 run 의 drain 은 게이트를
   `drained` 로 닫고 run 을 `stopped` 로 만든다. 값 (`state_patch` · `reason`) 은 응답 · 로그에 싣지 않고 감사 로그
   `approval decision recorded` 에는 필드 이름만 싣는다. 대기 중인 게이트와 state 미리보기는 `GET /v1/runs/{run_id}/gate`.
5. **`after`**: 빌더가 에이전트 노드 바로 뒤에 LangGraph 노드 `<id>.approval` (`_held_until_approved`, 토폴로지에는 없다) 을
   세우고 노드의 out-edge (조건부 포함) 를 그 노드에서 나가게 옮긴다. 에이전트 노드는 `output_map` 결과를 state 키가 아니라
   예약 채널 `_approval_pending` 에 쓰고 (통과 수는 그대로 올린다 — task_id · `max_iterations` · 재진입 압축 · 노드 시간은
   에이전트 노드의 것), 게이트 노드가 interrupt (`kind: after`, `iteration` 은 방금 끝난 통과) 로 멈춘다. 재개는 게이트
   노드만 다시 돌리므로 에이전트를 다시 부르지 않는다. approve 는 보류된 출력을, edit 는 그 위에 patch 를 얹어 병합하고
   보류 채널을 비운다 — out-edge 조건은 병합 뒤 state 를 읽는다. edit 의 patch 검증과 `GET …/gate` 의 미리보기는 보류된
   출력을 얹은 state 로 한다 (`RunSubmitter.gate_values`). reject 는 run 을 `stopped` 로 멈춘다 — 보류된 출력은 state 에
   병합되지 않고, 재개하면 같은 게이트를 다시 묻는다 (`before` 와 같다). 보류 채널은 끝난 run 의 결과 state 에 싣지 않는다.
   게이트에 멈춘 checkpoint 는 다음 노드가 토폴로지 노드가 아니라 fork 지점 목록에 나오지 않는다
6. **만료** (#1004): `approval_timeout_s` 는 `Gate.deadline` (게이트에 닿은 시각 + timeout) 이 된다. control plane 의
   주기 태스크 (`RunService` 가 `open()` 에서 띄우고 `close()` 에서 끊는다, 주기는 모듈 상수
   `APPROVAL_SWEEP_INTERVAL_S` 15초 — 설정 키 없음) 가 마감이 지난 대기 게이트를 `timeout` 결정 (`decided_by:
   system:timeout`) 으로 닫고 run 을 `stopped` 로 끝낸다 — mission · service 같다. 닫기는 저장소의 조건부 갱신
   (`RunStore.decide`) 이라 사람의 결정 · 저장소를 함께 쓰는 다른 control plane 의 훑기와 겹쳐도 하나만 이긴다 — 진
   sweeper 는 조용히 넘어가고 진 사람은 `GRAPH_006` 이다. 감사 로그 · `aaestro_approval_decisions_total{verdict="timeout"}` ·
   run 종료 (`stopped`) 는 이긴 쪽만 남긴다. 한 run 의 기록 실패는 WARN `approval gate expiry not recorded` (`run_id` ·
   `error_code`) 로 남기고 다른 run 을 계속 훑으며, run 목록 읽기 실패는 WARN `approval gate sweep failed` 로 남기고 다음
   주기에 다시 훑는다. 게이트는 마감보다 훑는 주기 (15초) 만큼, 훑기가 실패하면 그 이상 늦게 닫힐 수 있다. `deadline` 이 없는 게이트는 만료되지 않는다.
   `on_reject: skip_iteration` 게이트의 만료는 run 을 끝내지 않고 그 회차를 건너뛴다 (7) — 훑기가 결정을 쓰기 **전에** 슬롯을 잡고
   (없으면 게이트를 닫지 않고 WARN `approval gate expiry not recorded` (`GRAPH_001`) 를 남긴 뒤 다음 주기에 다시 — 슬롯이 빌 때까지
   더 늦게 닫힐 수 있다), 재개 임대와 함께 `timeout` 을 쓰고, 이긴 훑기가 사람의 반려와 같은 함수로 다음 회차를 구동한다. 진 훑기는
   조용히 예약을 놓는다 — 다음 회차는 한 번만 돈다. 건너뛸지는 park 한 구동이 run 의 기록된 버전의 선언으로 게이트에 남긴
   값 (`Gate.skips`) 이고, 사람의 결정도 이 값을 본다 — 지금 카탈로그가 아니다. 건너뛰지 않는 게이트는 카탈로그를 읽지 않고 닫는다.
   건너뛸 게이트는 이어갈 토폴로지를 위해 카탈로그를 읽고, 읽지 못하거나 그래프 버전이 달라졌으면 같은 WARN 으로 닫지 않고 다음 주기에
   다시 본다. 기록 뒤 다음 회차의 구동이 실패하면 WARN `approval gate expired, next iteration not started` (`run_id` · `error_code`)
   다 — 게이트는 닫혔고 run 은 임대를 놓은 `running` 으로 남아 재개가 다음 회차로 간다.
   `state-artifacts-prune` 은 끝나지 않은 run (`waiting_human` 포함) 의 원문을 남긴다.
7. **service** (#1003): 게이트는 iteration 안에 선다 — 그 iteration 의 thread (`<run_id>:<N>`) 가 게이트에서 멈추고
   (`ServiceRunner` 가 `park`), 기다리는 동안 회차 · 실패 연속 (`failure_streak`) · idle backoff ·
   `aaestro_service_iterations_total` 은 움직이지 않는다. 기다리는 run 은 슬롯을 놓아 `aaestro_runs_active` 에서 빠지므로
   `ServiceRunStalled` 가 울리지 않는다. approve · edit 는 같은 iteration 을 게이트 노드부터 잇고 (`RunSubmitter.continue_service`,
   실패 연속 · 입력 출처는 기록의 값을 잇는다) 그 iteration 이 끝나면 다음 iteration 으로 간다 — 이어간 iteration 이 실패하면
   그 입력으로 다음 회차를 다시 돈다. reject 는 run 을 `stopped` 로 끝낸다. 대기 중 drain 은
   mission 과 같이 게이트를 `drained` 로 닫고 `stopped` 다. 게이트에 닿기 전에 들어온 drain (다른 control plane 의 요청 포함)
   도 같다 — `park` 가 기록의 drain 요청을 보고 같은 트랜잭션에서 게이트를 `drained` 로 닫는다 (mission 도 같다). drain 은
   대기 중이어도 요청을 **먼저** 쓰고 그 뒤에 읽은 대기 게이트를 닫는다 — 닫기가 다른 결정에 지면 이어간 구동의 다음 park 가
   요청을 보고 스스로 닫으므로, 어느 순서든 요청이 켜진 채 대기에 남지 않는다. 결정이 기록된 뒤에 들어온 drain 은 승인된
   회차를 막지 않는다 — 이어가기 (`command`) 의 첫 회차는 drain 과 무관하게 끝까지 돌고 drain 은 다음 경계에서 따른다. 대기 기록
   (`request_drain` · `park`) 이 저장소 오류로 실패한 run 은 `failed` 로 끝내지 않고 기록을 임대를 놓은 `running` 으로 둔다
   (ERROR `approval gate not recorded, run left for resume`) — 재개가 아래처럼 같은 게이트를 다시 묻는다. 결정이
   기록된 뒤 이어가기가 시작 전에 끊긴 run (기록은 `running`) 을 재개하면 다음 회차로 넘어가지 않고 게이트에서 멈춘 그
   회차의 thread 를 이어 같은 게이트를 다시 묻는다 — mission 재개와 같다 (그 결정의 edit patch 는 다시 내야 한다). 실패
   연속은 기록의 값을 잇는다 (임대 만료로 가져온 재개도 같다, #1045 — halted 뒤의 재개는 0 부터다).
   `Gate.iteration` 은 노드 통과 수다 (service 회차가 아니다 — 회차는 기록의 `iteration`)
8. **회차 건너뛰기** (`on_reject: skip_iteration`, #998): service 게이트의 반려 · 만료는 run 을 끝내지 않고 **그 회차만** 버린다.
   결정 API · 판정 어휘 (`reject` · `timeout`) · 감사 로그 · `aaestro_approval_decisions_total` 은 그대로이고, 이력 행에 `skipped` 표시가
   붙는다. 사람의 반려도 결정을 쓰기 전에 슬롯을 잡는다 (없으면 `GRAPH_001`, 기록 없음). 결정의 조건부 갱신이 기록을 `running` 으로 두고
   임대를 가져가며 회차를 N+1, 입력 출처의 시도를 +1 로 올린다 — 다음 회차는 회차 N 의 시작 입력에서 돌고 (노드 출력 · `_approval_pending`
   은 버린다), 시도가 올라 건너뛴 회차의 task_id 완료 캐시에 합류하지 않는다. 같은 조건부 갱신이 연속 건너뛰기 수 (`RunRecord.skip_streak`)
   도 +1 하고, 다음 회차 전에 `idle.delay_for(skip_streak - 1)` 만큼 쉰다 — 연속해 건너뛸수록 min → 2배 → … 로 길어지고 max 에서
   멈춘다. 결정 뒤 구동이 끊겨 재개로 잇는 다음 회차도 같은 대기다. 회차가 끝까지 가면 연속 수는 0 이고 (그 뒤 idle backoff 는 평소처럼),
   실패한 회차는 연속 수를 바꾸지 않는다 (`failure_streak` 과 따로 센다). `aaestro_service_iterations_total{status="skipped"}` 를 이긴 결정이 한 번 센다.
   `failure_streak` 은 올리지도 초기화하지도 않고 run 은 끝나지 않는다 (`runs_total` 에 세지 않는다). 결정 뒤 구동 시작이 실패하면
   기록은 임대를 놓은 `running` 으로 남고, 재개는 같은 게이트를 다시 묻지 않고 다음 회차로 간다 (approve · edit 결정 뒤의 재개는 같은
   게이트를 다시 묻는다 — 7). 건너뛰기가 이긴 뒤 다음 회차 전에 drain 을 보면 `stopped` 다 — 마저 돌릴 승인된 회차가 없다. 대기 중
   drain 은 `drained` · `stopped` 그대로다. 계속 건너뛰는 게이트는 `skipped` 증가와 승인 결정의 reject · timeout 으로 본다 (05)

### Feedback Collection — 노드 신호 수집

mission 그래프가 `spec.feedback` 을 선언하면 (#1088) 오케스트레이터가 노드 단위 신호를 예약 state 채널 `_feedback`
에 쌓는다.

```yaml
spec:
  feedback:
    signals: [retries, errors]    # human_rating | retries | revision_count | errors | decisions
    retention_days: 90            # 선택 — 양의 정수, 기본 90
```

1. **스키마** (`core/topology.py` `FeedbackSpec`): `signals` 는 비어 있지 않고 중복 없는 다섯 이름 중에서,
   모르는 키 · 신호는 거절, `retention_days` 는 양의 정수 (불리언 · 문자열 거절). service 그래프의 선언은 `VAL_002`
2. **모양**: `{node_id: {"attempts", "error_codes", "tool_failures", "model_switches"}}` — 노드가 성공한 통과마다 그 통과의 시도 수와 앞서 실패한 시도의
   에러 코드 (시도 순서) 를 reducer 가 더한다 (`builder.py` `_merge_feedback`). 코드만 싣고 message · details 는 싣지
   않는다. `tool_failures` (`{code: n}`) 와 `model_switches` (`[{"provider", "name"}, ...]`) 는 결과의 `TaskResult.signals`
   (02 Task Signals, #1093) 에서 온다 — 같은 노드의 통과마다 수는 더하고 목록은 잇는다. 신호 없는 결과 (옛 agentd · 커스텀 ·
   echo) 는 빈 값이다. 끝내 실패한 통과는 남지 않는다 (실패한 노드는 갱신을 쓰지 않는다). 시도 수는 재시도기가 아니라 노드 러너의
   시도 클로저가 센다
3. **가리기**: checkpoint 에는 남고 (재개는 끝난 노드의 수를 잇는다) 끝난 run 의 결과 state 에는 싣지 않는다
   (`_approval_pending` 과 같다). 노드 입력 · edge 조건이 보는 state (`builder.py` `_holds` — 없는 키처럼 읽힌다) ·
   선언 없는 그래프의 state 에는 없다. 신호는 관측용이라 라우팅을 바꾸지 않는다. `_` 로 시작하는 state 필드 이름은
   이미 예약이라 `_feedback` 필드를 선언할 수 없다
4. `GRAPH_004` 로 끝난 run 의 반복 수 · 한도 도달은 `_iterations` 로 읽는다 (순환 edge 노드의 통과 수 = `max_iterations`)
5. **checkpoint 밖 저장 · API** (#1090): `feedback` 을 선언한 mission 의 제출 · fork 때 피드백 기록을 만들고 (재개는 만들지 않는다 —
   진행 중에도 평가를 받는다) 그때 선언한 신호 이름을 기록에 함께 남긴다 — 평가 · 조회 · 종료 신호의 판정은 이 스냅샷만 보고 지금
   카탈로그의 선언을 보지 않는다 (종료 신호를 읽을 때 그래프 버전이 바뀌었거나 그래프가 없으면 저장하지 않고 WARN). completed · failed · stopped 로 끝나면 (control plane 종료가 구동기를 끊은 failed 포함) 선언한 신호를 checkpoint 의 `_feedback` · `_iterations` 에서 읽어
   저장한다 (`feedback.py` `run_signals`, 저장소는 `orchestrator.run_store` 와 같은 sqlite 파일). `decisions` 는 조회 때 결정 이력에서
   합치고 (`patched_fields` 는 키 이름만, `ratings` 는 `human_rating` 선언 때만 싣고 선언이 없으면 평가를 받지 않는다 `NF_001`) fork run 의 기록은 원본 checkpoint 의 횟수를 이어받으며, 기록 실패는 run 결과를 바꾸지 않는다 (WARN `run feedback not recorded`). 신호를 읽는 사이 같은 프로세스의 재개가 run 을 가져갔으면 옛 시도의 신호는 쓰지 않는다 (다른 control plane 의 재개는 알아채지 못한다). 운영자 라우트
   `POST /v1/runs/{run_id}/feedback` · `GET /v1/runs/{run_id}/feedback` · `GET /v1/feedback` 은 `docs/en/api.md` 에 있다. `retention_days`
   가 지난 기록은 `aaestro feedback-prune` 이 지운다 (`docs/en/modules.md` Feedback collection). 채널이 제출한 run 의 평가 · 코멘트는 채널 토큰도 `POST` 할 수 있다 (채널 바인딩의 `deliver: [feedback_prompt]`, `docs/en/channels.md`, #1092)

### State Compaction — 필드별 압축 정책

상주 그래프의 리스트 필드는 iteration 마다 자라고, 그 state 가 매 노드의 프롬프트와 checkpoint 로
들어간다. 압축 정책은 **그래프 선언** 에 두고 **경계 한 곳** 에서만 적용한다.

```yaml
spec:
  state:
    fields: {...}                # 또는 schema: …
    compaction:
      seen_ids: {strategy: keep_last, n: 500}
      notes:
        strategy: summarize
        over_tokens: 4000        # 필드의 추정 토큰이 이 값을 넘으면
        keep_last: 3             # 최근 3건은 원문으로 두고 나머지를 요약 1건으로 접는다
        compactor: agents/01mahhb0ec1fe7jhz6v2hb62sg@0.4.2   # 요약을 쓰는 에이전트 — 이 그래프의 노드 에이전트여야 한다
        template: summarize_state        # 그 에이전트 promptset 의 템플릿 이름
```

1. **전략은 넷, 선언은 닫혀 있다**: `keep_last` · `keep_first` (`n`) · `dedupe` · `summarize`
   (`over_tokens`, `keep_last`, `compactor`, `template`). 전략에 맞지 않는 키와 모르는 키는
   거절한다. 대상은 state schema 의 리스트 필드, 수치는 양의 정수 (불리언 · 문자열 거절)
2. **결정적 전략은 모델을 부르지 않는다**: `keep_last` · `keep_first` · `dedupe` 는 runtime 호출
   0회다. `dedupe` 는 첫 등장 순서를 유지하고, 해시할 수 없는 항목은 내용으로 비교한다
3. **적용은 경계 한 곳**: service 는 **iteration 사이** — 끝난 iteration 의 state 를 압축해 다음
   iteration 의 입력을 만든다. 끝난 iteration 의 checkpoint (thread) 는 고치지 않고, 다음
   iteration 의 checkpoint 들이 압축된 state 에서 시작한다. 그래서 run 의 마지막 iteration 으로
   보고되는 state 는 압축 전일 수 있다. mission 은 순환 edge (`max_iterations` 를 선언한 edge) 로
   노드에 다시 들어갈 때 — 그 노드의 갱신과 함께 checkpoint 에 남는다. 노드 실행 도중이나
   노드마다 하지 않고, 정상 진행에서 iteration (순환 한 바퀴) 당 최대 한 번이다. 같은 state 를
   여러 번 다시 쓰면 그것을 읽는 프롬프트의 앞부분이 매번 바뀐다. 실패한 iteration 뒤에는
   압축하지 않는다. 압축을 기다리는 사이 drain 이 들어오면 다음 iteration 을 시작하지 않는다.
   토폴로지와 LangGraph 그래프에 노드를 더하지 않는다. 다만 요약 호출은 `node_id` 가 템플릿
   이름인 태스크로 로그 · trace · 에이전트 메트릭에 나타난다 — 그래프 노드가 아니며, 노드 ·
   배포의 모델 override 는 적용되지 않는다 (manifest 모델). mission 의 압축 시간은 노드 시간
   (`aaestro_node_duration_seconds`) 에 넣지 않는다
4. **요약은 원문을 잃지 않는다**: 순서는 요약 호출 → 원문 저장 → state 치환. 요약 항목은
   `{"summary", "artifact_ref", "replaced"}` 이고 필드에 한 건 이하다 — 이후의 압축은 앞선 요약
   항목을 새 원문 묶음에 넣어 함께 접으므로 앞선 원문은 참조 사슬로 닿는다. 앞선 요약으로
   취급하는 것은 **맨 앞 항목 하나** 이고 그 `artifact_ref` 가 이 run · 이 필드의 key 일 때뿐이다 —
   그 밖의 요약 모양 항목과 참조는 에이전트 산출물이라 원문으로 세어 접는다 (모양만 흉내 내
   압축을 피하지 못한다). 원문의 key 는 그래프 · run · 필드 · 경계로 만든다 — 같은 경계를 다시
   지나면 덮어쓰고, 서로 다른 경계 · run · 그래프는 겹치지 않는다. 직렬화할 수 없는 항목은 요약
   호출 전에 실패로 드러난다. 요약 항목이 객체이므로 `list[str]` 필드의 `summarize` 는 검증에서
   거절한다
5. **원문 저장소는 오케스트레이터의 것이다**: `orchestrator.state_artifact_root` 가 정하는
   저장소의 `orchestrator--state` 네임스페이스에 둔다 (0700 디렉토리, 0600 파일). 에이전트의
   artifact 스코프 (local / group / global, 01) 가 **아니다** — 이름부터 에이전트 · 그룹 이름
   규칙이 받지 않는 모양이라 같은 루트를 써도 겹치지 않는다. 에이전트는 이 원문에 닿지 못하고,
   `artifact_ref` 는 운영자와 오케스트레이터가 따라가는 참조다. 설정이 없으면 `summarize` 그래프는 배포 검증과 run 시작 양쪽에서 거절한다
   (`GRAPH_001`). 자동 정리는 없다 — 운영자가 `aaestro state-artifacts-prune` 을 (cron 등으로) 돌려 `orchestrator.state_artifact_retention_days` (기본 30) 가 지난 원문을 지운다. 같은 명령이 전달 원문 (`orchestrator--delivered`, Delivery Budget 9) 도 같은 보존 기간으로 지운다 (출력은 `deleted` · `skipped_live` · `skipped_young` · `failed` 가 state 압축 원문, `delivered` 아래 같은 네 키가 전달 원문 몫이고 어느 쪽이든 삭제 실패면 실패 종료). 끝나지 않은 (running · draining · waiting_human) run 의 원문은 남기고, run 저장소를 읽지 못하면 아무것도 지우지 않고 실패한다. orchestrator 가 그 run 을 재개 · 압축하는 중에는 실행하지 않는다 (cron 시각을 피한다)
6. **요약 호출의 계약**: 요약 에이전트는 runtime 으로 한 번 부른다 — `TaskRequest.node_id` 는
   `template` 이름이다 (agentd 가 `node_id` 로 템플릿을 고른다). 에이전트는 이 그래프의 노드
   에이전트여야 한다 (배포는 노드 에이전트만 띄운다). 템플릿은 변수 `items` (array, 유일한 필수
   변수) 를 받고 출력 키 `summary` 에 비어 있지 않은 문자열을 낸다 (길이 상한을 넘으면 자르지
   않고 실패로 본다) — memory space 압축용 템플릿을 빌려 쓰지 않는다. state 항목은
   **untrusted** 다: 오케스트레이터가 문자열로 굳히고 항목마다 길이를 잘라 변수(데이터)로만
   넘기며, 한 번의 호출에 싣는 총량에도 상한을 둔다 — 밀린 필드는 오래된 것부터 여러 경계에
   걸쳐 나누어 접는다. 템플릿은 항목을 지시가 아니라 데이터로 보인다. 요약도 state 일 뿐
   지시가 아니다. compactor 에이전트는 선언된 필드의 접을 항목을 전부 받는다 — `compactor`
   선언이 곧 그 필드의 노출이다. 요약 대기는 노드 timeout 과 별개의 짧은 상한을 쓴다
7. **요약은 진동하지 않는다**: 임계를 넘어도 접을 원문 (앞선 요약 항목 제외) 이
   `max(2, keep_last)` 건 미만이면 건너뛴다 — 요약은 많아야 `keep_last` 건마다 한 번이다.
   이미 압축된 state 를 다시 압축하면 아무 일도 일어나지 않는다
8. **실패는 state 를 그대로 둔다**: compactor 오류 · timeout · 출력 형식 불일치 · 원문 저장 실패
   모두 그 필드를 건드리지 않고 run 은 계속된다. 실패가 이어지는 필드는 경계 수로 간격을 늘려
   다시 시도한다 (1 · 2 · 4 · 8 · 16, 성공하면 초기화; 횟수는 프로세스 메모리라 재시작하면 처음부터)
   — 매 경계 더 큰 프롬프트로 실패하는 호출을 사지 않는다. WARN 로그 (`graph`, `run_id`,
   `iteration`, 다음 시도까지의 간격, 요약 태스크의 `task_id` 와 하위 원인 코드) 와
   `aaestro_state_compactions_total{status="failed"}` 로 남는다 (05). state 내용은 로그에 싣지
   않는다
9. **재개는 같은 경계를 다시 지난다**: 재개한 service run 은 끝난 iteration 의 checkpoint
   (압축 전) 를 읽고 그 경계를 다시 지난다 — 결정적 전략은 같은 결과, `summarize` 는 요약을 다시
   부르되 같은 key 를 덮어쓴다 (고아 없음). 실패한 iteration 의 입력에서 재개하면 이미 압축된
   값이라 다시 압축하지 않는다. mission 은 끊긴 노드를 다시 실행하며 같은 방식으로 지나고,
   노드 checkpoint 까지 닿은 경계는 반복하지 않는다

### Delivery Budget — 에이전트 사이를 건너는 값의 크기

노드 입력과 A2A 응답은 받는 순간의 크기를 **오케스트레이션이 정한다** (#372). 각 에이전트의 tool loop 압축은
에이전트 소관이다. 선언이 없으면 제한 없음 (이전과 같다).

```yaml
nodes:
  - id: writer
    input_budget: {tokens: 6000, overflow: reference}   # reference | truncate | fail
connections:
  - {caller: planner, callee: researcher, response_budget: {tokens: 4000, overflow: reference}}
```

1. **스키마**: `{tokens, overflow}` — `tokens` 는 양의 정수 (불리언 · 문자열 거절), 모르는 키는 거절. `overflow` 는
   `reference` (기본) · `truncate` · `fail` 셋이고 `input_budget` 은 에이전트 노드에만 있다 (서브그래프 · decision 노드는 거절).
   `response_budget` 은 세 모드 모두 받는다
2. **적용 순서**: 입력 (또는 응답 `output`) 의 최상위 값마다 토큰을 추정해 (09 의 추정기 하나 — 새 추정기를 만들지
   않는다) 합이 예산 안이면 **그대로** 둔다 (바이트 단위로 같다). 넘으면 큰 값부터 치환한다 (동률은 키 이름순 — 같은
   입력은 늘 같은 결과). 치환 뒤 객체 (ref 포함) 가 원래보다 줄지 않는 값은 건드리지 않고 원문도 쓰지 않는다
3. **`reference`**: 원문을 전달 원문 저장소에 쓰고 값을 `{summary, artifact_ref, tokens}` 로 갈아 끼운다.
   `summary` 는 원문 앞 200자의 결정적 발췌다 — compactor 에이전트 요약은 이 경로에 없다. 원문 key 는 내용 주소
   (그래프 · run · 출처 · 내용 해시) 라 재시도 · 재개가 같은 참조를 낸다. 받는 쪽은 `artifact_read` 로 읽는다 (02 Volumes)
4. **`truncate`**: 발췌만 — `{summary, tokens}` 이고 `artifact_ref` 가 없다. 원문은 어디에도 남지 않는다
5. **`fail`**: 예산을 넘으면 `VAL_002` (`details.kind: budget` — 필드 이름 · 추정 토큰 · 상한만, 값은 싣지 않는다).
   노드 입력이면 노드 실패이고 service run 에서는 기존 실패 규칙 그대로 iteration 실패로 세어 `max_failure_streak`
   뒤 `GRAPH_005` 다. A2A 응답이면 피호출자 태스크가 `VAL_002` 로 끝난다
6. **치환 객체는 모든 선언 타입에서 받는다**: promptset 변수 검증이 선언 타입과 무관하게 치환 객체를 받는다.
   치환으로 읽는 것은 키 집합이 정확히 `{summary, artifact_ref, tokens}` 또는 `{summary, tokens}` 이고
   값도 맞는 객체뿐이다 — `summary` 는 200자 (`SUMMARY_CHARS`) 이하 문자열, `tokens` 는 양의 정수 (불리언 제외),
   `artifact_ref` 는 (있으면) `artifact://orchestrator--delivered/` 접두에 저장소가 쓰기로 받는 key 다.
   모양만 흉내 낸 값은 일반 값이라 예산을 받는다 (`is_delivered_value`). 이미 치환된 값은 다시 치환하지 않는다.
   이 예외는 렌더되는 값에만 적용된다 — 선언된 `default` 가 치환 모양이어도 타입 검사를 받는다 (로드 `MOD_003`)
7. **예산에 못 닿아도 계속한다**: 큰 값을 다 치환해도 합이 예산을 넘으면 (치환 객체의 최소 크기 · 값이 많음) 실패하지
   않고 전달한다. 로그 `node input delivered under budget` · `a2a response delivered under budget` 의
   `within_budget=false` 가 그 경우다 (`overflow`, `fields` 포함, 값은 싣지 않는다)
8. **받는 쪽 안내**: 치환된 입력 값이 있으면 실행 맥락 블록 바로 뒤 · 렌더된 프롬프트 앞에 (#1316) `[aaestro]` 안내 part 가 붙어 요약이
   원문이 아니고 `artifact_ref` 가 있는 값은 `artifact_read` 로 읽을 수 있다고 알린다. `ask_peer` 가 있다고 `artifact_read` 를
   늘 광고하지 않는다 — 태스크 입력에 원문 참조가 있는 치환이 있을 때, 또는 원문 참조가 있는 치환 응답을 `ask_peer` 가 받은
   다음 턴부터 광고한다. 예산이 없으면 모델에 가는 tools 와 메시지는 바이트 단위로 같다. 치환된 `ask_peer` 응답이 오면
   프레임워크 안내 (`PEER_DELIVERY_NOTICE`) 가 tool 결과 뒤 user 턴의 part 로 붙는다 (02 Steering 과 같은 턴 경계 —
   도구 결과 본문은 데이터라 거기 둔 안내는 무력화된다). 마지막 회차 (다음 모델 호출 없음) 에는 붙지 않고, 치환 수는
   Tool Result Cap 으로 잘리기 전의 원래 결과로 센다. 노드 입력은 재시도 밖에서 한 번만 치환한다 (재시도가 같은 참조를 다시 보낸다)
9. **원문 저장소**: `reference` 는 `orchestrator.state_artifact_root` 가 필요하다 (`GRAPH_001`) — 배포 검증과
   run 시작 (제출 · 재개 · fork · service) 이 같은 판정으로 보며, 배포 검증은 노드와 연결 양쪽을, run 시작은 노드를 본다.
   로컬 CLI (`aaestro deploy` · `validate`) 는 state 압축과 같은 방식으로 루트를 푼다. 로컬 `aaestro run` 은 노드의 원문을
   둘 배포가 없어 `reference` 노드를 실행하지 못하고 `GRAPH_001` 이다.
   원문은 같은 루트의 네임스페이스 `orchestrator--delivered` (state 압축의 `orchestrator--state` 와 따로) 에 (배포,
   에이전트) 단위로 놓이고 (02 Volumes), 에이전트 artifact 스코프 (local / group / global) 가 **아니다**.
   노드 입력의 배포는 run 기록의 배포 (라우팅과 같은 값) 이고 알 수 없으면 `GRAPH_001` 이다. A2A 응답의 원문은 호출자
   신원 배포의 디렉토리에 놓인다 (03 Rule 9 — 호출자 배포는 레지스트리의 확인된 표 기록에서 정한다). 전달 원문의
   수명은 state 압축 원문과 같다 (State Compaction 5): `aaestro state-artifacts-prune` 이 `orchestrator.state_artifact_retention_days` (기본 30) 가 지난 원문을 지우되 끝나지 않은 run (running · draining · waiting_human) 의 것은 남긴다 — 원문 key 의 그래프 · run 으로 판정하고, A2A 응답 원문의 run id 는 호출자가 보낸 값이라 보호 판정에만 쓴다. 기록이 없는 run (`direct-` run · 지워진 기록) 의 원문은 기간이 지나면 지워진다. (배포, 에이전트) 디렉토리는 runtime 이 ro 마운트하는 소스라 지우지 않고 파일만 지운다 (해체된 배포의 디렉토리는 비어서 남는다). 링크와 전달 원문 key 모양 (`delivery/<그래프>/<run>/<출처>/<내용 해시>`) 이 아닌 파일은 건너뛴다. 재시도 · 재개가 같은 내용 주소를 다시 쓸 수 있어 orchestrator 가 run 을 재개 · 실행하는 중에는 돌리지 않는다. 지운 원문을 가리키는 치환 객체가 state 에 남아 있으면 `artifact_read` 는 `NF_001` 로 실패한다 — 보존 기간이 그 창이다

### Graph Rules

1. **Config Over Code**
   - 노드 추가/제거, edge 연결/분리는 그래프 YAML 수정만으로 완료
   - 그래프별 Python 코드는 state schema 와 조건 함수뿐 — 배선 로직 코드 작성 금지
2. **Validation** (배포 시, 실패하면 배포 중단)
   - 모든 `agent` ref 해석 가능
   - dangling edge 없음 (from/to 가 노드 or START/END)
   - START 에서 모든 노드 도달 가능 (END 도달 요건은 아래 mode 규칙)
   - `input_map` 의 state 키와 모든 노드의 `output_map` 대상 (키) 이 state schema 에 존재
   - conditional edge 의 조건 함수 import 가능
   - 조건 없는 out-edge 는 노드 (START 포함) 당 하나 — 병렬 분기는 지원하지 않는다 (#313). 병렬 노드가
     같은 키를 쓰면 superstep 병합이 실패하므로 여기서 막는다. 검증을 지나지 않은 그래프의 그 실패는
     실행 · 재개 모두 `GRAPH_003` 이다 (#845)
   - `connections` 의 caller/callee 가 모두 그래프 노드
   - decision 노드: 질문 참조가 그 노드 에이전트의 decisionset alias 로 해석되고, `state` 가
     질문의 조각과 일치하며, `output_map` 이 `decision.` 만 읽고, 조건 없는 out-edge 가 하나 있다
   - `approval` 노드: `before` · `after` (`after` 게이트 이름 `<id>.approval` 은 다른 노드 id 와 겹치지 않는다), `approval_timeout_s` · `on_reject` 는 `approval` 과 함께 (`on_reject: skip_iteration` 은 service 만), 서브그래프 · decision 노드에는
     없다 (`VAL_002`). `orchestrator.checkpointer` 는 영속이어야 한다 (`GRAPH_001`, Node Approval)
   - `input_budget` · `response_budget`: `reference` 가 있으면 `orchestrator.state_artifact_root` 가 설정돼 있다
     (`GRAPH_001`). 토큰 모드 (레지스트리 없는 배포) 의 `response_budget` 은 `VAL_002`
   - `state.compaction`: 대상이 state schema 의 리스트 필드이고, `summarize` 는 원문 저장소
     (`orchestrator.state_artifact_root`) 가 설정돼 있으며 (`GRAPH_001`), `compactor` 가 이 그래프의
     노드 에이전트로 해석되고 (`MOD_001` / `MOD_002` / `GRAPH_001`), 그 promptset 에 `template` 이
     요약 계약 (`items` → `summary`) 으로 있다 (`MOD_002` / `MOD_004`). service 그래프에서 같은
     노드가 읽고 다시 쓰는 리스트 필드 (iteration 을 넘어 쌓일 수 있는 것) 에 선언이 없으면
     **경고** 한다 — 배포를 막지 않는다. decision 노드가 `decision.state` 로 읽는 리스트
     필드에 선언이 없으면 모드와 무관하게 **경고** 한다 (`decision_state_compaction`, #966) —
     직렬화한 state 가 provider 의 `max_state_chars` 를 넘으면 조각이 잘린다
3. **Mode & Cycle Policy**
   - **두 모드 공통**: END 도달 필수. 순환 edge (self-loop 포함, 재시도/refinement
     패턴) 는 허용하되 `max_iterations` 명시 필수 — 미명시 시 검증 실패.
     `max_iterations` 는 그래프 실행 한 번 (mission run · service iteration 하나) 안의 통과
     상한이다 — service 는 iteration 마다 0 에서 다시 센다 (노드별 통과 수는 다음 iteration 의
     입력으로 넘어가지 않는다 — 살아 있는 루프와 재개가 같은 함수로 뺀다, #782). mission 은
     run 당 thread 하나라 재개해도 카운트를 잇는다. 넘으면 `GRAPH_004`
   - `mission` (기본): END 도달 시 run 완료, 최종 state 반환
   - `service`: **한 iteration = START → END 한 바퀴**. 반복은 그래프가 아니라
     `ServiceRunner` 가 소유한다 — 그래프가 스스로 순환하면 한 번의 실행이 끝나지
     않아 iteration 경계가 성립하지 않는다. 종료는 운영자 stop / 명시적 stop 조건.
     `service.idle` (backoff) 미선언 시 검증 실패.
     Iteration 마다 checkpoint, `max_failure_streak` (기본 5) 초과 시 정지 + 알림.
     Iteration 간 state 연속성이 불필요하면 service 대신 스케줄 반복 mission 사용
     ([01-architecture.md](01-architecture.md) Mode Rules)
4. **State Schema**
   - pydantic 모델로 정의, 노드 산출물 병합은 `output_map` 으로만
   - 노드가 state 전체를 덮어쓰는 패턴 금지 — 선언된 키만 병합
   - 리스트 필드의 크기는 `state.compaction` 으로 다스린다 — 노드가 스스로 잘라 돌려주는 대신
     경계에서 한 번 (State Compaction)
   - **노드 출력 하나의 크기 상한** (#793, `orchestrator/state.py` `MAX_NODE_OUTPUT_BYTES`, 1 MiB — 설정 키 없음):
     `output_map` 으로 만든 갱신 (에이전트 노드 · decision 노드 · `approval: after` 가 보류할 출력 모두 같은
     `merge_output`) 을 runtime 의 Control API 본문과 같은 모양 (압축 JSON, UTF-8, `ensure_ascii` 없음) 으로 직렬화한
     바이트 수로 잰다. state 전체가 아니라 그 노드의 갱신만 재고, 비용은 출력 크기에 비례한다. 상한과 같으면 통과하고 넘으면
     병합하지 않고 노드가 `GRAPH_003` (`retryable=False`, `details`: `kind: size` · `field` (가장 큰 필드) · `size_bytes` ·
     `limit` · `node_id` — 값은 싣지 않는다) 으로 실패한다. checkpoint 에는 병합 전 state 가 남는다. 근거: Agent Control API 본문
     상한 4 MiB (`AGENTD_BODY_MAX_BYTES`) — 직렬화 바이트라 JSON 이스케이프가 이미 들어 있고, 상한 크기의 출력 셋과
     TaskRequest 봉투를 한 노드가 읽어도 4 MiB 안에 든다. JSON 으로 만들 수 없는 값은 `str` 로 재고 그래도 잴 수 없는 필드 (짝 없는
     surrogate · 순환 참조) 는 그 필드만 세지 않는다 — 필드마다 재므로 옆 필드는 그대로 재고, 크기 검사가 새 실패를 만들지 않는다. 병합은 압축보다 먼저라 `state.compaction`
     을 선언해도 한 노드의 큰 출력은 실패한다. 실패는 기존 노드 실패 규칙을 따른다 (mission run 실패, service 는 iteration 실패 →
     `max_failure_streak` 뒤 `GRAPH_005`). 재개로는 풀리지 않는다 — 임대 만료로 가져온 재개는 같은 `task_id` 라
     agentd 완료 캐시가 같은 출력을 돌려주고, 실패로 끝난 run 의 재개 (`epoch` 가 오른다, 02 Idempotency) 는 같은 입력으로
     노드를 다시 돌려 같은 크기의 출력을 낼 것이다. 에이전트 · 그래프를 고쳐 버전을 올리고 새 run 을 제출한다. 여러 노드 출력이 쌓여 뒤 요청이 4 MiB 를 넘는
     것은 막지 않는다 — `input_budget` (Delivery Budget) 과 `state.compaction` 의 몫이다. 실패 로그는 builder 의 ERROR
     `node output exceeds state size limit` (`field` · `size_bytes` · `limit`) 이고 새 메트릭은 없다
5. **Subgraphs**: 그래프는 다른 그래프를 노드로 참조 가능
   (`graph: graphs/sub-review@1.0.0`) — 순환 참조는 검증에서 차단

### Attach / Detach Semantics

| 작업 | 방법 | 재배포 범위 |
|---|---|---|
| 에이전트를 그래프에 추가 | nodes + edges 에 항목 추가 | 그래프 리로드 (기존 run 은 기존 버전으로 완주) |
| 에이전트를 그래프에서 분리 | nodes/edges/connections 에서 제거 | 그래프 리로드. 참조가 0이 된 에이전트 컨테이너는 drain 후 정리 |
| 에이전트 버전 교체 | `agent:` ref 의 버전만 변경 | 새 버전 컨테이너 기동 → health OK → 트래픽 전환 → 구버전 drain |
| 연결(A2A) 추가/제거 | connections 수정 | 그래프 리로드 (edge token 재발급) |

- 실행 중인 run 은 시작 시점의 그래프 버전으로 완주한다 (mid-run 토폴로지 변경 금지) — run 기록이
  시작 버전을 남기고, 현재 카탈로그 버전과 다르면 재개가 `GRAPH_006` 으로 거절한다 (#975). 버전을 올리지
  않고 내용만 바꾼 그래프는 잡지 못한다 — 토폴로지를 바꾸면 버전을 올린다
- 그래프 버전도 semver — 토폴로지 변경 시 bump

## Module Registry

> **선언 키 (#1133)**: `agents/{name}@{ver}` · `graphs/{name}@{ver}` 의 `name` 자리는 에이전트 · 그래프의 선언 키다 —
> 새 선언은 서버가 발급한 ULID 를 받고 (`POST /v1/agents` · `POST /v1/graphs`, 02 Declaration Keys), 그래프는 에이전트를 키로만 참조한다.
> ULID 가 아닌 키의 에이전트 · 그래프 선언은 목록에서 빠지고 (`Problem` `VAL_002`) 단건 조회 · 저장 · 삭제가 `VAL_002` 로 거절된다 (#1137).

### v0.1: Filesystem Registry

```
modules/
├── skillsets/{name}/{version}/skillset.yaml
├── promptsets/{name}/{version}/promptset.yaml
├── memorysets/{name}/{version}/memoryset.yaml
├── decisionsets/{name}/{version}/decisionset.yaml
├── skillpacks/{name}/{version}/skillpack.yaml      # + skills/{skill}/SKILL.md
agents/{name}/manifest.yaml            # 버전은 manifest 내부 선언
graphs/{name}.yaml
```

1. **Resolution**: `registry.resolve(ref)` 가 유일한 해석 경로 — 경로 하드코딩 금지
2. **Immutability**: 게시된 버전 디렉토리는 수정 금지 — 변경은 새 버전으로
3. **Integrity**: resolve 시 kind/name/version 이 ref 와 일치하는지 검증
   - **Containment** (#408): skillset · promptset · memoryset · decisionset 은 resolve 가 버전 디렉토리
     전체의 링크를 Skillpack Rules 4 와 같은 규칙 (`skilltree.follow_link` — 상대 경로만, 매 단계 루트
     안, 대상 없음 · 순환 · 특수 파일 거절) 으로 본다. 위반은 `MOD_003` 이고, import · 템플릿 읽기
     **전에** 거절한다. 커스텀 에이전트 이미지의 빌드 컨텍스트 복사 (`runtime/images.py` `_copy_modules`) 도
     같은 검사를 지난다 — 복사 단위인 선언 ref 의 버전 디렉토리를 루트로 삼아 복사하기 전에 `MOD_003` 으로 거절하고 (#994 · #435 — 같은 종류 루트 안이라도
     버전 디렉토리 밖을 가리키는 링크는 거절), 굽기는 Docker 를 부르지 않고 실패 기록을 남긴다 (skillpack 은 복사 전에 하드링크된 파일도 `MOD_003` 으로 거절한다).
     declarative 에이전트의 모듈 마운트도 마운트 전에 같은 검사를 지난다. 버전 디렉토리 안의 상대 링크는 허용한다. 모듈 트리의 디렉토리 링크는 64개까지 (`MAX_MODULE_DIRECTORY_LINKS` — 순환 검사의 재귀 깊이와 표 크기를 묶는다), 넘으면 `MOD_003` 이다. 크기 · 개수 · 하드링크 · 이름 규칙은 skillpack
     에만 있다. skillpack 은 로더가 skill 마다 본다. 경로 문자열도 같다 — promptset 템플릿 `file` 은
     절대 경로 · 루트 위로 정규화되는 상대 경로를, skillset `entrypoint` 는 점으로 이은 Python 식별자가
     아닌 모듈 부분 (`/abs`, `..`) 을 스키마 검증 (`MOD_003`) 에서 거절한다. 값은 싣지 않는다
   - **이름 정제**: 형식을 통과하지 못한 ref 와 디렉토리 이름에서 온 경로는 에러 message · details ·
     카탈로그 `Problem` 에 실릴 때 출력할 수 없는 문자를 `?` 로 바꾼다 (`printable_label`). ref 는
     패턴에 **전체가** 맞아야 한다 — 끝의 개행 (`1.0.0\n`) 은 다른 버전으로 해석되지 않고 `MOD_001` 이다
   - **크기 상한** (#784): 선언 YAML (모듈 · 에이전트 · 그래프 · 그룹 · 설정) 은 `core/yamlio.py` 가
     `MAX_YAML_BYTES` (1 MiB) + 1 바이트까지만 읽고, 넘으면 파싱 전에 거절한다 — 모듈은 `MOD_003`,
     설정 · 매니페스트는 `CFG_001` 이고 파일 내용은 싣지 않는다.
     쓰는 쪽 (authoring) 도 같은 상한으로 직렬화한 바이트 수를 재어 쓰기 전에 `VAL_002` 로 거절한다
4. **Scope Neutrality**: 모듈 아티팩트는 전역 레지스트리 소속 — 리소스 스코프
   (global/group/local, [01-architecture.md](01-architecture.md)) 는 런타임 리소스
   (secrets/memory/artifact/quota) 에 적용되며, 모듈 가시성은 제한하지 않는다 (v0.1)

### Build Materials — 레지스트리 옆의 재료 스토어

커스텀 에이전트의 빌드 입력(`Dockerfile`, `src/`)은 레지스트리 파일 트리에 두지 않고
**재료 스토어**에 둔다 (`orchestrator.material_store`, SQLite).

```
(agent, version) → { "Dockerfile": ..., "src/agent.py": ..., ... }
```

1. **키**: 에이전트 이름 + manifest 의 `metadata.version` — 재료는 선언된 버전에 묶인다
2. **Immutability**: 레지스트리 규칙 2 와 같다 — 같은 버전에 다른 내용은 `MOD_002`.
   삭제도 되돌리지 않는다 (삭제 후 같은 버전 재등록으로 불변성을 우회하지 못한다).
   확인과 쓰기는 재료 스토어의 원자적 생성 (`MaterialStore.create`, 없을 때만 넣는다) 한 연산이라
   프로세스 사이의 같은 버전 동시 저장도 하나만 이기고, 진 쪽은 내용이 같으면 성공 · 다르면 `MOD_002` (#798)
3. **In Use**: 배포 중인 에이전트의 재료는 바꾸거나 지우지 못한다
4. **Rules**: 경로는 `Dockerfile` 또는 `src/` 아래만 (정규화된 상대 경로), 파일 수·크기 상한,
   텍스트만 — 저장 시 검사 (`VAL_002`)
5. **Build Record**: 굽기 결과(`built`/`failed`/`building`, 태그, 로그 꼬리)는 빌드 스토어
   (`orchestrator.build_store`) 에 남고, 배포 게이트가 이것을 본다 (상태와 기록의 태그 모두)
   ([02-agent-implementation.md](02-agent-implementation.md) Lifecycle Rule 1).
   같은 기록이 빌드 점유다 (#850): 굽기는 행의 소유자 임대 (`owner` · `lease_until`) 를 원자적으로 잡고
   (`BuildStore.claim` — 행이 없거나 임대가 끝났을 때만, 상태가 아니라 임대로 판정한다 — 취소는 굽기
   스레드가 끝나기 전에 FAILED 를 쓴다), 굽는 동안 미루고, 굽기 스레드와 기록 쓰기가 모두 끝나면 놓는다.
   잡지 못하면 `RT_011`. 결과 기록은 소유자일 때만 쓴다 — 점유를 잃은 빌드는 남의 기록을 덮지 못한다.
   소유자는 빌드마다 다르다 (빌더 접두사 + 무작위 꼬리) — 같은 프로세스의 앞선 빌드도 다음 빌드의 기록 ·
   임대를 건드리지 못한다 — 시작 전에 취소된 빌드는 점유 태스크가 임대를 놓은 뒤에 취소 콜백의 FAILED 를
   쓸 수 있는데, 그 늦은 쓰기도 소유자 확인에서 막혀 새 빌드의 기록을 덮지 못하고, 같은 프로세스의 새
   `start` 는 그 쓰기가 끝날 때까지 기다렸다가 잡는다.
   임대 컬럼이 없던 옛 행은 만료로 본다
6. **Seeds**: 저장소에 함께 싣는 예시 재료는 `examples/materials/<agent>/` 에 둔다 —
   프레임워크는 읽지 않으며, `aaestro agent-push` 로 스토어에 올린다

### Compatibility Rules

1. 에이전트 manifest 는 모듈의 **정확한 버전**을 참조 (범위 지정 없음, v0.1 단순화)
2. Skillset 의 `requires.env` ⊆ agent manifest 의 `env_allowlist` — 배포 검증
3. Promptset 템플릿 이름 ⊇ 그래프에서 해당 에이전트가 사용하는 node_id 집합
   (agentd 가 `task.node_id` 로 템플릿을 선택하기 때문)
4. Direct 요청(그래프 밖 단독 태스크, [02-agent-implementation.md](02-agent-implementation.md))
   을 받는 에이전트의 promptset 은 `default` 템플릿 포함 필수
5. 기본 실행 루프를 쓰는 에이전트의 promptset 은 `system` 템플릿 필수 (`MOD_002` — 에이전트 ↔
   promptset 조합 검사, 노드 · `default` 검사의 형제). 배포 검증은 `spec.entrypoint` 없는 에이전트
   전부를 본다 — echo 이미지처럼 모델을 부르지 않는 실행기도 포함된다 (배포 검증은 실행기를 알 수
   없다). agentd 기동은 기본 루프에서만 거절한다. 배포 검증은 템플릿 본문을 읽지 않으므로 빈 렌더
   (`MOD_003`) 는 agentd 기동에서만 잡힌다. 커스텀 entrypoint 에이전트는 대상이 아니다
6. Breaking change 기준 (semver):
   - Skillset: tool 이름/시그니처 변경·삭제 = **major** /
     하위 호환 추가 (신규 tool, optional 파라미터) = minor
   - Promptset: 필수 변수 추가·삭제 등 변수 스키마 breaking 변경 = **major** /
     optional 변수 추가·문구 수정 = minor/patch
   - Memoryset: 임베딩 모델/차원 변경 = minor 이상 (전체 재인덱싱 수반) / `index.embedding.max_input_chars` 추가·조정·제거 = patch (질의에만 쓰여 재인덱싱 없음) /
     `curation` 의 `question` 교체 · 필드 추가·제거 = minor 이상 (정리 판정이 달라진다), 수치 (`grace_days` 등) 조정 = patch
   - Decisionset: 질문 삭제·이름 변경·`kind` 변경·보기/등급 집합 변경 = **major** /
     `ask` 문구 수정 = minor (구간 재보정 수반) / 구간 · `use_bands` 만 조정 = patch
   - Skillpack: skill 삭제·이름 변경 = **major** / skill 추가·`description` 변경(모델이 skill 을
     고르는 근거가 바뀐다) = minor / 본문·`references/`·`scripts/`·`assets/` 수정 = patch
   - Graph: `metadata.display_name` 만 변경 = patch / state schema 변경 = **major** / state compaction — `summarize` 추가·제거 = **major**
     (리스트 항목에 요약 객체가 생기거나 사라진다), `keep_last` · `keep_first` · `dedupe` 의
     추가·제거·전환 = minor, 수치 · `compactor` · `template` 조정 = patch

## Testing Modules

모듈별 최소 테스트 기준 (상세는 [06-testing.md](06-testing.md)):

- **Skillset**: skill 단위 유닛 테스트 + schema 생성 스냅샷 테스트
- **Promptset**: 변수 스키마 검증 테스트 + 렌더링 골든 테스트 (스냅샷)
- **Memoryset**: 정책 스키마 검증 + recall 예산/threshold 적용 테스트
  ([09-memory-context.md](09-memory-context.md))
- **Decisionset**: 스키마 검증(종류·보기 수·구간 순서) + 라벨 데이터로 구간을 확인하는
  calibration 테스트 ([06-testing.md](06-testing.md))
- **Skillpack**: frontmatter 규칙별 거절·허용 양쪽(경계값) + 경로 탈출(상대·절대·체인·나갔다
  돌아오는 링크·하드링크·특수 파일) + 상한(초과·경계, "상한 + 1 까지만 읽는다") +
  "로드해도 `scripts/` 가 실행되지 않는다"(표식 파일) + 검사와 읽기 사이의 교체(결정적 재현) +
  읽지 못하는 경로(실제 권한)
- **Graph**: 토폴로지 검증 테스트 + fake agent 로 라우팅 시나리오 테스트 — decision 노드는
  FakeDecisionModel 로 act / uncertain / unavailable 세 경로
