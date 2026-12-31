// Aaestro control plane 클라이언트 — DOM 을 모른다. 페이지(app.js)와 테스트가 같이 쓴다.
// 규칙: 파일 경로도 컨테이너 런타임 호출도 없다. /v1/* REST 만 부른다 (#245).

export class ApiError extends Error {
  constructor(status, payload) {
    const error = payload && payload.error ? payload.error : null;
    super(error ? `${error.code}: ${error.message}` : `HTTP ${status}`);
    this.status = status;
    this.code = error ? error.code : null;
    this.details = error ? error.details || {} : {};
    // 프레임워크 거절 ({"detail": "..."}) 의 문구 — 401 · 429 를 사유로 가를 때 쓴다
    this.detail = payload && typeof payload.detail === "string" ? payload.detail : null;
  }
}

// onUnauthorized — 보호 호출의 401 을 한 곳에서 알린다 (#1101, 세션 만료 · 로그아웃). 로그인 · 가입 라우트 자체의 401 은 틀린 비밀번호 · 코드라 빼고
export function createClient({ baseUrl = "", token = null, fetchImpl = globalThis.fetch, onUnauthorized = null } = {}) {
  const headers = () => {
    // x-aaestro-request — 쿠키로 인증한 상태 변경 · 로그인의 CSRF 방어 (#1101). 다른 출처는 보내지 못한다
    const h = { "content-type": "application/json", "x-aaestro-request": "1" };
    if (token) h.authorization = `Bearer ${token}`;
    return h;
  };

  async function call(method, path, body) {
    const response = await fetchImpl(`${baseUrl}${path}`, {
      method,
      headers: headers(),
      // 로그인 세션 쿠키 (#1101) — 같은 출처에만 싣는다. 토큰이 있으면 헤더가 이긴다
      credentials: "same-origin",
      body: body === undefined ? undefined : JSON.stringify(body),
    });
    const text = await response.text();
    const payload = text ? JSON.parse(text) : null;
    if (!response.ok) {
      const error = new ApiError(response.status, payload);
      if (error.status === 401 && onUnauthorized && !path.startsWith("/v1/login") && path !== "/v1/signup") onUnauthorized(error);
      throw error;
    }
    return payload;
  }

  return {
    health: () => call("GET", "/v1/health"),
    // 로그인 (#1101) — 로그인을 끈 control plane 에는 라우트가 없다 (401 · 404 → 꺼짐)
    loginStatus: () => call("GET", "/v1/login").catch((err) => {
      if (err instanceof ApiError && (err.status === 401 || err.status === 404)) return { enabled: false, user: null };
      throw err;
    }),
    login: (username, password) => call("POST", "/v1/login", { username, password }),
    logout: () => call("POST", "/v1/logout"),
    // 초대 코드 가입 (#1104) — 가입을 켰을 때만 라우트가 있다. 성공하면 user 세션 쿠키
    signup: (code, username, password) => call("POST", "/v1/signup", { code, username, password }),
    // 초대 · 계정 관리 (#1105) — 운영자 경로. 계정 저장소가 없으면 라우트가 없다 (404)
    invites: () => call("GET", "/v1/invites"),
    issueInvite: (ttlSeconds) => call("POST", "/v1/invites", { ttl_s: ttlSeconds }),
    revokeInvite: (id) => call("POST", `/v1/invites/${encodeURIComponent(id)}/revoke`),
    accounts: () => call("GET", "/v1/accounts"),
    setAccountActive: (name, active) =>
      call("POST", `/v1/accounts/${encodeURIComponent(name)}/${active ? "activate" : "deactivate"}`),
    // 카탈로그 (#240)
    agents: () => call("GET", "/v1/agents"),
    agent: (name) => call("GET", `/v1/agents/${encodeURIComponent(name)}`),
    agentExternalAccess: (name) => call("GET", `/v1/agents/${encodeURIComponent(name)}/external-access`),
    graphs: () => call("GET", "/v1/graphs"),
    graph: (name) => call("GET", `/v1/graphs/${encodeURIComponent(name)}`),
    groups: () => call("GET", "/v1/groups"),
    modules: (type) => call("GET", `/v1/modules/${encodeURIComponent(type)}`),
    module: (type, name, version) =>
      call("GET", `/v1/modules/${encodeURIComponent(type)}/${encodeURIComponent(name)}/${encodeURIComponent(version)}`),
    // 저작 (#242)
    validate: ({ graphs = [], agents = [] }) => call("POST", "/v1/validate", { graphs, agents }),
    createGraph: (document) => call("POST", "/v1/graphs", document),
    createAgent: (document) => call("POST", "/v1/agents", document),
    saveGraph: (name, document) => call("PUT", `/v1/graphs/${encodeURIComponent(name)}`, document),
    deleteGraph: (name) => call("DELETE", `/v1/graphs/${encodeURIComponent(name)}`),
    saveAgent: (name, document) => call("PUT", `/v1/agents/${encodeURIComponent(name)}`, document),
    deleteAgent: (name) => call("DELETE", `/v1/agents/${encodeURIComponent(name)}`),
    saveDeclarations: (documents) => call("PUT", "/v1/declarations", documents),
    externalAccess: () => call("GET", "/v1/external-access"),
    approveExternalAccess: (name, fingerprint) =>
      call("POST", `/v1/agents/${encodeURIComponent(name)}/external-access/approve`, { fingerprint }),
    revokeExternalAccess: (name) => call("POST", `/v1/agents/${encodeURIComponent(name)}/external-access/revoke`),
    // 빌드 재료와 이미지 (#264, #265) — 재료는 에이전트의 **현재** 버전에 묶인다
    materials: (name) => call("GET", `/v1/agents/${encodeURIComponent(name)}/materials`),
    saveMaterials: (name, files) =>
      call("PUT", `/v1/agents/${encodeURIComponent(name)}/materials`, { files }),
    deleteMaterials: (name) => call("DELETE", `/v1/agents/${encodeURIComponent(name)}/materials`),
    buildImage: (name) => call("POST", `/v1/agents/${encodeURIComponent(name)}/image`),
    image: (name) => call("GET", `/v1/agents/${encodeURIComponent(name)}/image`),
    // 배포 (#243)
    deployments: () => call("GET", "/v1/deployments"),
    deploy: (graph) => call("POST", "/v1/deployments", { graph }),
    teardown: (id) => call("DELETE", `/v1/deployments/${encodeURIComponent(id)}`),
    // run (#244)
    runs: () => call("GET", "/v1/runs"),
    run: (id) => call("GET", `/v1/runs/${encodeURIComponent(id)}`),
    gate: (id) => call("GET", `/v1/runs/${encodeURIComponent(id)}/gate`),
    decide: (id, body) => call("POST", `/v1/runs/${encodeURIComponent(id)}/decisions`, body),
    submit: (deploymentId, input, runId) =>
      call("POST", "/v1/runs", { deployment_id: deploymentId, input, run_id: runId || null }),
    drain: (id) => call("POST", `/v1/runs/${encodeURIComponent(id)}/drain`),
    resume: (id) => call("POST", `/v1/runs/${encodeURIComponent(id)}/resume`),
    // 대화 세션 (#1164, #1168) — 목록 · 닫기는 운영자만
    sessions: () => call("GET", "/v1/sessions"),
    session: (id) => call("GET", `/v1/sessions/${encodeURIComponent(id)}`),
    createSession: (target) => call("POST", "/v1/sessions", { target }),
    sendSessionMessage: (id, body) => call("POST", `/v1/sessions/${encodeURIComponent(id)}/messages`, body),
    closeSession: (id) => call("POST", `/v1/sessions/${encodeURIComponent(id)}/close`),
    // 권한 (#283) — 운영자 경로. 레지스트리가 꺼져 있으면 라우트가 없다 (404)
    accessAgent: (name) => call("GET", `/v1/access/agents/${encodeURIComponent(name)}`),
    pendingAsks: () => call("GET", "/v1/access/pending"),
    decidePending: (id, body) => call("POST", `/v1/access/pending/${encodeURIComponent(id)}/decisions`, body),
    pendingGrants: () => call("GET", "/v1/access/pending-grants"),
    approveRule: (ruleId) => call("POST", `/v1/access/rules/${encodeURIComponent(ruleId)}/approve`),
    revoke: (revocation) => call("POST", "/v1/access/revocations", revocation),
    liftRule: (ruleId) => call("DELETE", `/v1/access/rules/${encodeURIComponent(ruleId)}`),
    // 실행 중 태스크와 개입 (#937, #939) — 태스크 하나에 지시 하나. 일괄 개입은 없다
    tasks: () => call("GET", "/v1/tasks"),
    steer: (agent, deploymentId, ref, text) =>
      call("POST", `/v1/agents/${encodeURIComponent(agent)}/steer?deployment=${encodeURIComponent(deploymentId)}`, { text, task: ref }),
    steerRecord: (agent, deploymentId, steerId) =>
      call("GET", `/v1/agents/${encodeURIComponent(agent)}/steers/${encodeURIComponent(steerId)}?deployment=${encodeURIComponent(deploymentId)}`),
  };
}

export function decisionBody({ gateId, verdict, by, reason = "", patchText = "" }) {
  const body = { gate_id: gateId, verdict, by };
  if (reason.trim()) body.reason = reason.trim();
  if (verdict === "edit") {
    let patch;
    try { patch = JSON.parse(patchText); }
    catch { throw new Error("수정할 state_patch 는 JSON 객체여야 합니다."); }
    if (patch === null || Array.isArray(patch) || typeof patch !== "object") {
      throw new Error("수정할 state_patch 는 JSON 객체여야 합니다.");
    }
    body.state_patch = patch;
  }
  return body;
}

// TaskProgress.unsteerable → 화면 문구. 모르는 값은 그대로 보인다 (숨기지 않는다)
export const UNSTEERABLE_REASONS = {
  executor_unsupported: "실행기가 개입을 지원하지 않음",
  decision_task: "결정 노드 태스크 — 모델 루프가 없음",
  turn_limit: "turn 상한에 닿음 — 반영할 다음 turn 이 없음",
  queue_full: "대기 중인 개입이 상한에 닿음",
  not_started: "아직 시작 전 (실행 칸 대기)",
};

export function unsteerableReason(task) {
  if (task.steerable) return null;
  return UNSTEERABLE_REASONS[task.unsteerable] || task.unsteerable || "개입할 수 없음";
}

const COMPACTION_STAGES = { clear: "도구 결과 비우기", summarize: "요약" };
const COMPACTION_TRIGGERS = { threshold: "임계", overflow: "한도 초과 복구" };

// TaskProgress 의 컴팩션 필드 → 한 줄. 옛 agentd 답에는 필드가 없다 — 없으면 빈 글 (모르는 값은 그대로 보인다)
export function compactionSummary(task) {
  const last = task.last_compaction;
  if (!task.compactions || !last) return "";
  const stage = COMPACTION_STAGES[last.stage] || last.stage;
  const trigger = COMPACTION_TRIGGERS[last.trigger] || last.trigger;
  return `${task.compactions}회 · ${stage} (${trigger}) t${last.turn} · ${last.tokens_before.toLocaleString("en-US")}→${last.tokens_after.toLocaleString("en-US")}`;
}

// SteerRecord → 한 줄. record 가 null 이면 일부 레플리카가 답하지 않아 모른다 — 계속 묻는다
export function steerState(record) {
  // null 은 일부 레플리카가 답하지 않아 모른다는 뜻이다 — 없음이 아니다 (#937)
  if (!record) return "unknown (조회 불가 — 다시 묻는 중)";
  if (record.state === "applied") return `applied (turn ${record.turn})`;
  if (record.state === "dropped") return `dropped (${record.reason})`;
  return record.state;
}

// 기록 하나의 지금 상태 — 되돌렸거나(lifted) 만료됐거나(expired) 아직 유효하거나(active)
export function ruleState(rule, nowSeconds) {
  if (rule.lifted_at !== null && rule.lifted_at !== undefined) return "lifted";
  if (rule.expires_at !== null && rule.expires_at !== undefined && rule.expires_at <= nowSeconds) return "expired";
  return "active";
}

// 선언 권한 한 줄에서 운영자가 할 수 있는 회수 — 메모리 rw 는 쓰기만 막는 강등과 전체 회수 둘이다.
// `server/*` 는 "그 서버의 모든 도구" 를 뜻하는 표시일 뿐 판정 대상 이름이 아니므로 회수할 수 없다
export function revocationsFor(permission) {
  if (permission.kind === "mcp_tool" && permission.target.endsWith("/*")) return [];
  const base = { kind: permission.kind, target: permission.target };
  if (permission.kind === "memory" && permission.mode === "rw") {
    return [
      { label: "쓰기 회수", revocation: { ...base, mode: "rw" } },
      { label: "전체 회수", revocation: base },
    ];
  }
  return [{ label: "회수", revocation: base }];
}

// --- 편집기의 순수 함수: 폼 상태 ↔ 선언 문서 --------------------------------------

export function emptyGraph(name = "") {
  return {
    apiVersion: "aaestro/v1",
    kind: "Graph",
    metadata: { name, version: "0.1.0", description: "" },
    spec: {
      mode: "mission",
      goal: "",
      state: { schema: "aaestro.graphs.schemas:ResearchState" },
      nodes: [],
      edges: [{ from: "START", to: "" }],
      connections: [],
    },
  };
}

export function emptyAgent(name = "") {
  return {
    apiVersion: "aaestro/v1",
    kind: "Agent",
    metadata: { name, version: "0.1.0", description: "" },
    spec: {
      model: { provider: "anthropic", name: "claude-sonnet-5" },
      promptset: { ref: "" },
      skillsets: [],
      runtime: { env_allowlist: ["ANTHROPIC_API_KEY"] },
    },
  };
}

// 폼 값 하나를 선언에 넣는다 — 빈 문자열은 "없는 값" 이므로 키를 지운다 (원본 값이 되살아나지 않는다)
function put(target, key, value) {
  if (value === "" || value === null || value === undefined) delete target[key];
  else target[key] = value;
}

// 불러온 원본 선언 위에 **폼이 다루는 키만** 덮어쓴 새 문서를 만든다 (#377).
// 폼이 모르는 블록(model.fallbacks · max_tokens · mcp · runtime.resources …)을 새로 조립하면
// 저장할 때 조용히 사라진다. 원본은 변형하지 않는다.
// 원본은 폼의 이름이 원본과 같을 때만 쓴다 — 이름을 바꿔 저장하면 새 에이전트이고, 폼에 보이지
// 않는 선언(mcp · egress · volumes 는 곧 권한이다)이 다른 에이전트로 복제되면 안 된다.
// 폼이 고른 ref 집합에 맞춰 원본 항목을 거른다. 남은 ref 의 원본 항목은 (같은 ref 의 중복
// 별칭 포함) 원래 순서와 폼 밖 키 그대로 두고, 새 ref 만 뒤에 붙인다.
function mergeByRef(originals, chosen, make) {
  const current = originals || [];
  const wanted = new Set(chosen);
  const have = new Set(current.map((item) => item.ref));
  return [...current.filter((item) => wanted.has(item.ref)), ...chosen.filter((ref) => !have.has(ref)).map(make)];
}

export function patchAgent(original, form) {
  const base = original && original.metadata?.name === form.name ? original : null;
  const doc = structuredClone(base || emptyAgent());
  const { apiVersion, kind } = emptyAgent();
  doc.apiVersion = apiVersion;
  doc.kind = kind;
  doc.metadata ||= {};
  doc.spec ||= {};
  const { metadata, spec } = doc;
  put(metadata, "name", form.name);
  put(metadata, "version", form.version);
  put(metadata, "description", form.description);
  put(metadata, "group", form.group);
  put(metadata, "display_name", form.displayName);

  spec.model = { ...spec.model };
  put(spec.model, "provider", form.provider);
  put(spec.model, "name", form.model);
  spec.promptset = { ...spec.promptset };
  put(spec.promptset, "ref", form.promptset);
  spec.skillsets = mergeByRef(spec.skillsets, form.skillsets, (ref) => ({ ref }));

  // 이미 선언된 space 는 별칭(as)·mode 를 그대로 둔다 — 폼은 ref 만 안다
  const spaces = mergeByRef(spec.memory?.spaces, form.memorysets,
    (ref) => ({ ref, as: ref.split("/")[1].split("@")[0] }));
  if (spaces.length) spec.memory = { ...spec.memory, spaces };
  else if (spec.memory) {
    delete spec.memory.spaces;
    if (!Object.keys(spec.memory).length) delete spec.memory;
  }

  spec.runtime = { ...spec.runtime };
  put(spec.runtime, "image", form.image);
  spec.runtime.env_allowlist = form.envAllowlist;
  put(spec, "entrypoint", form.entrypoint);

  if (form.a2a) spec.a2a = { ...spec.a2a, enabled: true };
  else if (spec.a2a) spec.a2a.enabled = false;
  return doc;
}

// null · 빈 값은 선언이 아니라 서버가 채운 기본값이다 — 화면에 싣지 않는다
function pruned(value) {
  if (Array.isArray(value)) return value.map(pruned);
  if (value === null || typeof value !== "object") return value;
  const entries = Object.entries(value).map(([k, v]) => [k, pruned(v)])
    .filter(([, v]) => v !== null && !(typeof v === "object" && Object.keys(v).length === 0));
  return Object.fromEntries(entries);
}

// 서버가 GET 에 채우는 AgentManifest 의 기본값 — 같은 값은 숨은 선언이 아니다 (#388).
// JSON 리터럴이다: tests/unit/orchestrator/test_ui.py 가 파싱해 스키마의 실제 기본값과 대조한다.
// shortcut: spec 최상위 · space/stdio mcp 항목만 다룬다 — 선언한 블록 안쪽의 하위 기본값(volumes[].read_only · sidecar port/path · decision 의 uncertain 등)은 남는다. 그것이 혼동을 주면 model_fields 재귀 대조 테스트와 함께 넓힌다.
// null · 빈 값은 pruned 가 걷으므로 적지 않는다. memory_space · mcp_server 는 목록 항목 한 개의 기본값이다.
export const AGENT_DEFAULTS = {"spec":{"model":{"context":{"compact_at":0.8,"compaction":true,"on_overflow":"compact_first","window_tokens":200000},"credential":"proxy"},"a2a":{"capabilities":{"push_notifications":false,"streaming":false}},"runtime":{"max_concurrent_tasks":4,"replicas":1,"resources":{"cpu":"1.0","memory":"1Gi"}}},"memory_space":{"mode":"rw"},"mcp_server":{"optional":false}};

// 기본값과 같은 리프를 지운다 (부분 일치는 다른 키만 남는다)
function dropDefaults(target, defaults) {
  if (!target || typeof target !== "object") return;
  for (const [key, def] of Object.entries(defaults)) {
    if (def !== null && typeof def === "object") dropDefaults(target[key], def);
    else if (target[key] === def) delete target[key];
  }
}

// patchAgent 가 덮어쓰는 키(폼이 다루는 것)를 뺀 나머지 — 저장해도 그대로 남는 숨은 선언이다 (#388).
// patchAgent 와 같은 원본 규칙: 이름이 다르거나 원본이 없으면 아무것도 남지 않으므로 null.
// 폼 키 목록을 patchAgent 와 함께 고친다. skillsets 는 ref 단위로 폼이 다루므로 뺀다.
export function hiddenDeclarations(original, form) {
  if (!original || original.metadata?.name !== form.name) return null;
  const doc = structuredClone(original);
  delete doc.apiVersion; delete doc.kind;
  for (const key of ["name", "version", "description", "group", "display_name"]) delete doc.metadata?.[key];
  const { spec = {} } = doc;
  delete spec.model?.provider; delete spec.model?.name;
  delete spec.promptset?.ref;
  delete spec.skillsets;
  // 폼은 ref 만 안다 — 별칭(폼이 만드는 기본 별칭과 다른 것) · 기본이 아닌 mode · writers 가 있는 space 는
  // ref 와 함께 숨은 선언이다. 폼에서 해제한 ref 는 저장하면 사라지므로 (mergeByRef) 남지 않는다
  if (spec.memory?.spaces) {
    const kept = form.memorysets ? new Set(form.memorysets) : null;
    spec.memory.spaces = spec.memory.spaces.filter((sp) => !kept || kept.has(sp.ref));
    for (const sp of spec.memory.spaces) {
      dropDefaults(sp, AGENT_DEFAULTS.memory_space);
      if (sp.as === sp.ref.split("/")[1].split("@")[0]) delete sp.as;
    }
    spec.memory.spaces = spec.memory.spaces.filter((sp) => Object.keys(pruned(sp)).some((k) => k !== "ref"));
  }
  delete spec.runtime?.image; delete spec.runtime?.env_allowlist;
  delete spec.entrypoint;
  delete spec.a2a?.enabled;
  dropDefaults(spec, AGENT_DEFAULTS.spec);
  for (const server of spec.mcp?.servers || []) dropDefaults(server, AGENT_DEFAULTS.mcp_server);
  const rest = pruned(doc);
  return Object.keys(rest).length ? rest : null;
}

// 모델을 바꿀 때 숨은 fallback 이 만드는 일을 저장 전에 알린다 — 서버 거절(`fallback repeats the primary`)의 원인이 폼에 없다
export function modelChangeNotices(original, form) {
  if (!original || original.metadata?.name !== form.name) return [];
  const model = original.spec?.model || {};
  const fallbacks = model.fallbacks || [];
  if (!fallbacks.length || (model.provider === form.provider && model.name === form.model)) return [];
  const notices = [`모델을 바꿔도 숨은 선언의 fallback ${fallbacks.length}개는 그대로 남습니다.`];
  if (fallbacks.some((f) => f.provider === form.provider && f.name === form.model)) {
    notices.push(`새 모델 ${form.provider}/${form.model} 이 숨은 fallback 과 같아 저장이 거절됩니다 — 숨은 선언의 model.fallbacks 에서 그 항목을 빼야 합니다 (매니페스트를 API/CLI 로 고칩니다).`);
  }
  return notices;
}

// 조회 응답은 선언과 같은 입력 키(별칭)로 나오므로(#387) 키를 되돌릴 필요는 없다.
// 기본값으로 채워진 null 은 응답이 만든 최상위 선택 필드(문서·metadata·spec·노드·edge 한 단계)에서만
// 걷어 낸다. 그 아래 하위 트리(노드의 model · spec.memory …)는 키의 유무가 의미라 null · "" · 빈 값을
// 포함해 그대로 둔다 (`ModelOverride` 의 `max_tokens: null` 은 "아래 계층 값을 지운다" 이다).
// 원본은 변형하지 않는다.
function dropNullKeys(object) {
  return Object.fromEntries(Object.entries(object).filter(([, v]) => v !== null && v !== undefined));
}

export function normalizeGraph(document) {
  const doc = dropNullKeys(structuredClone(document));
  if (doc.metadata) doc.metadata = dropNullKeys(doc.metadata);
  const spec = dropNullKeys(doc.spec || {});
  doc.spec = spec;
  spec.nodes = (spec.nodes || []).map(dropNullKeys);
  spec.edges = (spec.edges || []).map(dropNullKeys);
  if (spec.state) spec.state = dropNullKeys(spec.state);
  return doc;
}

// 불러온 그래프 위에 **폼이 다루는 키만** 덮어쓴 새 문서를 만든다 (#385, 에이전트의 #377 과 같은 문제).
// 폼이 다루는 키: metadata.name/version/description, spec.mode/goal/state(schema·fields)/edges/connections,
// 노드의 id/agent/input_map/output_map, service.idle.min_delay_s/max_delay_s/max_failure_streak.
// 그 밖(노드의 model·retry·timeout_s·graph, spec.memory, state.checkpointer, idle.multiplier …)은
// 원본을 깊이 그대로 보존한다. 정리(빈 값 제거)는 폼이 조립한 값에만 한다.
// 노드는 id 로 짝짓는다 — 폼에서 id 를 바꾼 노드는 새 노드라 옛 선언을 물려받지 않는다.
// 숨은 선언은 이름이 같을 때만 쓴다. 맵 칸의 원본은 불러온 그래프에서 따로 받아 새 이름에도 보존한다.
export function patchGraph(original, form, mapOriginal = original) {
  const normalized = original ? normalizeGraph(original) : null;
  const base = normalized && normalized.metadata?.name === form.name ? normalized : null;
  const doc = base || emptyGraph();
  const fresh = emptyGraph();
  doc.apiVersion = fresh.apiVersion;
  doc.kind = fresh.kind;
  doc.metadata ||= {};
  doc.spec ||= {};
  const { metadata, spec } = doc;
  put(metadata, "name", form.name);
  put(metadata, "version", form.version);
  put(metadata, "description", form.description);
  put(metadata, "display_name", form.displayName);

  spec.mode = form.mode;
  put(spec, "goal", form.goal);
  // state 의 필드 선언은 사용자가 편집한 JSON 그대로다 — 정리하지 않는다
  spec.state = { ...(base?.spec?.state?.checkpointer ? { checkpointer: base.spec.state.checkpointer } : {}), ...form.state };

  const hidden = new Map((base?.spec?.nodes || []).map((node) => [node.id, node]));
  const mapNodes = new Map((mapOriginal?.spec?.nodes || []).map((node) => [node.id, node]));
  spec.nodes = form.nodes.map((row) => {
    const node = structuredClone(hidden.get(row.id) || {});
    put(node, "id", row.id);
    put(node, "agent", row.agent);
    // 폼에서 에이전트를 골랐으면 서브그래프 선언은 대체된다 — 둘을 함께 두면 서버가 거절한다
    if (node.agent) delete node.graph;
    // 읽기 전용 맵은 텍스트가 달라져도 원본을 쓴다. 편집 가능한 맵도 무수정이면 그대로 둔다 (#426).
    for (const [key, text] of [["input_map", row.inputText], ["output_map", row.outputText]]) {
      const source = row.mapSourceId === null ? undefined : mapNodes.get(row.mapSourceId ?? row.id)?.[key];
      const map = source && (!pairsEditable(source) || text === asCell(formatPairs(source)))
        ? structuredClone(source) : parsePairs(text);
      if (Object.keys(map).length) node[key] = map; else delete node[key];
    }
    return node;
  });
  spec.edges = form.edges.map((edge) => pruneEmpty({
    from: edge.from, to: edge.to, condition: edge.condition, max_iterations: edge.maxIterations,
  }));
  spec.connections = form.connections.map(({ caller, callee }) => pruneEmpty({ caller, callee }));

  if (form.mode === "service") {
    const service = { ...spec.service };
    service.idle = { ...service.idle, min_delay_s: form.service.minDelay, max_delay_s: form.service.maxDelay };
    service.max_failure_streak = form.service.failureStreak;
    spec.service = service;
  } else delete spec.service;
  return doc;
}

// select 옵션 목록에 카탈로그에 없는 선택 값을 덧붙인다. 옵션에 없는 값은 select 에 올라가지
// 못해 폼 값이 비어 읽히고, 저장이 그 선언을 조용히 지우기 때문이다 (#377).
export const UNLISTED_SUFFIX = " (카탈로그에 없음)";

export function withSelected(pairs, selectedValues) {
  const listed = new Set(pairs.map(([value]) => value));
  const extra = [...new Set(selectedValues)]
    .filter((value) => value && !listed.has(value))
    .map((value) => [value, `${value}${UNLISTED_SUFFIX}`]);
  return [...pairs, ...extra];
}

// 편집기 폼의 텍스트 필드는 빈 문자열을 남긴다 — 선언에서는 없는 값이어야 한다
export function pruneEmpty(value) {
  if (Array.isArray(value)) return value.map(pruneEmpty);
  if (value && typeof value === "object") {
    const out = {};
    for (const [k, v] of Object.entries(value)) {
      if (v === "" || v === null || v === undefined) continue;
      out[k] = pruneEmpty(v);
    }
    return out;
  }
  return value;
}

// 노드 표의 한 칸(`key=source, key2=source2`)과 선언의 매핑 사이를 옮긴다.
// 편집기가 이 값을 만들지 못하면 노드는 빈 입력을 받고, 템플릿의 필수 변수가
// 채워지지 않아 run 이 시작된 뒤에야 MOD_004 로 죽는다 (#260).
export function parsePairs(text) {
  const pairs = {};
  for (const chunk of String(text || "").split(",")) {
    const item = chunk.trim();
    if (!item) continue;
    const at = item.indexOf("=");
    if (at < 0) continue;
    const key = item.slice(0, at).trim();
    const value = item.slice(at + 1).trim();
    if (key && value) pairs[key] = value;
  }
  return pairs;
}

// <input type=text> 가 값으로 돌려주는 모양 — 개행이 지워지고 rows() 가 앞뒤를 자른다
const asCell = (text) => text.replace(/[\r\n]/g, "").trim();

export function formatPairs(pairs) {
  return Object.entries(pairs || {})
    .map(([key, value]) => `${key}=${typeof value === "string" ? value : JSON.stringify(value)}`)
    .join(", ");
}

// 구분자 · 타입뿐 아니라 trim/개행 제거/빈 값 생략까지 실제 칸의 왕복과 비교한다.
export function pairsEditable(pairs) {
  const entries = Object.entries(pairs || {});
  const parsed = parsePairs(asCell(formatPairs(pairs)));
  return Object.keys(parsed).length === entries.length && entries.every(([key, value]) =>
    typeof value === "string" && !/[,=]/.test(key + value)
    && Object.hasOwn(parsed, key) && parsed[key] === value);
}

// 노드 하나의 기본 input_map — 템플릿의 필수 변수를 같은 이름의 state 필드에서 끌어온다.
// 대부분의 배선이 이 모양이므로 편집기가 미리 채워 준다.
export function suggestInputMap(required) {
  return Object.fromEntries((required || []).map((name) => [name, `state.${name}`]));
}

// 재료 경로 하나가 빌드 컨텍스트 레이아웃(#263)을 따르는지 — 문제가 없으면 null.
// **서버의 `aaestro.materials.check_path` 와 같은 규칙**이다. 판정은 서버가 하고, 여기서는
// 저장을 누르기 전에 보이게만 한다. 두 규칙이 어긋나지 않는지는 브라우저 E2E 가 같은 경로
// 표로 양쪽을 대조해 확인한다.
export const MATERIAL_DOCKERFILE = "Dockerfile";
export const MATERIAL_SOURCE_ROOT = "src";

export function materialPathProblem(path) {
  const value = String(path ?? "");
  if (!value || value !== value.trim()) return "경로가 비었거나 앞뒤에 공백이 있습니다";
  if (value.startsWith("/") || value.includes(":") || value.includes("\\")) {
    return "상대 경로(posix)여야 합니다";
  }
  const parts = value.split("/");
  if (parts.some((part) => part === "." || part === "..")) return "빌드 컨텍스트를 벗어납니다";
  if (parts.some((part) => part === "")) return "정규화된 경로여야 합니다 (빈 구간·끝 슬래시 없음)";
  if (value === MATERIAL_DOCKERFILE) return null;
  if (parts[0] === MATERIAL_SOURCE_ROOT && parts.length > 1) return null;
  return `${MATERIAL_DOCKERFILE} 이거나 ${MATERIAL_SOURCE_ROOT}/ 아래여야 합니다`;
}

// 그래프가 쓰는 에이전트 이름 — 노드의 `agents/<name>@<version>` 에서 뽑는다 (중복 없이)
export function agentsOfGraph(graph) {
  const names = (graph?.spec?.nodes || [])
    .map((node) => String(node.agent || "").split("/")[1]?.split("@")[0])
    .filter(Boolean);
  return [...new Set(names)];
}

// 배포 전에 보여 줄 빌드 문제 — 재료가 있는데 그 버전이 `built` 가 아닌 에이전트.
// 서버의 배포 게이트(#266, #383)와 같은 판정이다: 상태가 `built` 가 아니거나 기록의 태그가
// 기대 태그와 다르면 미빌드. 빌드 표면이 꺼져 조회가 안 되면 경고하지 않고, 옛 서버처럼
// expected_image 가 없으면 상태만 본다
export function unbuiltAgents(images) {
  return images.filter(
    (image) =>
      image &&
      image.needs_build &&
      (image.status !== "built" ||
        (image.expected_image != null && image.image !== image.expected_image)),
  );
}

export function moduleRef(type, name, version) {
  return `${type}/${name}@${version}`;
}

// 목록의 키 → 화면에 보일 이름. 표시 이름이 없으면 키, 같은 이름이 겹치면 키 앞부분을 붙여 가른다.
// 키는 ULID 라 앞부분이 시각이다 — 겹친 무리 안에서 서로 달라지는 가장 짧은 길이 (최소 8자) 를 쓴다.
export function shownNames(items) {
  const base = (i) => i.display_name || i.name;
  const groups = new Map();
  for (const i of items) groups.set(base(i), [...(groups.get(base(i)) || []), i.name]);
  const shown = new Map();
  for (const [label, keys] of groups) {
    let n = 8;
    if (keys.length > 1) while (n < Math.max(...keys.map((k) => k.length)) && new Set(keys.map((k) => k.slice(0, n))).size < keys.length) n += 1;
    for (const k of keys) shown.set(k, keys.length > 1 ? `${label} · ${k.slice(0, n)}` : label);
  }
  return shown;
}

export function bumpPatch(version) {
  const parts = String(version).split(".").map((p) => parseInt(p, 10));
  if (parts.length !== 3 || parts.some(Number.isNaN)) return version;
  parts[2] += 1;
  return parts.join(".");
}
