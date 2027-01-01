# Required Status Checks — 단일 소스

한국어 | **[English](../../en/ci/status-checks.md)**

이 문서는 PR 머지 게이트에 사용되는 Required status check 이름의 **유일한 단일
소스(Single Source of Truth)** 입니다. GitHub Ruleset 과 PR 템플릿은 모두 이 문서의
이름과 **토씨 단위로 일치**해야 합니다.

## 명명 규칙

- **표의 `이름` 열에는 GitHub Ruleset 에 실제 등록된 체크 이름을 그대로 기재**한다
  (GitHub Actions job `name:` 값이 그대로 context 가 되므로 Title Case 포함 가능.
  `Review Presence` 는 job 이 아니라 commit status context 다 — 아래 참고).
- 신규 추가 시 가독성을 위해 Title Case 허용, 워크플로 간 중복 금지.
- 리네임 시 머지 게이트가 일시 중단되므로, 문서/워크플로/Ruleset 3곳을
  **같은 PR 에서 동시 갱신**한다.

## 현재 등록된 체크

| 이름 | 워크플로 / Job | 설명 | Required |
|------|---------------|------|----------|
| `Lint` | `ci-quality.yml` / `lint` | `make lint` — ruff check + ruff format --check | Yes |
| `Type Check` | `ci-quality.yml` / `typecheck` | `make typecheck` — mypy (`src/aaestro/core` strict) | Yes |
| `Test` | `ci-quality.yml` / `test` | `make test` — pytest unit + 커버리지 70% 강제 | Yes |
| `Integration Test` | `ci-quality.yml` / `integration` | `make test-integration` — Docker 기반 통합 테스트. Postgres 16 · redis-stack 서비스 컨테이너로 checkpointer 테스트를 실행 | Yes |
| `Commit Lint` | `ci-convention.yml` / `commit-lint` | merge 커밋 (부모 2개 이상, 제목 무관) 을 뺀 PR 의 모든 커밋 메시지 `[카테고리]:` 포맷 강제 | Yes |
| `PR Title Lint` | `ci-convention.yml` / `pr-title-lint` | PR 타이틀 `[카테고리#이슈번호] 제목` (또는 `[카테고리#이슈번호]: 제목`) 엄격 강제 (PR only) | Yes |
| `Linked Issue Check` | `ci-convention.yml` / `linked-issue` | closing reference 최소 1개 검증 (`closingIssuesReferences.totalCount ≥ 1`, PR only; bot allowlist 적용). PR 의 base 가 기본 브랜치일 때만 실행 | Yes |
| `Docs Sync Check` | `ci-docs.yml` / `docs-sync` | `docs/en` ↔ `docs/ko` 구조 미러 + 언어 선택자 존재 검증 | Yes |
| `Review Presence` | `ci-review.yml` / `judge` (commit status) | 리뷰로 인정할 것이 최소 1개인지 보고 — [Review Presence](#review-presence) 참고. 정보성이며 머지 게이트 아님 (Ruleset 미등록) | No |
| `Benchmark Regression` | `ci-bench.yml` / `bench` | main push 에서 `make bench` JSON 을 `bench-baseline` artifact 로 저장, PR 에서는 그것과 비교해 평균이 25% 이상 느려지면 경고 (annotation + summary). 입력을 읽을 수 없거나 기준선이 없으면 비교를 생략. 실패하지 않는다 — 정보성, 머지 게이트 아님 | No |
| `Branch Name Lint` | `ci-convention.yml` / `branch-lint` | `{카테고리}/#{이슈번호}/{요약}` 위반 경고 — 정보성 | No |
| `E2E Test` | `ci-nightly.yml` / `e2e` | Nightly 전체 스택 실행 (fake LLM provider) — 머지 게이트 아님 | No |

## 메타 브랜치로 가는 PR

Ruleset `main-merge-gate` 는 기본 브랜치 (`~DEFAULT_BRANCH`) 만 대상으로 하므로, base 가
메타 브랜치인 PR 에서는 위의 어떤 체크도 *필수* 가 아니다
([conventions.md](conventions.md#15-메타-브랜치로-가는-sub-pr)). 품질 · 문서 · 컨벤션
워크플로는 거기서도 돌지만, `Linked Issue Check` 는 job `if` 로 건너뛴다. 기본 브랜치에서는
달라지는 것이 없다: job 이 돌고 체크는 그대로 필수다. GitHub 문서에 따르면 조건으로 건너뛴
job 은 성공으로 보고되며, 필수 체크여도 머지를 막지 않는다.

## Review Presence

`Review Presence` 는 **정보성**이다: Ruleset `main-merge-gate` 에 등록돼 있지 않아 머지를
막지 않는다 (사용자 결정, #537). 아래 절은 이 체크가 무엇을 보고하는지, 그리고 나중에 필수
체크로 올릴 경우 무엇이 적용되는지를 설명한다.

`Review Presence` 는 job 체크가 아니라 **commit status** 다. `ci-review.yml` (job
`Review Presence Judge` — 일부러 다른 이름) 이 PR 을 판정해 PR head 커밋에 status 를
쓴다. schedule 실행은 PR head 에서 돌지 않아 job 결과가 그 PR 의 체크가 될 수 없으므로,
모든 발화 경로가 같은 status context 를 쓴다.

- **발화**: PR opened / synchronize / reopened / ready_for_review 는 `pull_request_target`
  으로 직접 판정한다. 리뷰 이벤트 (리뷰 submitted / edited / dismissed, 리뷰 코멘트 created /
  edited / deleted) 는 **트리거가 없다**: 매시 7 · 22 · 37 · 52분의 schedule 로 열린 PR 전부를
  판정할 때, 또는 수동 `workflow_dispatch` 로만 반영된다. 리뷰 이벤트 트리거는 이벤트를 일으킨
  계정이 승인 대상이면 승인을 기다린다 — Copilot 리뷰는 매번 job 없이 `action_required` 로
  끝났고 (#574), 신호 워크플로 + `workflow_run` 중계도 같았다 (#578 — 판정 실행이 대기 상태를
  물려받았다, #584). 리액션도 워크플로를 발화시키지 못한다.
  예외는 리뷰 봇의 PR 코멘트다 (`issue_comment` created / edited, #633): Codex 는 리뷰를 시작할
  때 "Codex Review Summary" 코멘트를 달고 끝나면 그 코멘트를 고친 뒤 몇 초 뒤에 👍 를 단다
  (#630 실측 3초). job 은 작성자가 리뷰 봇 allowlist 에 있는 PR 코멘트에서만 돈다 (job 조건은
  `env` 를 읽지 못해 job `if` 가 `REVIEW_BOTS` 와 같은 목록을 따로 가진다 — 둘이 같은지는 테스트가
  보고, 스크립트도 `--comment-by` 를 `REVIEW_BOTS` 와 한 번 더 대조한다). 판정이 `pending`
  이면 5초 간격으로 4번까지 다시 읽은 뒤 쓴다 (끝까지 `pending` 이면 `pending` 을 쓴다). 다른
  경로는 한 번 판정한다. 그 밖의 리뷰 봇 👍 는 schedule 로 반영된다. PR 이벤트와 리뷰 봇의 PR
  코멘트는 PR 번호마다 concurrency 그룹을 하나씩 쓰고 (그룹 이름은 대소문자를 구분하지 않아
  브랜치명은 쓰지 않는다), 전체 판정 — schedule, 수동 실행 — 은 따로 한 그룹을 쓴다. 그룹마다
  실행이 줄을 선다 (`queue: max` — 최대 100개를 차례로, 대기 실행을 교체 · 취소하지 않는다,
  [GitHub changelog, 2026-05-07](https://github.blog/changelog/2026-05-07-github-actions-concurrency-groups-now-allow-larger-queues)).
  이 설정이 없으면 그룹은 대기 실행을 하나만 두고 새 실행이 그것을 취소해, 철회나 Codex 완료
  코멘트의 판정이 사라질 수 있다. 줄 선 판정은 각자 실행 시점의 상태를 다시 읽으므로 마지막 쓰기가
  최신이다. PR 별 그룹은 한 PR 의 줄이 다른 PR 의 판정을 늦추지 않게 한다.
- **신뢰 계정** — 이 계정만 인정될 수 있고, PR 작성자는 제외한다:
  - `author_association` 이 `OWNER` · `MEMBER` · `COLLABORATOR` 인 사람 (공개 저장소라
    외부인 리뷰로는 게이트가 열리지 않는다)
  - 리뷰 봇 allowlist 의 봇 (`ci-review.yml` 의 `REVIEW_BOTS`, 기본값
    `chatgpt-codex-connector[bot]`, `copilot-pull-request-reviewer[bot]`,
    `coderabbitai[bot]`). `github-actions[bot]` 은 일부러 넣지 않는다 — 워크플로가 리뷰를
    지어내지 못하게.
- **리뷰로 인정** — 신뢰 계정의:
  - `APPROVED` 또는 `CHANGES_REQUESTED` 리뷰
  - 라인 코멘트가 1개 이상인 리뷰 (상태 무관)
  - 신뢰하는 사람의 본문 있는 `COMMENTED` 리뷰
  - allowlist 의 리뷰 봇이 PR 본문에 단 👍 (`+1`) 리액션
- **불인정**: 신뢰하지 않는 계정 (외부인, 목록 밖 봇) 의 모든 것, allowlist 안이어도 봇의
  본문만 있는 리뷰 (예: Copilot 할당량 부족 알림), 작성자 본인의 리뷰, 👀,
  `DISMISSED` / `PENDING` 리뷰.

  작성자가 아닌 모든 계정을 인정하던 이슈 #514 의 정의보다 좁다.
- **상태**: 인정할 것이 있으면 `success`, 없으면 `pending` ("waiting for at least one
  review") — 리뷰는 시간이 지나 도착하므로 실패가 아니다.
  `pending` 이 머지를 막는 것은 이 체크가 필수로 등록된 경우뿐이고, 지금은 아니다.
- **쓰기**: 쓰기 전에 head sha 의 현재 `Review Presence` status 를 읽고, state 나
  description 이 다를 때만 쓴다. GitHub 은 sha · context 당 status 를 1000건으로 제한한다
  ("Attempts to create more than 1000 statuses will result in a validation error") — 실행마다
  같은 값을 다시 쓰면 약 열흘 뒤 게이트가 멈춘다. status 는 PR 이 아니라 sha 에 붙으므로 판정도
  sha 단위다: 그 sha 를 head 로 가진 열린 PR 전부를 판정해 모두 인정될 때만 `success` 를 쓰고,
  아니면 기다리는 PR 번호를 적은 `pending` ("waiting for at least one review on #12, #34") 을
  쓴다. 한 PR 의 리뷰가 다른 PR 의 게이트를 열지 않는다. PR N 의 이벤트도 N 의 head 를 공유하는
  다른 열린 PR 을 함께 판정한다 (열린 PR 목록의 `head.sha` 로 찾는다 — `commits/{sha}/pulls` 는
  그 커밋을 *포함* 하는 PR 을 돌려줄 뿐 head 인지 보지 않는다). 닫힌 PR 은 그 sha 를 head 로
  가진 열린 PR 이 없을 때만 판정한다 — 게이트는 열린 PR 을 위한 것이라 닫힌 PR 이 열린 PR 을
  붙잡지 않는다. `--all-open` 은 sha 별로 묶어
  한 번씩 쓰고, 한 sha 를 판정한 직후 곧바로 현재 값을 읽고 쓴 뒤에 다음 sha 로 간다. PR 하나의 실패 (API 오류, 모양이 어긋난 응답) 는
  로그를 남기고 건너뛰며, 실행은 종료 코드 1 로 끝난다.
- **게이트 무결성**: 자동 경로 — `pull_request_target` · `issue_comment` · `schedule` — 는 기본 브랜치의 워크플로
  파일로 돌고, 그 파일이 판정 스크립트를 기본 브랜치에서 checkout 한다 — `ci-review.yml` 을
  고친 PR 이 자기 head 의 판정 방식을 바꾸지 못한다. 수동 `workflow_dispatch` 는 실행자가 고른
  ref 의 워크플로 파일로 돈다 — 실행할 수 있는 것은 쓰기 권한자뿐이고, 이미 status 를 직접 쓸 수
  있는 같은 신뢰 수준이다 (알려진 한계). 워크플로는 PR 코드를 checkout 하지 않는다.
- **알려진 한계**:
  - 쓰기 권한이 있는 토큰 (사람, 또는 이 저장소의 어떤 워크플로) 은 commit status 를 직접
    쓸 수 있다. **한 번** 쓴 위조는 판정과 다르므로 다음 판정이 덮어쓰지만, schedule 은
    best-effort 다 — 부하가 높으면 GitHub 이 실행을 늦추거나 빠뜨릴 수 있다. #574 실측으로
    schedule 실행 간격은 3.4 ~ 8.7시간 (평균 6.5시간) 이었다 — schedule 로만 고쳐지는 status
    는 몇 시간 틀린 채로 남을 수 있다.
  - 리뷰 이벤트 없이 리뷰 봇의 👍 만 남으면 다음 판정에야 반영된다. 봇이 자기 PR 코멘트도
    고치면 (Codex) 그 수정이 몇 초 안에 판정을 깨운다. 👍 가 재시도 (약 20초) 보다 늦으면
    schedule 을 기다린다 — 몇 시간 뒤다.
  - 미확인: 리뷰 봇의 `issue_comment` 실행이 Copilot 리뷰 실행처럼 (#574) 승인 대기에
    걸리는지. 트리거가 기본 브랜치에 들어간 뒤에야 실측할 수 있다. 걸리면 이 트리거는 대기
    실행만 늘리므로 되돌린다 (#633). 사람 코멘트를 포함한 모든 PR 코멘트가 실행을 만들고,
    작성자가 리뷰 봇이 아니면 job 은 건너뛴다 (runner 를 띄우지 않는다).
  - 리뷰 이벤트는 schedule 이나 수동 실행으로만 판정되므로 리뷰 봇의 리뷰나 👍 가 반영되기까지
    몇 시간 걸릴 수 있다 (best-effort — #574 실측 실행 간격 3.4 ~ 8.7시간). 새 push
    (`pull_request_target`) 는 더 빨리 판정한다. 리뷰에 이벤트 기반 경로는 없다:
    `pull_request_review` 직접 트리거 (#574) 도 `workflow_run` 중계 (#578) 도 봇 리뷰에서 승인
    대기에 걸렸다 (#584).
  - 공개 저장소의 `pull_request_target` 에는 2026-12-02 부터 기본 정책이 강제된다
    ("Securely using pull_request_target"). 이 저장소는 `.github/workflows/ci-review.yml` 로
    범위를 좁힌 Actions 정책으로 허용하고 (#580), 그 날 이후에도 PR 이벤트 판정은 계속 돈다.
    그 정책을 지우거나 넓히면 달라진다 — 모든 워크플로에 맞는 정책에 좁은 이벤트 목록을 걸면
    다른 워크플로가 전부 기동 실패한다.
  - 쓰기 권한 토큰으로 **반복해** 쓰는 위조는 판정이 이길 수 없다. 그 루프가 그 sha 의
    1000건을 다 쓰면 판정 쓰기가 실패하고 위조가 남는다.
  - 쓸지 말지는 (state, description) 로만 판단한다 — 현재 status 를 누가 썼는지 (출처) 는
    보지 않는다.
  - 전체 판정 (schedule · 수동 실행) 과 PR 단위 판정은 서로 겹칠 수 있다 —
    읽기와 쓰기가 원자적이지 않고 쓰기는 신선도를 보지 않는다. 전체 판정의 읽기와 쓰기 사이 수 초
    동안 리뷰나 철회가 들어오면 오래된 판정이 새 값을 덮을 수 있고, 그 PR 의 다음 판정이 바로잡는다.
  - 공개 저장소에서는 저장소 활동이 60일 없으면 schedule 워크플로가 자동으로 꺼진다.
  - 이 체크를 필수로 올릴 경우, Ruleset 에 등록할 때 기대 출처를 GitHub Actions 앱
    (`integration_id` 고정) 으로 두면 사람 토큰의 직접 위조는 막힌다 — GitHub 문서:
    "If the status is set by any other person or integration, merging won't be allowed". 같은 저장소의 다른 워크플로가 하는 위조는 같은 앱이라 남는다.
    확인하지 못함: `GITHUB_TOKEN` 으로 쓴 commit status (check run 이 아닌) 가 GitHub Actions
    앱 출처로 매칭되는지.
  - 그래서 이 체크는 필수 여부와 무관하게 워크플로를 바꾸는 PR 에 대한 **강제가 아니다**.
    그런 PR 은 사람이 리뷰해야 하고, 강제 장치 (`.github/` 의 CODEOWNERS, Ruleset 규칙) 는 저장소 설정이라 이
    체크 밖의 사용자 결정 대상이다.
- **리뷰어가 아무도 응답하지 않을 때**: 지금 신뢰할 수 있는 사람은 PR 작성자 한 명뿐이고
  작성자는 인정되지 않는다. 리뷰 봇이 모두 응답하지 않으면 (할당량, 장애) status 가 `pending` 으로
  남는다 (필수였다면 게이트가 닫힌 채 유지된다). 쓸 수 있는 경로:
  - 봇 리뷰 재요청 (예: `@codex review` 코멘트)
  - 이 체크가 필수인 경우: 이 체크에 대한 Ruleset bypass 또는 두 번째 collaborator — 둘 다
    저장소 설정이고 사용자 결정 대상이다

## 진화 내역 (IssueTracker 원형 대비)

본 게이트 구성은 IssueTracker 저장소에서 이식하며 Aaestro 에 맞게 발전시킨 것입니다:

- `Format Check` + `Lint` (gofmt / golangci-lint) → 단일 `Lint` 로 통합
  (ruff 가 lint 와 format 검사를 모두 수행)
- `Build` (go build) → `Type Check` (Python 에서 컴파일 안전성의 대응물은 mypy)
- `Test` 커버리지 게이트 상향: 40% → **70%**
  ([06-testing.md](../../../.claude/rules/06-testing.md) 기준)
- 신규: `Integration Test` (Docker 런타임), `Docs Sync Check` (en/ko 문서 정책),
  `Branch Name Lint` (정보성), nightly `E2E Test`
- **부트스트랩 가드**: `pyproject.toml`/`Makefile` 부재 시 `ci-quality.yml` job 이
  skip 되어 (skipped → 게이트 통과) 문서 단계 PR 이 차단되지 않음.

## 변경 절차

1. 이 문서를 먼저 업데이트한다.
2. 워크플로의 job name 을 문서에 맞춘다.
3. GitHub Ruleset 의 "Require status checks to pass" 목록을 문서에 맞춘다.
4. PR 템플릿 체크리스트를 갱신한다.
5. 위 모두를 **같은 PR** 에서 수행한다.

> 이름 불일치는 "머지 영구 차단"의 가장 흔한 원인입니다. 리네임 시 모든 위치를
> 같은 PR 에서 갱신하세요.
