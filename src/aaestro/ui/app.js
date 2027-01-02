// 페이지 글루 — DOM 만 다룬다. REST 는 client.js 가, 선언 문서의 모양도 client.js 가 안다.
import { agentsOfGraph, ApiError, bumpPatch, compactionSummary, shownNames, createClient, decisionBody, formatPairs,
  hiddenDeclarations, materialPathProblem, steerState, modelChangeNotices, moduleRef, normalizeGraph, pairsEditable, patchAgent, patchGraph, revocationsFor, ruleState, suggestInputMap,
  unbuiltAgents, UNLISTED_SUFFIX, UNSTEERABLE_REASONS, unsteerableReason, withSelected } from "./client.js";

const $ = (selector) => document.querySelector(selector);
const el = (tag, props = {}, children = []) => {
  const node = Object.assign(document.createElement(tag), props);
  for (const child of children) node.append(child);
  return node;
};

// 카탈로그 problem — 어느 파일이 왜 읽히지 않았는지, 스키마 위반이면 어느 키가 왜인지 (#412). 값은 서버가 싣지 않는다
const problemItem = (p) => el("li", { textContent: `${p.path}: ${p.code} ${p.message}${p.reason ? ` (${p.reason})` : ""}` },
  (p.errors || []).length ? [el("ul", {}, p.errors.map((e) => el("li", { textContent: `${e.field}: ${e.problem}` })))] : []);

// 보이지 않거나 글 방향 · 줄을 바꾸는 문자를 \u202e 같은 표기로 — 적힌 값이 화면을 흉내 내지 못하게 (#1303)
const visibleText = (text) => text.replace(/[\p{C}\p{Zl}\p{Zp}\p{DI}]/gu, (c) => {
  const hex = c.codePointAt(0).toString(16);
  return hex.length > 4 ? `\\u{${hex}}` : `\\u${hex.padStart(4, "0")}`;
});
// 외부 접속 대상 — 서버가 다르다고 알린 실제 연결 이름은 적힌 값과 다른 블록에 그린다:
// 같은 글 흐름에 두면 URL 에 적은 문구가 진짜 표시로 읽힌다
const targetItem = (t) => el("li", {}, [`${t.kind}${t.server ? ` · ${t.server}` : ""} · `,
  el("code", { className: "target-written", textContent: visibleText(t.target) }),
  ...(t.connects_to === undefined ? [] : [el("div", { className: "target-actual" }, t.connects_to === null
    ? [el("strong", { textContent: "연결할 수 없는 호스트 이름입니다" })]
    : [el("strong", { textContent: "실제 연결" }), el("code", { textContent: t.connects_to })])])]);
// 선언 문서의 외부 접속 대상을 비교할 키로 — 서버의 external_targets 와 같은 항목이다. 이름은 이 대상만으로
// 정해지므로 키가 같으면 이름도 같다 (metadata.version 은 같은 버전의 다른 내용을 놓친다)
const targetsKey = (targets) => JSON.stringify(targets.map((t) => JSON.stringify([t.kind, t.server || "", t.target])).sort());
const declaredKey = ({ spec }) => targetsKey([
  ...(spec.runtime?.egress || []).map((target) => ({ kind: "egress", target })),
  ...(spec.mcp?.servers || []).flatMap((s) => [
    ...(s.url ? [{ kind: "mcp", server: s.name, target: s.url }] : []),
    ...(s.sidecar ? [{ kind: "sidecar", server: s.name, target: s.sidecar.image }] : []),
  ]),
]);
// 선언 전문 (JSON) 아래에는 표기와 실제 이름이 다른 대상만 적는다. 서버의 지금 선언이 화면의 doc 과
// 다르면 null — 다른 선언의 이름을 옆에 두지 않는다
async function renamedTargets(name, doc) {
  const { targets } = await api.agentExternalAccess(name);
  return targetsKey(targets) === declaredKey(doc)
    ? targets.filter((t) => t.connects_to !== undefined).map(targetItem) : null;
}
const staleTargets = () => [el("li", { className: "target-stale",
  textContent: "서버의 외부 접속 선언이 이 화면과 다릅니다 — 에이전트를 다시 불러와 실제 연결 이름을 확인하세요" })];

// 모든 클라이언트가 같은 401 처리를 쓴다 — 세션이 끝나면 어느 호출이든 로그인 양식을 되살린다
// 교체된 옛 클라이언트의 늦은 401 은 무시한다 — 새로 로그인한 세션 화면을 지우지 않게.
// Bearer 토큰 거부는 세션 만료가 아니다 — 토큰이 있으면 서버가 쿠키를 보지 않으므로 (control.py
// `_or_session`) 유효한 쿠키 세션이 있어도 토큰 쪽 401 이 난다. 그 401 로 세션 표시를 지우지 않는다 —
// connect() 의 catch 가 "토큰 거부" 로 따로 알린다
let apiUsesToken = false;
// 가입 계정 (user) 세션의 역할 (#1104) — 운영자 라우트는 전부 401 이 정상이라 그 401 로 세션을 지우지 않는다
let sessionRole = null;
const clientWith = (token) => {
  const client = createClient({ token: token || null, onUnauthorized: () => {
    if (client !== api || token) return;
    if (sessionRole === "user") confirmUserSessionEnd();
    else sessionLost();
  } });
  apiUsesToken = Boolean(token);
  return client;
};
let api = clientWith(sessionStorage.getItem("aaestro.token"));
// 권한 조회 순번 — 같은 에이전트를 다시 부르면 앞선 응답은 버린다 (loadAccess)
let accessSequence = 0;
const status = (text, failed = false) => {
  const line = $("#status");
  line.textContent = text;
  line.className = failed ? "status-failed" : "muted";
};
const report = (err) => {
  status(err instanceof ApiError ? err.message : String(err), true);
  return null;
};

// --- 인증 / 탭 -------------------------------------------------------------------

$("#auth").addEventListener("submit", async (event) => {
  event.preventDefault();
  const token = $("#token").value.trim();
  sessionStorage.setItem("aaestro.token", token);
  api = clientWith(token);
  await connect();
});

// 로그인 (#1101) — control plane 이 로그인을 켰을 때만 양식을 보인다. 토큰 연결은 "토큰으로 연결" 에 남는다
let loginEnabled = false;
let signupEnabled = false;
const showSession = (user, role = null) => {
  sessionRole = user ? role : null;
  const isUser = sessionRole === "user";
  document.querySelectorAll("[data-operator]").forEach((node) => { node.hidden = isUser; });
  $("#token-auth").hidden = isUser;
  if (isUser && document.querySelector("#tabs button.active")?.hidden) {
    document.querySelector("#tabs button[data-tab=catalog]").click();
  }
  $("#login").hidden = Boolean(user) || !loginEnabled;
  $("#signup-auth").hidden = Boolean(user) || !signupEnabled;
  $("#session").hidden = !user;
  $("#session-user").textContent = user || "";
  // 계정 탭은 운영자 권한이 확인된 연결 (connect 성공) 에서만 보인다
  if (!user || role === "user") showAccountsTab(false);
  if (!user) clearMaterials(); // 세션이 끝나면 앞 사용자의 재료 · 빌드 상태를 남기지 않는다
  if (!user || isUser) clearSessions(); // 운영자 탭이라 가입 계정 · 로그아웃 화면에 남기지 않는다
};
// 가입 계정은 자기 카탈로그와 저작 화면만 읽는다.
const userSession = async () => {
  clearAccess();
  $("#health").textContent = "로그인됨 (일반 사용자)";
  $("#health").className = "status-ready";
  try { await loadCatalog(); }
  catch (err) { report(err); }
};
// 로그인 · 가입 직후 — 역할은 서버가 쿠키로 답한 것을 쓴다. 조회가 실패하면 대체 역할로 (가입은 언제나 user)
async function enterSession(fallbackUser, fallbackRole = null) {
  let login = { user: fallbackUser, role: fallbackRole };
  try { login = await api.loginStatus(); } catch (err) { report(err); }
  showSession(login.user || fallbackUser, login.role);
  status("");
  if (login.role === "user") await userSession();
  else await connect();
}
// 보호 호출의 401 — 로그인이 켜져 있으면 세션이 끝난 것이다. client.js 의 onUnauthorized 하나로만 온다
function sessionLost() {
  if (!loginEnabled || sessionEnding) return;
  if (!$("#session").hidden) return endSession("로그인 필요", true);
  showSession(null);
  $("#health").textContent = "로그인 필요";
  $("#health").className = "status-failed";
}
// 세션이 끝나면 화면을 통째로 다시 불러온다 — 앞 계정의 화면 상태 (편집기 폼 · 불러온 선언 · 목록) 를
// 요소마다 비우지 않는다. 이어 오는 401 · 주기 갱신은 sessionEnding 이 막는다
let sessionEnding = false;
const NOTICE_KEY = "aaestro.notice";
// text 가 없으면 안내 없이 다시 불러온다 (토큰 연결에서 계정으로 갈아탈 때)
function endSession(text, failed) {
  if (sessionEnding) return;
  sessionEnding = true;
  try { if (text) sessionStorage.setItem(NOTICE_KEY, JSON.stringify({ text, failed })); }
  finally { location.reload(); } // 안내를 못 남겨도 화면은 다시 불러온다
}
// 일반 사용자 (user) 의 401 은 운영자 라우트의 정상 거절과 같아 가를 수 없다 — 세션이 있는지 한 번 다시 묻는다
let confirmingUserSession = false;
async function confirmUserSessionEnd() {
  if (confirmingUserSession || sessionEnding) return;
  confirmingUserSession = true;
  const client = api;
  try {
    const login = await client.loginStatus();
    // 기다리는 사이 클라이언트가 바뀌었으면 (토큰 연결 · 로그인) 옛 연결의 답이다. unavailable 은 저장소를 못 읽은 것 — 모름이다
    if (client === api && !login.user && !login.unavailable) endSession("로그인 필요", true);
  } catch { /* 조회 실패는 세션이 끝났다는 증거가 아니다 */ } finally { confirmingUserSession = false; }
}
const hasSessionShown = () => Boolean($("#session-user").textContent);
// 주기 갱신은 세션이 있을 때만 요청한다 — 로그인이 꺼졌거나 토큰 연결이면 늘 있고, 아니면 표시된 사용자가 있어야 한다
const hasSession = () => !sessionEnding && (!loginEnabled || apiUsesToken || hasSessionShown());
const forgetToken = () => {
  sessionStorage.removeItem("aaestro.token");
  $("#token").value = "";
  api = clientWith(null);
  clearAccess();
};

const loginRefusal = (err) => {
  const code = err instanceof ApiError ? err.code : null;
  if (code === "LOGIN_001") return "아이디 또는 비밀번호가 틀렸습니다";
  // 동시 해시 상한 · 장부 가득 참 (busy) 은 곧 풀리고, 이름별 잠금은 15분이다
  if (code === "LOGIN_002") return err.details.kind === "busy" ? "로그인 요청이 몰렸습니다 — 잠시 뒤 다시 시도하세요" : "로그인 시도가 너무 많습니다 — 15분 뒤 다시 시도하세요";
  // fetch · JSON 해석 실패, 5xx, 400 (요청 헤더 · 본문 거절) — 비밀번호 탓이 아니다
  return "로그인 서버에 연결하지 못했습니다 — 잠시 뒤 다시 시도하세요";
};

$("#login").addEventListener("submit", async (event) => {
  event.preventDefault();
  const username = $("#login-username").value.trim();
  try {
    await api.login(username, $("#login-password").value);
  } catch (err) {
    status(loginRefusal(err), true);
    return;
  } finally {
    $("#login-password").value = "";
  }
  // 계정 세션이 이긴다 — 남은 (틀렸거나 회전된) 토큰이 Authorization 으로 실리면 쿠키를 보지 않는다
  const viaToken = apiUsesToken; // 토큰 운영자의 화면 상태가 새 계정에 남지 않게
  forgetToken();
  if (viaToken) return endSession(null);
  await enterSession(username);
});

const signupRefusal = (err) => {
  const code = err instanceof ApiError ? err.code : null;
  // 모르는 · 쓴 · 만료된 코드는 서버가 가르지 않는다 (한 응답)
  if (code === "LOGIN_003") return "초대 코드가 맞지 않습니다 — 없거나 이미 쓰였거나 만료된 코드입니다";
  if (code === "LOGIN_004") return "이미 쓰이는 아이디입니다 — 다른 아이디를 고르세요";
  if (code === "LOGIN_005") return "가입할 수 있는 계정 수가 다 찼습니다 — 운영자에게 문의하세요";
  if (code === "LOGIN_002") return loginRefusal(err);
  if (code?.startsWith("VAL_")) return "형식이 맞지 않습니다 — 아이디는 소문자 · 숫자 · _ . - 1~64자 (. · .. 제외), 비밀번호는 12~1024자";
  return "가입 서버에 연결하지 못했습니다 — 잠시 뒤 다시 시도하세요";
};

$("#signup").addEventListener("submit", async (event) => {
  event.preventDefault();
  const username = $("#signup-username").value.trim();
  $("#signup-error").textContent = "";
  try {
    await api.signup($("#signup-code").value.trim(), username, $("#signup-password").value);
  } catch (err) {
    $("#signup-error").textContent = signupRefusal(err);
    return;
  } finally {
    $("#signup-password").value = "";
  }
  $("#signup-code").value = "";
  const viaToken = apiUsesToken;
  forgetToken();
  if (viaToken) return endSession(null);
  await enterSession(username, "user");
});

$("#logout").addEventListener("click", async () => {
  try { await api.logout(); } catch (err) { report(err); return; }
  // 토큰으로도 연결했다면 그 자격도 버린다 — 로그아웃 뒤에 권한이 남지 않게
  forgetToken();
  endSession("로그아웃됨", false);
});

async function startSession() {
  // 안내는 시작에서 꺼내 둔다 — connect 를 기다리는 사이 로그아웃이 남긴 새 안내를 옛 기동 흐름이 먹지 않게
  const notice = sessionStorage.getItem(NOTICE_KEY);
  sessionStorage.removeItem(NOTICE_KEY);
  try {
    const login = await api.loginStatus();
    loginEnabled = login.enabled === true;
    signupEnabled = login.signup === true;
    showSession(login.user || null, login.role || null);
  } catch (err) { report(err); }
  // 로그인을 끈 control plane 은 토큰 연결이 유일한 길이다 — 접어 두지 않는다
  $("#token-auth").open = !loginEnabled || Boolean($("#token").value);
  if (sessionRole === "user" && !apiUsesToken) await userSession();
  else await connect();
  // 다시 불러오기 전에 남긴 안내 — connect() 의 401 표시가 덮지 않게 마지막에 보인다
  if (notice && !hasSessionShown()) {
    try {
      const { text, failed } = JSON.parse(notice);
      $("#health").textContent = text;
      $("#health").className = failed ? "status-failed" : "muted";
    } catch { /* 깨진 안내는 건너뛴다 */ }
  }
}

async function connect() {
  // 기다리는 사이 클라이언트가 바뀌면 (토큰 교체 · 로그인) 이 연결의 결과는 새 연결의 표시를 덮지 않는다
  const client = api;
  clearAccess(); // 앞 연결의 규칙 표 · 승인 버튼을 새 연결 아래 남기지 않는다
  clearSessions();
  try {
    await client.health();
    await client.graphs(); // 인증이 걸린 첫 호출 — 토큰이 틀리면 여기서 401
    if (client !== api) return;
    $("#health").textContent = "연결됨";
    $("#health").className = "status-ready";
    showAccountsTab(true);
    // 표시 이름이 카탈로그에서 오므로 표보다 먼저 — 카탈로그가 실패해도 배포 · run 표는 뜬다
    const catalogFailure = await loadCatalog().then(() => null, (err) => err);
    // clearSessions 로 비운 세션 탭을 보고 있었다면 새 연결로 다시 그린다
    if (document.querySelector("#tabs button[data-tab=sessions]").classList.contains("active")) refreshSessionsTab();
    await Promise.all([loadDeployments(), loadRuns()]);
    if (catalogFailure) throw catalogFailure;
  } catch (err) {
    if (client !== api) return;
    // 쿠키 세션의 401 은 clientWith 의 sessionLost 가 이미 양식을 되살리고 표시를 바꿨다 —
    // Bearer 토큰 거부는 세션 만료가 아니라 (clientWith 가 그 401 로는 sessionLost 를 부르지
    // 않는다) 여기서 "토큰 거부" 로 알린다. 유효한 세션의 표시는 그대로 둔다
    if (err instanceof ApiError && err.status === 401 && loginEnabled && !apiUsesToken) return;
    // 토큰 거부만 운영자 권한을 잃은 것이다 — graphs 가 통한 뒤의 다른 실패는 탭을 남긴다
    if (err instanceof ApiError && err.status === 401) showAccountsTab(false);
    $("#health").textContent = err instanceof ApiError && err.status === 401 ? "토큰 거부" : "연결 실패";
    $("#health").className = "status-failed";
    report(err);
  }
}

for (const button of document.querySelectorAll("#tabs button")) {
  button.addEventListener("click", () => {
    document.querySelectorAll("#tabs button").forEach((b) => b.classList.toggle("active", b === button));
    document.querySelectorAll(".tab").forEach((t) => t.classList.toggle("active", t.id === `tab-${button.dataset.tab}`));
  });
}

// --- 카탈로그 (#240) ------------------------------------------------------------

const catalog = { agents: [], graphs: [], groups: [], modules: {}, agentNames: new Map(), graphNames: new Map() };
// 키 → 화면 이름 (표시 이름 또는 키). 카탈로그에 없는 키는 키 그대로 보인다
const agentShown = (key) => catalog.agentNames.get(key) ?? key;
const graphShown = (key) => catalog.graphNames.get(key) ?? key;

async function loadCatalog() {
  const [agents, graphs, groups, moduleResults] = await Promise.all([
    api.agents(), api.graphs(), api.groups(),
    Promise.allSettled([
      api.modules("skillsets"), api.modules("promptsets"), api.modules("memorysets"),
      api.modules("skillpacks"), api.modules("decisionsets"),
    ]),
  ]);
  const moduleTypes = ["skillsets", "promptsets", "memorysets", "skillpacks", "decisionsets"];
  const results = moduleResults.map((result, index) => {
    if (result.status === "fulfilled") return result.value;
    const err = result.reason;
    const code = err instanceof ApiError ? err.code || `HTTP ${err.status}`
      : err instanceof TypeError ? "NETWORK_ERROR" : err?.name || "Error";
    const message = err instanceof ApiError
      ? (err.code ? err.message.slice(err.code.length + 2) : err.detail || "")
      : String(err?.message || err);
    return { items: [], problems: [{ path: `modules/${moduleTypes[index]}`, code, message }], warnings: [] };
  });
  const [skillsets, promptsets, memorysets, skillpacks, decisionsets] = results;
  catalog.agents = agents.items; catalog.graphs = graphs.items; catalog.groups = groups.items;
  catalog.agentNames = shownNames(agents.items); catalog.graphNames = shownNames(graphs.items);
  catalog.modules = { skillsets: skillsets.items, promptsets: promptsets.items, memorysets: memorysets.items,
    skillpacks: skillpacks.items, decisionsets: decisionsets.items };

  fill("#catalog-agents", agents.items, (a) => `${agentShown(a.name)}@${a.version} — ${a.model.provider}/${a.model.name}`, (a) => api.agent(a.name),
    (a) => a.external_access?.state === "pending" ? "외부 접속 승인 대기"
      : a.external_access?.state === "approved" ? "외부 접속 승인됨" : null,
    async (a, doc) => await renamedTargets(a.name, doc) || staleTargets());
  fill("#catalog-graphs", graphs.items, (g) => `${graphShown(g.name)}@${g.version} (${g.mode}, ${g.nodes} nodes)`, (g) => api.graph(g.name));
  fill("#catalog-groups", groups.items, (g) => g.name, (g) => Promise.resolve(g));
  const modules = Object.entries(catalog.modules).flatMap(([type, items]) => items.map((m) => ({ type, ...m })));
  fill("#catalog-modules", modules, (m) => `${m.type}/${m.name} @ ${m.versions.join(", ")}`, (m) => Promise.resolve(m));

  const problems = [...agents.problems, ...graphs.problems, ...groups.problems,
    ...results.flatMap((result) => result.problems)];
  const warnings = results.flatMap((result) => result.warnings || []);
  $("#catalog-problems").replaceChildren(...problems.map(problemItem),
    ...warnings.map((warning) => el("li", { className: "warning", textContent: `경고 — ${warning}` })));

  const accessShown = $("#access-agent").value;
  fillSelect("#access-agent", agents.items.map((a) => [a.name, `${agentShown(a.name)}@${a.version}`]));
  if ($("#access-agent").value !== accessShown) clearAccess(); // 이벤트 없이 선택이 바뀌었다
  fillSelect("#agent-load-select", agents.items.map((a) => [a.name, `${agentShown(a.name)}@${a.version}`]));
  fillSelect("#graph-load-select", graphs.items.map((g) => [g.name, `${graphShown(g.name)}@${g.version}`]));
  fillSelect("#deploy-graph", graphs.items.map((g) => [g.name, `${graphShown(g.name)}@${g.version}`]));
  if (sessionRole !== "user") checkDeployable();
  fillSelect("select[name=group]", [["", "(없음)"], ...groups.items.map((g) => [g.name, g.name])], true, true);
  fillSelect("select[name=promptset]", versionsOf("promptsets"), true, true);
  fillSelect("select[name=skillsets]", versionsOf("skillsets"), true, true);
  fillSelect("select[name=memorysets]", versionsOf("memorysets"), true, true);
}

function versionsOf(type) {
  return (catalog.modules[type] || []).flatMap((m) => m.versions.map((v) => [moduleRef(type, m.name, v), moduleRef(type, m.name, v)]));
}

function fill(selector, items, label, detail, badge = () => null, names = () => []) {
  $(selector).replaceChildren(
    ...items.map((item) => {
      const state = item.external_access?.state;
      const badgeText = badge(item);
      return el("li", { onclick: async () => {
      try {
        const shown = await detail(item);
        const shownNames = await names(item, shown);
        $("#catalog-detail").textContent = JSON.stringify(shown, null, 2); $("#catalog-detail").className = "detail";
        $("#catalog-detail-names").replaceChildren(...shownNames);
      }
      catch (err) { report(err); }
      } }, [el("span", { textContent: label(item) }), ...(badgeText ? [el("span", {
        className: `external-badge external-badge-${state}`, textContent: badgeText,
      })] : [])]);
    }),
  );
}

// keepUnlisted: 카탈로그에 없는 선택(불러온 선언의 값)도 옵션으로 남긴다 — 에이전트 폼용 (#377)
function fillSelect(selector, pairs, keep = true, keepUnlisted = false) {
  const select = $(selector);
  // 다중 select 는 선택된 값 전부를 복원해야 한다 — select.value 는 첫 하나뿐이다
  const current = keep ? [...select.selectedOptions].map((o) => o.value) : [];
  // 사용자(또는 불러온 문서)가 아무것도 고르지 않은 단일 select 는 비워 둔 채 유지한다
  const keepNone = keep && !select.multiple && select.options.length > 0 && select.selectedIndex === -1;
  const options = keepUnlisted ? withSelected(pairs, current) : pairs;
  select.replaceChildren(...options.map(([value, text]) => el("option", { value, textContent: text })));
  const wanted = new Set(current);
  if (wanted.size) [...select.options].forEach((o) => { o.selected = wanted.has(o.value); });
  else if (keepNone) select.selectedIndex = -1;
}

// --- 그래프 편집기 (#242) --------------------------------------------------------

const graphForm = $("#graph-form");
function syncServiceFields(isService) {
  // hidden 만으로는 부족하다 — required 필드가 mission 모드에서도 폼 제출을 막는다.
  // disabled 는 constraint validation 과 값 읽기 양쪽에서 그 필드를 뺀다
  const fieldset = $("#graph-service");
  fieldset.hidden = !isService;
  fieldset.disabled = !isService;
}
graphForm.mode.addEventListener("change", () => syncServiceFields(graphForm.mode.value === "service"));

const rowFactories = {
  node: () => [
    el("input", { name: "node_id", placeholder: "planner" }),
    el("select", { name: "node_agent" }),
    el("input", { name: "node_input", placeholder: "query=state.query" }),
    el("input", { name: "node_output", placeholder: "plan=output.plan" }),
  ],
  edge: () => [el("input", { name: "edge_from", placeholder: "START" }), el("input", { name: "edge_to", placeholder: "END" }),
    el("input", { name: "edge_condition", placeholder: "state.needs_research" }), el("input", { name: "edge_max", type: "number", min: 1 })],
  connection: () => [el("input", { name: "conn_caller" }), el("input", { name: "conn_callee" })],
};
const tables = { node: "#graph-nodes", edge: "#graph-edges", connection: "#graph-connections" };

function addRow(kind, values = []) {
  const cells = rowFactories[kind]();
  cells.forEach((cell, i) => {
    if (cell.tagName === "SELECT") {
      const pairs = catalog.agents.map((a) => [`agents/${a.name}@${a.version}`, `${agentShown(a.name)}@${a.version}`]);
      // 카탈로그에 없는 에이전트도 옵션으로 올린다 — 안 그러면 첫 옵션이 저장 본문에 조용히 실린다 (#385)
      cell.replaceChildren(...withSelected(pairs, [values[i]]).map(([value, text]) => el("option", { value, textContent: text })));
    }
    if (values[i] !== undefined && values[i] !== null) cell.value = values[i];
    // 서브그래프 노드는 에이전트가 없다 — 첫 옵션을 고르지 않는다
    if (cell.tagName === "SELECT" && values[i] === "") cell.selectedIndex = -1;
  });
  const remove = el("button", { type: "button", textContent: "✕", onclick: (e) => e.target.closest("tr").remove() });
  const row = el("tr", {}, [...cells.map((c) => el("td", {}, [c])), el("td", {}, [remove])]);
  if (kind === "node") {
    for (const cell of cells.slice(0, 2)) {
      cell.addEventListener("change", () => suggestNodeInput(row));
    }
  }
  $(`${tables[kind]} tbody`).append(row);
  return row;
}
for (const button of document.querySelectorAll("[data-add]")) button.addEventListener("click", () => addRow(button.dataset.add));

// 노드가 물린 에이전트의 promptset 에서, 그 노드 id 템플릿의 필수 변수를 찾는다.
// 검증(#260)이 요구하는 값이므로 편집기가 먼저 알려 준다 — 규칙을 외우게 하지 않는다.
const promptsetCache = new Map();

async function requiredVariables(agentRef, nodeId) {
  const agentName = agentRef.split("/")[1]?.split("@")[0];
  if (!agentName || !nodeId) return [];
  try {
    const manifest = await api.agent(agentName);
    const ref = manifest.spec?.promptset?.ref;
    if (!ref) return [];
    if (!promptsetCache.has(ref)) {
      const [, rest] = ref.split("/");
      const [name, version] = rest.split("@");
      promptsetCache.set(ref, await api.module("promptsets", name, version));
    }
    const template = promptsetCache.get(ref)?.spec?.templates?.[nodeId];
    return Object.entries(template?.variables || {})
      .filter(([, spec]) => spec?.required)
      .map(([name]) => name);
  } catch {
    return []; // 못 알아내면 조용히 비워 둔다 — 검증이 잡는다
  }
}

async function suggestNodeInput(row) {
  const cell = row.querySelector("[name=node_input]");
  const idCell = row.querySelector("[name=node_id]");
  const agentCell = row.querySelector("[name=node_agent]");
  if (cell.readOnly || cell.value.trim()) return; // 원본 보존 칸이나 사람이 적은 것을 덮지 않는다
  const id = idCell.value.trim();
  const agentRef = agentCell.value;
  const required = await requiredVariables(agentRef, id);
  // 조회하는 동안 사람이 타이핑했거나 행이 바뀌었을 수 있다 — 늦게 온 응답이
  // 그것을 덮으면 쓰던 값이 사라지거나 옛 노드의 변수가 채워진다
  if (!required.length) return;
  if (cell.value.trim() || idCell.value.trim() !== id || agentCell.value !== agentRef) return;
  if (!row.isConnected) return;
  cell.value = formatPairs(suggestInputMap(required));
  status(`${id}: 템플릿이 요구하는 ${required.join(", ")} 를 채웠습니다`);
}

function rows(kind) {
  return [...document.querySelectorAll(`${tables[kind]} tbody tr`)].map((tr) => {
    const values = [...tr.querySelectorAll("input, select")].map((i) => i.value.trim());
    if (kind === "node") values.push(tr.dataset.mapSourceId);
    return values;
  });
}

// 인라인 필드가 있으면 그것이 state 다 — schema import ref 는 한 버전만 남는 옛 방식이다.
// 둘 다 보내면 서버가 거부해 운영자가 어느 쪽인지 고르게 한다
function stateDeclaration(f) {
  const fields = f.state_fields.value.trim();
  const schema = f.state_schema.value.trim();
  const state = {};
  if (fields) {
    try { state.fields = JSON.parse(fields); } catch (err) { throw new Error(`state 필드가 JSON 이 아니다: ${err.message}`); }
  }
  if (schema) state.schema = schema;
  return state;
}

// 불러온 그래프 — 폼이 모르는 선언을 저장 때 보존하는 기준이다 (#385). 새 그래프면 null
let loadedGraph = null;
// 맵 칸은 저장 대상 이름 · 노드 id 를 바꿔도 화면을 채운 원본을 계속 가리킨다.
let graphMapSource = null;

function graphDocument(base) {
  const f = graphForm;
  const optional = (input) => (input ? Number(input) : "");
  return patchGraph(base, {
    name: f.name.value.trim(),
    version: f.version.value.trim(),
    description: f.description.value.trim(),
    displayName: f.display_name.value.trim(),
    mode: f.mode.value,
    goal: f.goal.value.trim(),
    state: stateDeclaration(f),
    nodes: rows("node").map(([id, agent, input, output, mapSourceId]) => ({
      id, agent, inputText: input, outputText: output, mapSourceId: mapSourceId ?? null,
    })),
    edges: rows("edge").map(([from, to, condition, max]) => ({ from, to, condition, maxIterations: optional(max) })),
    connections: rows("connection").map(([caller, callee]) => ({ caller, callee })),
    service: { minDelay: Number(f.idle_min.value), maxDelay: Number(f.idle_max.value), failureStreak: Number(f.failure_streak.value) },
  }, graphMapSource || base);
}

// 저장 대상 이름의 서버 선언이 원본이다 (에이전트의 agentBase 와 같은 규칙) — 없는 이름(404)은 새 그래프
async function graphBase(name) {
  if (!name) return null;
  if (loadedGraph?.metadata?.name === name) return loadedGraph;
  try { return normalizeGraph(await api.graph(name)); }
  catch (err) {
    if (err instanceof ApiError && err.status === 404) return null;
    throw err;
  }
}

// 새 선언의 키는 서버가 발급한다 (#1133) — 검증은 자리 표시 키로 하고 저장 본문에는 키를 싣지 않는다
const NEW_KEY = "new-declaration";
// 저장을 빠르게 두 번 눌러도 새 선언이 둘 생기지 않게 — 진행 중이면 두 번째는 버린다
const once = (handler) => {
  let busy = false;
  return async (event) => {
    event.preventDefault();
    if (busy) return;
    busy = true;
    try { await handler(event); } finally { busy = false; }
  };
};
async function persist(form, doc, isNew, create, update) {
  if (!isNew) return update(doc.metadata.name, doc);
  const { name, ...meta } = doc.metadata;
  const saved = await create({ ...doc, metadata: meta });
  doc.metadata.name = form.name.value = saved.name;
  return saved;
}

// 검증 버튼 · 저장이 같은 초안을 쓰도록 키 칸이 비면 자리 표시 키를 넣는다
async function currentGraphDocument() {
  const doc = graphDocument(await graphBase(graphForm.name.value.trim()));
  if (!doc.metadata.name) doc.metadata.name = NEW_KEY;
  return doc;
}

let mapHintId = 0;

function showGraph(doc) {
  const f = graphForm;
  loadedGraph = structuredClone(doc);
  graphMapSource = structuredClone(doc);
  f.name.value = doc.metadata.name; f.display_name.value = doc.metadata.display_name || ""; f.version.value = doc.metadata.version; f.description.value = doc.metadata.description || "";
  f.mode.value = doc.spec.mode; f.goal.value = doc.spec.goal || ""; f.state_schema.value = doc.spec.state?.schema || "";
  f.state_fields.value = doc.spec.state?.fields ? JSON.stringify(doc.spec.state.fields, null, 2) : "";
  syncServiceFields(doc.spec.mode === "service");
  if (doc.spec.service) { f.idle_min.value = doc.spec.service.idle.min_delay_s; f.idle_max.value = doc.spec.service.idle.max_delay_s; f.failure_streak.value = doc.spec.service.max_failure_streak ?? 5; }
  for (const kind of Object.keys(tables)) $(`${tables[kind]} tbody`).replaceChildren();
  (doc.spec.nodes || []).forEach((n) => {
    const row = addRow("node", [n.id, n.agent ?? "", formatPairs(n.input_map), formatPairs(n.output_map)]);
    row.dataset.mapSourceId = n.id;
    for (const [key, name] of [["input_map", "node_input"], ["output_map", "node_output"]]) {
      const cell = row.querySelector(`[name=${name}]`);
      cell.readOnly = !pairsEditable(n[key]);
      if (!cell.readOnly) continue;
      const note = el("small", { id: `map-readonly-${++mapHintId}`, className: "map-readonly-note",
        textContent: "읽기 전용: key=value로 원본 값·타입을 보존할 수 없습니다." });
      cell.setAttribute("aria-describedby", note.id);
      cell.after(note);
    }
  });
  (doc.spec.edges || []).forEach((e) => addRow("edge", [e.from, e.to, e.condition || "", e.max_iterations || ""]));
  (doc.spec.connections || []).forEach((c) => addRow("connection", [c.caller, c.callee]));
}

function showFindings(selector, result) {
  const list = $(selector);
  const findings = result.findings.map((f) => el("li", { textContent: `${f.check} [${f.code}] ${f.message}` }));
  const warnings = (result.warnings || []).map((w) => el("li", {
    className: "warning", textContent: `경고: ${w.check} [${w.code}] ${w.message}`,
  }));
  list.replaceChildren(...findings, ...warnings);
  if (result.ok && !findings.length && !warnings.length) {
    list.replaceChildren(el("li", { className: "ok", textContent: "검증 통과" }));
  }
  return result.ok;
}

async function validateGraph(doc) {
  try { return showFindings("#graph-findings", await api.validate({ graphs: [doc || await currentGraphDocument()] })); }
  catch (err) { showApiFindings("#graph-findings", err); return false; }
}
function showApiFindings(selector, err) {
  const errors = err instanceof ApiError && err.details.errors ? err.details.errors.map((e) => `${e.field}: ${e.problem}`) : [String(err.message || err)];
  $(selector).replaceChildren(...errors.map((text) => el("li", { textContent: text })));
}

$("#graph-validate").addEventListener("click", () => validateGraph());
$("#graph-load").addEventListener("click", async () => {
  const name = $("#graph-load-select").value;
  if (!name) return;
  try { const doc = normalizeGraph(await api.graph(name)); doc.metadata.version = bumpPatch(doc.metadata.version); showGraph(doc); status(`${name} 불러옴 — 저장하려면 버전이 올라가야 하므로 patch 를 올려 두었습니다`); }
  catch (err) { report(err); }
});
$("#graph-new").addEventListener("click", () => {
  loadedGraph = null; graphMapSource = null;
  graphForm.reset();
  for (const kind of Object.keys(tables)) $(`${tables[kind]} tbody`).replaceChildren();
  addRow("edge", ["START", ""]);
  syncServiceFields(false);
  $("#graph-findings").replaceChildren();
});
graphForm.addEventListener("submit", once(async (event) => {
  event.preventDefault();
  // 검증한 문서와 저장하는 문서가 같아야 한다 — 한 번만 조립한다
  let doc;
  const isNew = !graphForm.name.value.trim();
  try { doc = await currentGraphDocument(); }
  catch (err) { showApiFindings("#graph-findings", err); report(err); return; }
  if (!(await validateGraph(doc))) return; // 저장 전에 검증 실패가 화면에 보인다
  try {
    const saved = await persist(graphForm, doc, isNew, api.createGraph, api.saveGraph);
    // 저장한 선언이 다음 저장의 원본이다 — 지운 노드의 숨은 선언이 되살아나지 않게 (에이전트와 같다)
    loadedGraph = structuredClone(doc);
    status(`저장됨: ${saved.path}`);
    await loadCatalog();
  } catch (err) { showApiFindings("#graph-findings", err); report(err); }
}));
$("#graph-delete").addEventListener("click", async () => {
  const name = graphForm.name.value.trim();
  if (!name || !confirm(`${name} 을 삭제할까요?`)) return;
  try { await api.deleteGraph(name); if (loadedGraph?.metadata?.name === name) loadedGraph = null; status(`삭제됨: ${name}`); await loadCatalog(); } catch (err) { report(err); }
});

// --- 에이전트 편집기 (#242) ------------------------------------------------------

const agentForm = $("#agent-form");
const selected = (select) => [...select.selectedOptions].map((o) => o.value);

// 불러온 선언 — 폼이 모르는 블록을 저장 때 보존하는 기준이다 (#377). 새 에이전트면 null
let loadedAgent = null;

function agentDocument(base) {
  const f = agentForm;
  return patchAgent(base, {
    name: f.name.value.trim(),
    version: f.version.value.trim(),
    description: f.description.value.trim(),
    displayName: f.display_name.value.trim(),
    group: f.group.value,
    provider: f.provider.value.trim(),
    model: f.model.value.trim(),
    promptset: f.promptset.value,
    skillsets: selected(f.skillsets),
    memorysets: selected(f.memorysets),
    image: f.image.value.trim(),
    envAllowlist: f.env_allowlist.value.split(",").map((s) => s.trim()).filter(Boolean),
    entrypoint: f.entrypoint.value.trim(),
    a2a: f.a2a.checked,
  });
}

// 저장 대상 이름의 서버 선언이 원본이다. 다른 이름의 선언은 원본이 되지 않는다 — 폼에 보이지
// 않는 권한 선언이 다른 에이전트로 복제되거나, 이미 있는 에이전트의 숨은 블록이 덮이지 않게.
// 없는 이름(404)이면 새 에이전트이고, 그 밖의 조회 실패는 저장을 멈춘다.
async function agentBase(name) {
  if (!name) return null;
  if (loadedAgent?.metadata?.name === name) return loadedAgent;
  try { return await api.agent(name); }
  catch (err) {
    if (err instanceof ApiError && err.status === 404) return null;
    throw err;
  }
}

async function currentAgentDocument() {
  const doc = agentDocument(await agentBase(agentForm.name.value.trim()));
  if (!doc.metadata.name) doc.metadata.name = NEW_KEY;
  return doc;
}

// 카탈로그에 없는 값도 옵션으로 올려 선택 상태로 보여 준다 — 안 그러면 폼 값이 비어 읽혀 저장이 지운다 (#377)
// 앞서 불러온 선언이 남긴 "카탈로그에 없음" 옵션은 먼저 걷어 낸다. 문서에 없는 값이면 단일
// select 도 아무것도 고르지 않는다 — 첫 옵션이 저장 본문에 조용히 실리지 않게.
function selectValues(select, values) {
  const catalogPairs = [...select.options]
    .filter((o) => !o.textContent.endsWith(UNLISTED_SUFFIX))
    .map((o) => [o.value, o.textContent]);
  const pairs = withSelected(catalogPairs, values);
  const wanted = new Set(values);
  select.replaceChildren(...pairs.map(([value, text]) => el("option", { value, textContent: text })));
  [...select.options].forEach((o) => { o.selected = wanted.has(o.value); });
  if (!select.multiple && ![...select.options].some((o) => wanted.has(o.value))) select.selectedIndex = -1;
}

function showAgent(doc) {
  const f = agentForm;
  loadedAgent = structuredClone(doc);
  f.name.value = doc.metadata.name; f.display_name.value = doc.metadata.display_name || ""; f.version.value = doc.metadata.version; f.description.value = doc.metadata.description || "";
  selectValues(f.group, [doc.metadata.group || ""]);
  f.provider.value = doc.spec.model.provider; f.model.value = doc.spec.model.name;
  selectValues(f.promptset, [doc.spec.promptset?.ref || ""]);
  selectValues(f.skillsets, (doc.spec.skillsets || []).map((s) => s.ref));
  selectValues(f.memorysets, (doc.spec.memory?.spaces || []).map((s) => s.ref));
  f.image.value = doc.spec.runtime?.image || "";
  f.entrypoint.value = doc.spec.entrypoint || "";
  f.env_allowlist.value = (doc.spec.runtime?.env_allowlist || []).join(", ");
  f.a2a.checked = Boolean(doc.spec.a2a?.enabled);
  refreshAgentHidden();
}

// 폼에 없는 선언과 모델 변경 경고 — 저장이 쓰는 원본(agentBase 와 같은 규칙)과 지금 폼 값으로 다시 그린다 (#388).
// 이름 입력이 다른 기존 에이전트를 가리키면 그 선언이 원본이다. 조회가 비동기라 마지막 호출만 반영한다.
let hiddenSeq = 0;
let hiddenNames = { key: null, names: [] }; // 이름은 원본의 대상이 바뀔 때만 다시 읽는다 — 폼 입력마다 조회하지 않는다
async function refreshAgentHidden() {
  const f = agentForm;
  const form = { name: f.name.value.trim(), provider: f.provider.value.trim(), model: f.model.value.trim(),
    memorysets: selected(f.memorysets) };
  const seq = ++hiddenSeq;
  let base = null, key = null, names = [], failure = null;
  // 이름이 비었거나 패턴에 어긋난 입력 중간값은 조회하지 않는다 — 서버가 400 을 내 상태줄을 더럽힌다
  if (form.name && !f.name.validity.patternMismatch) {
    try {
      base = await agentBase(form.name);
      key = base && declaredKey(base);
      if (base) names = key === hiddenNames.key ? hiddenNames.names : await renamedTargets(form.name, base);
    } catch (err) { failure = err; }
  }
  if (seq !== hiddenSeq) return;
  hiddenNames = { key: failure || !names ? null : key, names: names || staleTargets() }; // 못 읽었거나 다른 선언이면 다음에 다시
  const hidden = hiddenDeclarations(base, form);
  $("#agent-hidden").hidden = !hidden;
  $("#agent-hidden-json").textContent = hidden ? JSON.stringify(hidden, null, 2) : "";
  $("#agent-hidden-names").replaceChildren(...hiddenNames.names);
  $("#agent-notices").replaceChildren(...modelChangeNotices(base, form)
    .map((text) => el("li", { className: "warning", textContent: `경고: ${text}` })));
  if (failure) report(failure); // 오래된 원본을 그대로 두지 않고 비운 뒤 알린다
}
for (const name of ["name", "provider", "model"]) agentForm[name].addEventListener("input", refreshAgentHidden);
agentForm.memorysets.addEventListener("change", refreshAgentHidden);

async function validateAgent(doc) {
  try { return showFindings("#agent-findings", await api.validate({ agents: [doc || await currentAgentDocument()] })); }
  catch (err) { showApiFindings("#agent-findings", err); return false; }
}
$("#agent-validate").addEventListener("click", () => validateAgent());
// 재료 폼은 저장된 에이전트에 묶인다 — 이전 에이전트의 행이 새 키로 제출되지 않게 비운다.
// 세대를 올려 비우기 전에 시작한 재료 · 빌드 응답이 화면을 덮지 못하게 한다
let agentGeneration = 0;
// 불러오기 요청 순번 — 화면 에이전트 세대와 갈라 둔다: 요청이 실패하면 화면은 그대로라 진행 중 빌드 폴링을 무효로 하면 안 된다
let loadSeq = 0;
function clearMaterials() {
  agentGeneration++;
  loadSeq++; // 새로 만들기 · 삭제 · 세션 종료는 대기 중인 불러오기도 무효로 만든다
  $("#agent-materials tbody").replaceChildren();
  $("#material-findings").replaceChildren();
  $("#image-status").textContent = "빌드 상태를 보려면 재료를 불러오세요";
  $("#image-status").className = "muted";
  $("#image-log").hidden = true;
  $("#image-log").textContent = "";
}
// 에이전트를 바꾼 뒤 도착한 앞 에이전트의 상태 · 오류는 상태줄에도 쓰지 않는다
const say = (gen, text, isError) => { if (gen === agentGeneration) status(text, isError); };
const sayError = (gen, err) => { if (gen === agentGeneration) report(err); };
$("#agent-load").addEventListener("click", async () => {
  const name = $("#agent-load-select").value;
  if (!name) return;
  const seq = ++loadSeq; // 더 늦게 누른 불러오기 · 새로 만들기가 이기도록 낡은 응답은 버린다
  try {
    const doc = await api.agent(name);
    if (seq !== loadSeq) return;
    doc.metadata.version = bumpPatch(doc.metadata.version);
    $("#agent-findings").replaceChildren(); // 앞 에이전트의 검증 결과도 남기지 않는다
    clearMaterials(); // 재료는 저장된 버전에 묶인다 — 앞 에이전트의 행을 남기지 않는다
    showAgent(doc); status(`${name} 불러옴 (patch 버전 올림)`); }
  catch (err) { if (seq === loadSeq) report(err); } // 낡은 실패가 새 불러오기 문구를 덮지 않게
});
$("#agent-new").addEventListener("click", () => {
  loadedAgent = null;
  clearMaterials();
  agentForm.reset();
  selectValues(agentForm.group, [""]);
  selectValues(agentForm.promptset, [versionsOf("promptsets")[0]?.[0] ?? ""]); // 처음 열었을 때처럼 첫 옵션
  for (const s of [agentForm.skillsets, agentForm.memorysets]) selectValues(s, []);
  refreshAgentHidden();
  $("#agent-findings").replaceChildren();
});
agentForm.addEventListener("submit", once(async (event) => {
  event.preventDefault();
  let doc;
  const isNew = !agentForm.name.value.trim();
  try { doc = await currentAgentDocument(); }
  catch (err) { showApiFindings("#agent-findings", err); report(err); return; }
  if (!(await validateAgent(doc))) return;
  try {
    const saved = await persist(agentForm, doc, isNew, api.createAgent, api.saveAgent);
    // 저장한 선언이 다음 저장의 원본이다 — 연속 저장이 같은 숨은 블록 위에서 이어진다
    loadedAgent = structuredClone(doc);
    refreshAgentHidden();
    status(`저장됨: ${saved.path}`);
    await loadCatalog();
  } catch (err) { showApiFindings("#agent-findings", err); report(err); }
}));
$("#agent-delete").addEventListener("click", async () => {
  const name = agentForm.name.value.trim();
  if (!name || !confirm(`${name} 을 삭제할까요?`)) return;
  try {
    // 손으로 둔 파일이 남으면 서버가 그 목록을 답한다 — 조용히 두면 같은 이름에서 되살아난다 (#258)
    const answer = await api.deleteAgent(name);
    const kept = answer && answer.retained ? ` — 남은 파일: ${answer.retained.join(", ")}` : "";
    status(`삭제됨: ${name}${kept}`);
    // 지운 에이전트의 선언만 버린다 — 다른 이름을 지웠다면 쥐고 있는 원본은 그대로다
    if (loadedAgent?.metadata?.name === name) loadedAgent = null;
    if (agentName() === name) clearMaterials(); // 지운 에이전트의 재료 · 빌드 상태
    refreshAgentHidden(); // 이름 칸이 가리키던 선언이 지워졌다 — 원본을 다시 고른다
    await loadCatalog();
  } catch (err) { report(err); }
});

// --- 빌드 재료와 이미지 (#267) ---------------------------------------------------
// 재료는 **저장된** 에이전트의 현재 버전에 묶인다. 저장은 불변이다: 같은 버전에 다른 내용을
// 넣으려면 버전을 올려 에이전트를 먼저 저장한다 (04 Build Materials).

const materialsForm = $("#materials-form");
const agentName = () => agentForm.name.value.trim();

function addMaterialRow(path = "", content = "") {
  const pathCell = el("input", { name: "material_path", placeholder: "src/agent.py", value: path });
  const contentCell = el("textarea", { name: "material_content", value: content });
  pathCell.addEventListener("input", showMaterialProblems);
  const remove = el("button", { type: "button", textContent: "✕", onclick: (e) => { e.target.closest("tr").remove(); showMaterialProblems(); } });
  $("#agent-materials tbody").append(el("tr", {}, [el("td", {}, [pathCell]), el("td", {}, [contentCell]), el("td", {}, [remove])]));
}
$("#material-add").addEventListener("click", () => addMaterialRow());

function materialRows() {
  return [...document.querySelectorAll("#agent-materials tbody tr")].map((tr) => [
    tr.querySelector("[name=material_path]").value,
    tr.querySelector("[name=material_content]").value,
  ]);
}

// 경로 규칙 위반을 저장 전에 보인다 — 판정은 서버가 다시 한다
function showMaterialProblems() {
  const seen = new Set();
  const problems = [];
  for (const [path] of materialRows()) {
    const problem = materialPathProblem(path);
    if (problem) problems.push(`${path || "(빈 경로)"}: ${problem}`);
    else if (seen.has(path)) problems.push(`${path}: 같은 경로가 두 번 있습니다`);
    seen.add(path);
  }
  $("#material-findings").replaceChildren(...problems.map((text) => el("li", { textContent: text })));
  return problems.length === 0;
}

function showImage(record) {
  const line = $("#image-status");
  const log = $("#image-log");
  log.hidden = true;
  // 명시적인 false 만 "재료 없음" 이다 — 빌드 제출 응답(202)에는 needs_build 가 없다
  if (record.needs_build === false) {
    line.textContent = "재료 없음 — base 이미지 + 선언으로 돕니다 (빌드 불필요)";
    line.className = "muted";
    return;
  }
  const state = record.status || "not built";
  line.className = `status-${record.status || "starting"}`;
  line.textContent = {
    "not built": `아직 굽지 않음 — ${record.image}`,
    building: `building — ${record.image}`,
    built: `built — ${record.image}`,
    failed: `failed — ${record.error || "원인 불명"}`,
  }[state] || `${state} — ${record.image}`;
  if (record.status === "failed") {
    // 원인은 로그 꼬리에 있다 — 화면에서 읽히지 않으면 운영자가 손으로 다시 굽는다
    log.textContent = record.log || "(로그 없음)";
    log.hidden = false;
  }
}

// 이미지 라우트가 없는 것(material_store 만 설정)은 문서화된 상태다 — 실패로 보고하면
// 방금 성공한 재료 저장이 실패처럼 보인다. 라우트 부재는 구조화 에러 코드가 없는 404 다
const buildSurfaceClosed = (err) => err instanceof ApiError && err.status === 404 && !err.code;

async function refreshImage(name, gen) {
  try {
    const record = await api.image(name);
    if (gen !== agentGeneration) return null; // 에이전트가 바뀌었다 — 화면을 건드리지 않는다
    showImage(record); return record;
  } catch (err) {
    if (gen !== agentGeneration) return null;
    if (buildSurfaceClosed(err)) {
      $("#image-status").textContent = "빌드 표면이 꺼져 있습니다 (build_store 미설정)";
      $("#image-status").className = "muted";
      $("#image-log").hidden = true;
      return null;
    }
    report(err);
    return null;
  }
}

// 재료는 **저장된** 매니페스트의 버전에 묶인다. 폼의 버전이 그와 다르면(불러오기가 patch 를
// 올렸거나 사람이 고쳤다) 서버는 옛 버전에 재료를 넣는다 — 새 버전의 빌드는 "재료 없음" 이
// 된다. 에이전트를 먼저 저장하게 한다
async function savedVersionOrRefuse(name, gen) {
  const formVersion = agentForm.version.value.trim();
  let saved;
  try { saved = (await api.agent(name)).metadata.version; }
  catch (err) { sayError(gen, err); return null; }
  if (formVersion && formVersion !== saved) {
    say(gen, `${name}: 폼은 ${formVersion}, 저장된 선언은 ${saved} 입니다 — 에이전트를 먼저 저장하세요`, true);
    return null;
  }
  return saved;
}

$("#materials-load").addEventListener("click", async () => {
  const name = agentName();
  if (!name) return status("에이전트 이름을 먼저 적거나 불러오세요", true);
  const gen = agentGeneration;
  if (!(await savedVersionOrRefuse(name, gen)) || gen !== agentGeneration) return;
  try {
    const found = await api.materials(name);
    if (gen !== agentGeneration) return;
    $("#agent-materials tbody").replaceChildren();
    Object.entries(found.files).forEach(([path, content]) => addMaterialRow(path, content));
    showMaterialProblems();
    say(gen, `${name}@${found.version} 재료 ${Object.keys(found.files).length}개`);
    await refreshImage(name, gen);
  } catch (err) { sayError(gen, err); }
});

materialsForm.addEventListener("submit", async (event) => {
  event.preventDefault();
  const name = agentName();
  if (!name) return status("에이전트 이름을 먼저 적거나 불러오세요", true);
  if (!showMaterialProblems()) return;
  const gen = agentGeneration;
  const version = await savedVersionOrRefuse(name, gen);
  if (!version || gen !== agentGeneration) return;
  const rows = materialRows();
  try {
    if (rows.length === 0) {
      // 빈 집합을 PUT 하면 그 버전이 "재료 없음" 으로 굳어 나중에 재료를 넣지 못한다 — 비우기는 삭제다
      if (!confirm(`${name}@${version} 의 재료를 비울까요? 이 버전에 다른 재료는 다시 넣을 수 없습니다`)) return;
      await api.deleteMaterials(name);
      say(gen, `재료 비움: ${name}@${version}`);
    } else {
      const saved = await api.saveMaterials(name, Object.fromEntries(rows));
      say(gen, `재료 저장됨: ${name}@${saved.version} (${Object.keys(saved.files).length}개)`);
    }
    await refreshImage(name, gen);
    checkDeployable(); // 재료가 생기면 이 에이전트를 쓰는 그래프는 굽기 전까지 배포할 수 없다
  } catch (err) { if (gen === agentGeneration) showApiFindings("#material-findings", err); sayError(gen, err); }
});

$("#image-build").addEventListener("click", async () => {
  const name = agentName();
  if (!name) return status("에이전트 이름을 먼저 적거나 불러오세요", true);
  const gen = agentGeneration;
  if (!(await savedVersionOrRefuse(name, gen)) || gen !== agentGeneration) return;
  try {
    const submitted = await api.buildImage(name);
    if (gen !== agentGeneration) return;
    showImage(submitted);
    say(gen, `빌드 제출: ${name}`);
    const tick = async () => {
      if (!hasSession()) return;
      const record = await refreshImage(name, gen); // 에이전트가 바뀌면 null — 폴링도 멈춘다
      if (record && record.status === "building") setTimeout(tick, 2000);
      else if (record) { say(gen, `${name} 빌드: ${record.status}`, record.status === "failed"); checkDeployable(); }
    };
    setTimeout(tick, 1000);
  } catch (err) { sayError(gen, err); }
});

// --- 배포 (#243) ----------------------------------------------------------------

// 굽지 않은 에이전트를 쓰는 그래프는 **누르기 전에** 알린다 (#267). 서버의 게이트(#266)가
// 판정의 주인이고, 여기서는 같은 질문을 먼저 던질 뿐이다
let deployCheck = 0;
async function checkDeployable() {
  const select = $("#deploy-graph");
  const button = $("#deploy-form button[type=submit]");
  const graph = select.value;
  const check = ++deployCheck;
  const current = () => check === deployCheck && select.value === graph;
  $("#deploy-warnings").replaceChildren();
  if (!graph) { button.disabled = false; return; }
  // 답이 오기 전에 누르면 경고가 뜨기 전에 409 를 받는다 — 판정이 날 때까지 잠근다
  button.disabled = true;
  try {
    const names = agentsOfGraph(await api.graph(graph));
    // 빌드 표면이 꺼져 조회가 안 되면 경고하지 않는다 — 그때는 게이트도 없다
    const images = await Promise.all(names.map((name) => api.image(name).catch(() => null)));
    if (!current()) return; // 조회하는 동안 다른 그래프를 골랐거나 더 새 확인이 시작됐다
    const blocked = unbuiltAgents(images);
    $("#deploy-warnings").replaceChildren(...blocked.map((img) => el("li", {
      textContent: `${agentShown(img.agent)}@${img.version}: 이미지를 굽지 않았습니다 (${img.status || "아직 안 구움"}) — 에이전트 편집기에서 빌드하세요`,
    })));
    button.disabled = blocked.length > 0;
  } catch (err) {
    if (!current()) return; // 옛 그래프의 실패가 새 그래프의 잠금을 풀면 안 된다
    report(err);
    button.disabled = false; // 판정을 못 내리면 서버 게이트에 맡긴다
  }
}
$("#deploy-graph").addEventListener("change", checkDeployable);

// degraded 는 저장된 ready 의 보기다 (#487) — 서버는 여전히 run 을 받고 해체를 한다
const RUNNABLE_DEPLOYMENT = new Set(["ready", "degraded"]);
const LIVE_DEPLOYMENT = new Set([...RUNNABLE_DEPLOYMENT, "lost"]);

async function loadDeployments() {
  const { items } = await api.deployments();
  $("#deployments tbody").replaceChildren(...items.map((d) => el("tr", {}, [
    el("td", { textContent: d.deployment_id }),
    el("td", { textContent: `${graphShown(d.graph)}@${d.version}` }),
    el("td", { textContent: d.status, className: `status-${d.status}` }),
    el("td", { textContent: d.agents.map((a) => `${agentShown(a.name)}#${a.replica} (${a.container_id})${a.state ? ` ${a.state}` : ""}`).join(", ") || (d.error || "") }),
    el("td", {}, LIVE_DEPLOYMENT.has(d.status) ? [el("button", { textContent: "해체", className: "danger", onclick: async () => {
      try { await api.teardown(d.deployment_id); status(`해체됨: ${d.deployment_id}`); await Promise.all([loadDeployments(), loadRunTargets()]); } catch (err) { report(err); }
    } })] : []),
  ])));
  await loadRunTargets(items);
}
$("#deploy-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const graph = $("#deploy-graph").value;
  status(`배포 중: ${graph} …`);
  try { const d = await api.deploy(graph); status(`배포됨: ${d.deployment_id} (${d.status})`); await loadDeployments(); }
  catch (err) { report(err); await loadDeployments(); }
});

async function loadRunTargets(items) {
  const ready = (items || (await api.deployments()).items).filter((d) => RUNNABLE_DEPLOYMENT.has(d.status));
  fillSelect("#run-deployment", ready.map((d) => [d.deployment_id, `${d.deployment_id} — ${graphShown(d.graph)}@${d.version}`]));
}

// --- run (#244) -----------------------------------------------------------------

let selectedRunId = null;
let selectedGate = null;
let runViewSequence = 0;
let displayedGateId = null;
let decisionPending = false;
let viewing = null; // 읽는 중인 보기 {runId, sequence} — 끝나면 (실패 포함) 비운다

const isCurrentRun = (runId, sequence) => runViewSequence === sequence && selectedRunId === runId;
const syncGateButtons = () => gateButtons.forEach((button) => {
  button.disabled = decisionPending;
});

async function showRun(current, { sequence, keepGateError = false, retryGate404 = true } = {}) {
  if (sequence !== runViewSequence) return false;
  selectedRunId = current.run_id;
  selectedGate = null;
  $("#run-detail").textContent = JSON.stringify(current, null, 2);
  $("#run-detail").className = "detail";
  $("#gate").hidden = true;
  if (!keepGateError) $("#gate-error").textContent = "";
  if (current.status !== "waiting_human") return true;
  try {
    const gate = await api.gate(current.run_id);
    if (!isCurrentRun(current.run_id, sequence)) return false;
    if (gate.gate_id !== displayedGateId) {
      $("#gate-patch").value = "";
      $("#gate-reason").value = "";
    }
    displayedGateId = gate.gate_id;
    selectedGate = gate;
    $("#gate-summary").textContent = `노드: ${gate.node_id} · 종류: ${gate.kind === "before" ? "실행 전" : "실행 후"} · iteration: ${gate.iteration} · 요청: ${when(gate.requested_at)}${gate.deadline != null ? ` · 마감: ${when(gate.deadline)}` : ""}`;
    const fields = Object.entries(gate.state || {});
    $("#gate-state tbody").replaceChildren(...(fields.length ? fields.map(([name, value]) => el("tr", {}, [
      el("td", { textContent: name }),
      el("td", {}, [el("code", { className: "preview", textContent: value.preview }),
        ...(value.truncated ? [el("span", { className: "truncated", textContent: " (잘림)" })] : [])]),
      el("td", { textContent: String(value.tokens) }),
    ])) : [el("tr", {}, [el("td", { colSpan: 3, textContent: "표시할 state 필드가 없습니다." })])]));
    $("#gate").hidden = false;
    syncGateButtons();
  } catch (err) {
    if (!isCurrentRun(current.run_id, sequence)) return false;
    if (err instanceof ApiError && err.status === 404) {
      status("게이트가 더는 열려 있지 않습니다 — run 을 다시 읽었습니다");
      if (retryGate404) {
        try { await refreshRun(current.run_id, { sequence, keepGateError, retryGate404: false }); }
        catch (refreshError) { if (isCurrentRun(current.run_id, sequence)) report(refreshError); }
      }
      return false;
    } else report(err);
    return false; // 오류를 보였으니 호출자가 정상 문구로 덮지 않게 한다
  }
  return true;
}

async function refreshRun(runId, { sequence = ++runViewSequence, ...options } = {}) {
  viewing = { runId, sequence };
  try {
    const current = await api.run(runId);
    if (sequence !== runViewSequence) return false;
    const shown = await showRun(current, { ...options, sequence });
    // 도는 run 은 끝나거나 다음 게이트에 닿을 때까지 이 보기를 따라간다 (순번이 다른 앞선 watcher 는 스스로 멈춘다)
    if (current.status === "running" && isCurrentRun(runId, sequence)) watch(runId, sequence);
    return shown;
  } finally {
    if (viewing?.sequence === sequence) viewing = null;
  }
}

const gateButtons = ["#gate-approve", "#gate-edit", "#gate-reject"].map($);
$("#gate-form").addEventListener("submit", (event) => event.preventDefault());
async function submitGate(verdict) {
  if (decisionPending || !selectedGate || !selectedRunId || !$("#gate-form").reportValidity()) return;
  $("#gate-error").textContent = "";
  let body;
  try {
    body = decisionBody({
      gateId: selectedGate.gate_id, verdict, by: $("#gate-by").value,
      reason: $("#gate-reason").value, patchText: $("#gate-patch").value,
    });
  } catch (err) { $("#gate-error").textContent = err.message; return; }
  const runId = selectedRunId;
  const sequence = runViewSequence;
  let currentSequence = sequence;
  decisionPending = true;
  syncGateButtons();
  try {
    await api.decide(runId, body);
  } catch (err) {
    if (!isCurrentRun(runId, sequence)) { status(err.message, true); return; }
    if (err instanceof ApiError && err.status === 409) {
      currentSequence = ++runViewSequence;
      try { await refreshRun(runId, { sequence: currentSequence, keepGateError: true }); }
      catch (refreshError) { if (isCurrentRun(runId, currentSequence)) report(refreshError); }
    }
    if (isCurrentRun(runId, currentSequence)) {
      $("#gate-error").textContent = err.message;
      if ($("#gate").hidden) status(err.message, true);
    }
    return;
  } finally {
    decisionPending = false;
    syncGateButtons();
  }
  status(`결정 접수: ${runId} (${verdict})`);
  // 다른 run 의 보기가 읽는 중이거나 이미 표시됐으면 그 보기를 두고 표만 갱신한다.
  // 보기가 실패해 화면이 그대로면 이 run 이 아직 표시 중이므로 갱신한다
  if (selectedRunId !== runId || (viewing && viewing.runId !== runId)) {
    try { await loadRuns(); } catch (err) { report(err); }
    return;
  }
  $("#gate").hidden = true;
  selectedGate = null;
  try { await refreshRun(runId); await loadRuns(); }
  catch (err) { report(err); }
}
$("#gate-approve").addEventListener("click", () => submitGate("approve"));
$("#gate-edit").addEventListener("click", () => submitGate("edit"));
$("#gate-reject").addEventListener("click", () => submitGate("reject"));

async function loadRuns() {
  const items = await api.runs();
  $("#runs tbody").replaceChildren(...items.map((r) => el("tr", {}, [
    el("td", { textContent: r.run_id }),
    el("td", { textContent: graphShown(r.graph) }),
    el("td", { textContent: r.mode }),
    el("td", { textContent: r.status, className: `status-${r.status}` }),
    el("td", { textContent: String(r.iteration) }),
    el("td", {}, [
      el("button", { textContent: "보기", onclick: async () => { try { await refreshRun(r.run_id); } catch (err) { report(err); } } }),
      ...(r.mode === "service" && r.status === "running" ? [el("button", { textContent: "drain", onclick: async () => { try { await api.drain(r.run_id); status(`drain 요청: ${r.run_id}`); await loadRuns(); } catch (err) { report(err); } } })] : []),
      ...(r.status === "halted" || r.status === "failed" ? [el("button", { textContent: "재개", onclick: async () => { try { await api.resume(r.run_id); status(`재개: ${r.run_id}`); await loadRuns(); } catch (err) { report(err); } } })] : []),
    ]),
  ])));
}
$("#run-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  let input;
  try { input = JSON.parse($("#run-input").value || "{}"); } catch (err) { return report(new Error(`input 이 JSON 이 아닙니다: ${err.message}`)); }
  try {
    const submitted = await api.submit($("#run-deployment").value, input);
    status(`제출됨: ${submitted.run_id}`);
    await loadRuns();
    watch(submitted.run_id);
  } catch (err) { report(err); }
});
function watch(runId, sequence = ++runViewSequence) {
  const tick = async () => {
    if (sequence !== runViewSequence || !hasSession()) return;
    try {
      const current = await api.run(runId);
      if (sequence !== runViewSequence) return;
      await loadRuns();
      if (sequence !== runViewSequence) return;
      if (current.status === "running") setTimeout(tick, 2000);
      else {
        const shown = await showRun(current, { sequence });
        if (shown && isCurrentRun(runId, sequence)) status(`${runId}: ${current.status}`);
      }
    } catch (err) { report(err); }
  };
  setTimeout(tick, 1000);
}

// --- 실행 중 작업 · 개입 (#939) ---------------------------------------------------
// 태스크 하나에 지시 하나 — 일괄 개입은 없다 (#937). 레코드는 agentd 가 쥐므로 결말까지 조회한다

const taskKey = (t) => `${t.deployment_id}/${t.agent}/${t.ref}`;
const liveTasks = new Map();
const unsupported = new Set(); // 501 을 받은 실행 — progress 가 아직 steerable 이어도 막는다
const sentSteers = new Map(); // steer_id → {agent, deployment_id, task_id, state, done}
let tasksBusy = false;
let steersBusy = false;
let selectionLost = false; // 고른 실행이 목록에서 사라졌다 — 운영자가 다시 고를 때까지 막는다
const STEER_POLL_CONCURRENCY = 4; // 레코드 조회 하나가 레플리카 timeout (3초) 까지 걸릴 수 있다

function steerReason(task) {
  if (!task) return "진행 중인 작업이 없음";
  if (unsupported.has(taskKey(task))) return UNSUPPORTED_REASON;
  return unsteerableReason(task);
}
const UNSUPPORTED_REASON = UNSTEERABLE_REASONS.executor_unsupported;
const STEER_CLASS = { queued: "status-running", applied: "status-completed", dropped: "status-failed" };
// 같은 task_id 라도 배포 · 레플리카 · peer 호출자 · ref 가 다르면 다른 실행이다 (02 Steering 9)
const taskSource = (t) => (t.source === "peer" ? `peer ← ${t.a2a_caller}` : t.source);
const taskLabel = (t) => `${agentShown(t.agent)} · ${t.deployment_id} #${t.replica} · ${taskSource(t)} · ${t.run_id}${t.node_id ? ` · ${t.node_id}` : ""} · ${t.task_id} · ref ${t.ref}`;

// 대상은 운영자가 명시적으로 고른다 — 빈 placeholder 로 두고, 사라진 선택을 다른 실행으로 옮기지 않는다
function fillSteerTargets(tasks) {
  const select = $("#steer-task");
  const previous = select.value;
  select.replaceChildren(el("option", { value: "", textContent: "대상을 고르세요" }),
    ...tasks.map((t) => el("option", { value: taskKey(t), textContent: taskLabel(t) })));
  if (previous && !liveTasks.has(previous)) selectionLost = true;
  select.value = liveTasks.has(previous) ? previous : "";
}

function syncSteerForm() {
  const key = $("#steer-task").value;
  const idle = selectionLost ? "고른 작업이 목록에서 사라짐 — 대상을 다시 고르세요"
    : liveTasks.size ? "대상을 고르세요" : "진행 중인 작업이 없음";
  const reason = key ? steerReason(liveTasks.get(key)) : idle;
  $("#steer-text").disabled = reason !== null;
  $("#steer-form button").disabled = reason !== null;
  $("#steer-reason").textContent = reason ? `개입 불가: ${reason}` : "";
}

function renderSteers() {
  $("#steers tbody").replaceChildren(...[...sentSteers].map(([id, s]) => el("tr", {}, [
    el("td", { textContent: id }),
    el("td", { textContent: agentShown(s.agent) }),
    el("td", { textContent: s.task_id }),
    el("td", { textContent: s.state, className: STEER_CLASS[s.state.split(" ")[0]] || "muted" }),
  ])));
}

async function loadTasks() {
  let view;
  try { view = await api.tasks(); }
  catch (err) {
    // 낡은 목록에 개입을 보내지 않게 비우고 입력을 막는다
    liveTasks.clear();
    $("#tasks tbody").replaceChildren();
    fillSteerTargets([]);
    syncSteerForm();
    $("#tasks-note").textContent = accessOff(err) ? "이 control plane 은 배포 저장소가 없어 작업을 조회할 수 없습니다" : `작업 조회 실패: ${err.message}`;
    return;
  }
  liveTasks.clear();
  for (const t of view.tasks) liveTasks.set(taskKey(t), t);
  const gaps = [["응답 없음", view.unreachable], ["옛 agentd", view.agentd_outdated], ["묻지 못함", view.skipped]]
    .filter(([, list]) => (list || []).length).map(([label, list]) => `${label} ${list.length}`);
  $("#tasks-note").textContent = gaps.length ? `일부 레플리카를 보지 못했습니다 — ${gaps.join(", ")}` : "";
  $("#tasks tbody").replaceChildren(...view.tasks.map((t) => el("tr", {}, [
    el("td", { textContent: agentShown(t.agent) }),
    el("td", { textContent: `${t.deployment_id} #${t.replica}` }),
    el("td", { textContent: taskSource(t) }),
    el("td", { textContent: `${t.run_id}${t.node_id ? ` · ${t.node_id}` : ""}` }),
    el("td", { textContent: `${t.turn} / ${t.max_turns}` }),
    el("td", { textContent: `${t.phase || ""}${t.last_tool ? ` (${t.last_tool})` : ""}` }),
    el("td", { textContent: compactionSummary(t) }),
    el("td", { textContent: steerReason(t) || `가능${t.pending_steers ? ` · 대기 ${t.pending_steers}` : ""}` }),
  ])));
  fillSteerTargets(view.tasks);
  syncSteerForm();
}

async function pollSteer(id, s) {
  try {
    const { record } = await api.steerRecord(s.agent, s.deployment_id, id);
    s.state = steerState(record);
    s.done = Boolean(record) && record.state !== "queued";
  } catch (err) {
    const gone = err instanceof ApiError && err.code === "NF_001";
    s.state = gone ? "없음 (레코드가 사라졌습니다)" : steerState(null);
    s.done = gone;
  }
  renderSteers(); // 하나씩 반영한다 — 느린 조회가 끝난 답을 붙잡지 않게
}

async function pollSteers() {
  const pending = [...sentSteers].filter(([, s]) => !s.done);
  const worker = async () => { for (let item; (item = pending.shift());) await pollSteer(...item); };
  await Promise.all(Array.from({ length: STEER_POLL_CONCURRENCY }, worker));
}

const runsVisible = () => !document.hidden && $("#tab-runs").classList.contains("active");
// 태스크 표와 레코드 조회는 따로 돈다 — 느린 레코드 조회가 표 갱신을 멈추지 않게
async function tickTasks() {
  if (tasksBusy || !hasSession() || !runsVisible()) return;
  tasksBusy = true;
  try { await loadTasks(); } finally { tasksBusy = false; }
}
async function tickSteers() {
  if (steersBusy || !hasSession() || !runsVisible()) return;
  steersBusy = true;
  try { await pollSteers(); } finally { steersBusy = false; }
}

$("#steer-task").addEventListener("change", () => { selectionLost = false; syncSteerForm(); });
$("#steer-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const task = liveTasks.get($("#steer-task").value);
  const text = $("#steer-text").value.trim();
  if (!task || steerReason(task)) return syncSteerForm();
  if (!text) return report(new Error("지시를 적으세요"));
  try {
    const sent = await api.steer(task.agent, task.deployment_id, task.ref, text);
    sentSteers.set(sent.steer_id, { agent: task.agent, deployment_id: task.deployment_id, task_id: task.task_id, state: "queued", done: false });
    $("#steer-text").value = "";
    status(`개입 접수: ${sent.steer_id} → ${agentShown(task.agent)} (${task.task_id})`);
    renderSteers();
  } catch (err) {
    if (!(err instanceof ApiError && err.status === 501)) return report(err);
    unsupported.add(taskKey(task));
    syncSteerForm();
    status(`개입 불가: ${UNSUPPORTED_REASON}`, true);
  }
});
setInterval(tickTasks, 2000);
setInterval(tickSteers, 2000);
document.querySelector("#tabs button[data-tab=runs]").addEventListener("click", () => { tickTasks(); tickSteers(); });

// --- 권한 (#283) -----------------------------------------------------------------

const when = (seconds) => (seconds === null || seconds === undefined ? "" : new Date(seconds * 1000).toLocaleString());
const accessOff = (err) => err instanceof ApiError && err.status === 404 && !err.code;

// 같은 ID의 카드를 보존해야 주기 갱신 중에도 입력과 포커스가 남는다.
const pendingCards = new Map();
let pendingLoad = null;
let pendingGeneration = 0;
const pendingVisible = () => !document.hidden && $("#tab-access").classList.contains("active")
  && !$("#tab-access").hidden && !accountsTabButton.hidden;
const remaining = (deadline) => {
  const seconds = Math.max(0, Math.ceil(deadline - Date.now() / 1000));
  return seconds ? Math.floor(seconds / 60) + "분 " + String(seconds % 60).padStart(2, "0") + "초 남음" : "마감 지남";
};

function pendingCard(item) {
  const name = agentShown(item.agent);
  const heading = name === item.agent ? item.agent : name + " · " + item.agent;
  const countdown = el("span", { className: "muted" });
  const reason = el("input", { className: "pending-ask-reason", maxLength: 1000 });
  const group = "remember-" + item.pending_id;
  const choice = (value, label, hint = "", disabled = false) => el("label", {}, [
    el("input", { type: "radio", name: group, value, checked: value === "once", disabled }),
    " " + label,
    ...(hint ? [el("span", { className: "hint", textContent: " — " + hint })] : []),
  ]);
  const controls = el("fieldset", {}, [
    el("legend", { textContent: "승인 기억 범위" }),
    choice("once", "한 번만"),
    choice("task", "이 태스크", item.claimed_task_id
      ? "같은 태스크의 같은 대상 호출을 잠시 묻지 않음" : "주장한 태스크 ID가 없어 선택할 수 없음", !item.claimed_task_id),
    choice("always", "계속", "이 대상의 물어보기 지정을 해제합니다 (새 권한을 주지는 않습니다)"),
  ]);
  const buttons = ["approve", "deny"].map((verdict) => el("button", {
    type: "button", textContent: verdict === "approve" ? "승인" : "반려",
    ariaLabel: (verdict === "approve" ? "승인" : "반려") + " — " + heading + " · " + item.target,
    className: verdict === "deny" ? "danger" : "",
    onclick: async () => {
      const client = api;
      const generation = pendingGeneration;
      if (pendingStale(client, generation)) return;
      if (buttons.some((button) => button.disabled)) return;
      buttons.forEach((button) => { button.disabled = true; });
      $("#pending-asks-error").textContent = "";
      $("#pending-asks-note").textContent = "";
      const body = { verdict };
      if (reason.value.trim()) body.reason = reason.value.trim();
      if (verdict === "approve") {
        const remember = controls.querySelector("input:checked").value;
        if (remember !== "once") body.remember = remember;
      }
      try {
        await client.decidePending(item.pending_id, body);
        if (pendingStale(client, generation)) return;
        await loadPendingAsks(true);
        if (pendingStale(client, generation)) return;
        status("보류 호출 " + (verdict === "approve" ? "승인" : "반려") + "됨");
      } catch (err) {
        if (pendingStale(client, generation)) return;
        if (err instanceof ApiError && err.status === 409 && err.code === "ACC_004") {
          await loadPendingAsks(true);
          if (pendingStale(client, generation)) return;
          $("#pending-asks-note").textContent = "이미 결정되었거나 마감이 지난 호출입니다 — 목록을 새로 고쳤습니다";
        } else {
          await loadPendingAsks(true);
          if (pendingStale(client, generation)) return;
          $("#pending-asks-error").textContent = err.message
            + (verdict === "approve" && body.remember === "always"
              ? " — 승인은 기록됐을 수 있습니다. 에이전트 권한 기록에서 남은 물어보기 규칙을 확인하세요." : "");
        }
      } finally { buttons.forEach((button) => { button.disabled = false; }); }
    },
  }));
  const task = item.claimed_task_id ? [el("p", {
    textContent: "주장한 태스크: " + item.claimed_task_id
      + (item.claimed_caller ? " · 호출자: " + item.claimed_caller : "") + " (주장한 값 — 인증되지 않음)",
  })] : [];
  const card = el("article", { className: "approval-item pending-ask-item" }, [
    el("div", { className: "approval-heading" }, [el("h3", { textContent: heading })]),
    el("p", { textContent: "종류: " + (item.kind === "mcp_tool" ? "MCP 도구" : "외부 접속") }),
    el("p", { textContent: "대상: " + item.target }),
    el("div", {}, [el("strong", { textContent: "인자 요약" }),
      el("pre", { className: "pending-ask-summary", textContent: item.summary })]),
    ...task,
    el("p", {}, ["요청: " + when(item.created_at) + " · 남은 시간: ", countdown]),
    el("label", {}, ["사유 (선택)", reason]), controls,
    el("div", { className: "actions" }, buttons),
  ]);
  return { card, countdown };
}

async function loadPendingAsks(force = false) {
  if (sessionRole === "user" || accountsTabButton.hidden) return;
  const client = api;
  const generation = pendingGeneration;
  if (pendingLoad) {
    if (!force) return;
    await pendingLoad;
    if (pendingStale(client, generation)) return;
  }
  const load = (async () => { try {
    const { pending } = await client.pendingAsks();
    if (pendingStale(client, generation)) return;
    const list = $("#pending-asks-list");
    const ids = new Set(pending.map((item) => item.pending_id));
    for (const [id, entry] of pendingCards) if (!ids.has(id)) {
      entry.card.remove();
      pendingCards.delete(id);
    }
    for (const [index, item] of pending.entries()) {
      if (!pendingCards.has(item.pending_id)) pendingCards.set(item.pending_id, pendingCard(item));
      const entry = pendingCards.get(item.pending_id);
      entry.countdown.textContent = remaining(item.deadline);
      if (list.children[index] !== entry.card) list.insertBefore(entry.card, list.children[index] || null);
    }
    if (!pending.length && !list.querySelector(".pending-ask-empty")) {
      list.replaceChildren(el("p", { className: "muted pending-ask-empty", textContent: "보류 중인 호출이 없습니다." }));
    }
    if (pending.length) list.querySelector(".pending-ask-empty")?.remove();
    $("#pending-asks-error").textContent = "";
    if ($("#pending-asks-note").textContent === "권한 레지스트리가 꺼져 있습니다.") {
      $("#pending-asks-note").textContent = "";
    }
  } catch (err) {
    if (pendingStale(client, generation)) return;
    if (accessOff(err)) {
      $("#pending-asks-list").replaceChildren();
      pendingCards.clear();
      $("#pending-asks-note").textContent = "권한 레지스트리가 꺼져 있습니다.";
      $("#pending-asks-error").textContent = "";
    } else $("#pending-asks-error").textContent = err.message;
  } })();
  pendingLoad = load;
  try { await load; } finally { if (pendingLoad === load) pendingLoad = null; }
}
function tickPendingAsks() { if (hasSession() && pendingVisible()) loadPendingAsks(); }
setInterval(tickPendingAsks, 2000);
document.querySelector("#tabs button[data-tab=access]").addEventListener("click", tickPendingAsks);

// 승인 대기 부여 (#1207) — 권한 에이전트가 사용자 소유 에이전트에 주려는 부여. 보류 호출 패널과 같은 세대 · 세션 검사를 쓴다
const grantCards = new Map();
let grantLoad = null;
const grantMessages = {
  ACC_004: "이미 결정되었거나 마감이 지난 부여입니다 — 목록을 새로 고쳤습니다",
  ACC_003: "상한 · 회수로 더는 허용되지 않는 부여입니다 — 승인할 수 없습니다",
};

// 처리 중인 부여 — 카드와 규칙 표의 버튼이 같은 rule_id 로 묶여, 어느 쪽에서 눌러도 요청은 하나다
const grantBusy = new Set();
// 결정 오류는 다음 결정 시도나 닫기까지 남는다 — 목록 오류 (#pending-grants-error) 는 다음 목록 성공이 지운다
const showDecisionError = (text) => {
  $("#pending-grants-decision-error-text").textContent = text;
  $("#pending-grants-decision-error").hidden = !text;
};
$("#pending-grants-decision-dismiss").addEventListener("click", () => showDecisionError(""));
const grantButtonsOf = (ruleId) => [...document.querySelectorAll("button[data-rule-id]")]
  .filter((button) => button.dataset.ruleId === ruleId);

// 승인 · 거절 한 곳 — 카드와 규칙 표가 같이 쓴다. 목록 재조회까지 끝난 뒤에야 버튼을 다시 켠다
async function decideGrant(verdict, rule) {
  const client = api;
  const generation = pendingGeneration;
  if (pendingStale(client, generation) || grantBusy.has(rule.rule_id)) return;
  grantBusy.add(rule.rule_id);
  grantButtonsOf(rule.rule_id).forEach((button) => { button.disabled = true; });
  showDecisionError("");
  $("#pending-grants-note").textContent = "";
  try {
    let note = "";
    try {
      await (verdict === "approve" ? client.approveRule(rule.rule_id) : client.liftRule(rule.rule_id));
      if (pendingStale(client, generation)) return;
      status(`부여 ${verdict === "approve" ? "승인" : "거절"}됨: ${rule.target} — ${rule.rule_id}`);
    } catch (err) {
      if (pendingStale(client, generation)) return;
      const missing = err instanceof ApiError && err.status === 404 && err.details.missing;
      if (err instanceof ApiError && grantMessages[err.code]) note = grantMessages[err.code];
      else if (missing === "agent") note = "대상 에이전트가 삭제되었습니다 — 거절로 정리하세요";
      else if (missing === "rule") note = "이미 사라진 부여입니다 — 목록을 새로 고쳤습니다";
      else {
        // 네트워크 · 그 밖의 실패는 카드를 남기고 표시만 한다
        showDecisionError(`${rule.target} (${rule.rule_id}): ${err.message}`);
        return;
      }
    }
    await loadPendingGrants(true);
    if (pendingStale(client, generation)) return;
    if (rule.agent === $("#access-agent").value) await loadAccess();
    if (!pendingStale(client, generation)) $("#pending-grants-note").textContent = note;
  } finally {
    grantBusy.delete(rule.rule_id);
    grantButtonsOf(rule.rule_id).forEach((button) => { button.disabled = false; });
  }
}

const grantButtons = (rule) => ["approve", "reject"].map((verdict) => {
  const text = verdict === "approve" ? "승인" : "거절";
  return el("button", {
    type: "button", textContent: text, className: verdict === "reject" ? "danger" : "",
    ariaLabel: `${text} — ${agentShown(rule.agent)} · ${rule.target}`,
    disabled: grantBusy.has(rule.rule_id),
    onclick: () => decideGrant(verdict, rule),
  });
}).map((button) => { button.dataset.ruleId = rule.rule_id; return button; });

function grantCard(item) {
  const buttons = grantButtons(item);
  const name = agentShown(item.agent);
  const countdown = el("span", { className: "muted" });
  const card = el("article", { className: "approval-item pending-grant-item" }, [
    el("div", { className: "approval-heading" }, [
      el("h3", { textContent: name === item.agent ? item.agent : name + " · " + item.agent })]),
    el("p", { textContent: "종류: " + item.kind }),
    el("p", { textContent: "대상: " + item.target }),
    el("p", { textContent: "모드: " + (item.mode || "-") }),
    el("p", { textContent: "권한 에이전트: " + item.decided_by + " · 요청자: " + (item.requested_by || "-") }),
    el("p", { textContent: "사유: " + item.reason }),
    el("p", {}, ["승인 마감: " + when(item.approve_until) + " · ", countdown]),
    el("div", { className: "actions" }, buttons),
  ]);
  return { card, countdown, until: item.approve_until };
}

async function loadPendingGrants(force = false) {
  if (sessionRole === "user" || accountsTabButton.hidden) return;
  const client = api;
  const generation = pendingGeneration;
  if (grantLoad) {
    if (!force) return;
    await grantLoad;
    if (pendingStale(client, generation)) return;
  }
  const load = (async () => { try {
    const { pending_grants: grants } = await client.pendingGrants();
    if (pendingStale(client, generation)) return;
    const list = $("#pending-grants-list");
    const ids = new Set(grants.map((item) => item.rule_id));
    for (const [id, entry] of grantCards) if (!ids.has(id)) { entry.card.remove(); grantCards.delete(id); }
    for (const [index, item] of grants.entries()) {
      if (!grantCards.has(item.rule_id)) grantCards.set(item.rule_id, grantCard(item));
      const entry = grantCards.get(item.rule_id);
      entry.until = item.approve_until;
      entry.countdown.textContent = remaining(item.approve_until);
      if (list.children[index] !== entry.card) list.insertBefore(entry.card, list.children[index] || null);
    }
    list.querySelector(".pending-grant-empty")?.remove();
    if (!grants.length) list.replaceChildren(el("p", { className: "muted pending-grant-empty", textContent: "승인 대기 중인 부여가 없습니다." }));
    $("#pending-grants-error").textContent = "";
  } catch (err) {
    if (pendingStale(client, generation)) return;
    if (accessOff(err)) {
      $("#pending-grants-list").replaceChildren();
      grantCards.clear();
      $("#pending-grants-error").textContent = "";
    } else $("#pending-grants-error").textContent = err.message;
  } })();
  grantLoad = load;
  try { await load; } finally { if (grantLoad === load) grantLoad = null; }
}
// 탭을 연 채 승인 마감이 지난 대기를 클라이언트 시계로 닫는다 — 목록 조회가 실패하는 동안에도.
// 카드는 버튼만 끄고 (다음 목록 성공이 빼거나 갱신한다), 규칙 표 행은 loadAccess 의 lapsed 와 같은 표시로
function expireLapsedRules() {
  const now = Date.now() / 1000;
  for (const entry of grantCards.values()) {
    entry.countdown.textContent = remaining(entry.until);
    if (entry.until > now) continue;
    entry.card.querySelectorAll("button[data-rule-id]").forEach((button) => { button.disabled = true; });
  }
  for (const row of document.querySelectorAll("#access-rules tbody tr[data-approve-until]")) {
    if (Number(row.dataset.approveUntil) > now) continue;
    delete row.dataset.approveUntil;
    const [state, actions] = [...row.children].slice(-2);
    state.textContent = "expired";
    state.className = "rule-expired";
    actions.replaceChildren();
  }
}
function tickPendingGrants() {
  if (!hasSession() || !pendingVisible()) return;
  expireLapsedRules();
  loadPendingGrants();
}
setInterval(tickPendingGrants, 2000);
document.querySelector("#tabs button[data-tab=access]").addEventListener("click", tickPendingGrants);

// 앞 연결 · 앞 에이전트의 권한 화면을 비운다. 늦은 응답은 loadAccess 의 검사가 버린다
function clearAccess() {
  for (const id of ["#access-declared", "#access-rules", "#access-denials"]) $(`${id} tbody`).replaceChildren();
  $("#access-ceilings").textContent = "";
  $("#access-off").hidden = true;
}

async function loadAccess() {
  const name = $("#access-agent").value;
  if (!name) return;
  const sequence = ++accessSequence;
  const client = api;
  const stale = () => sequence !== accessSequence || client !== api || name !== $("#access-agent").value;
  let view;
  try {
    view = await client.accessAgent(name);
  } catch (err) {
    if (stale()) return;
    if (accessOff(err)) { $("#access-off").hidden = false; return; }
    return report(err);
  }
  if (stale()) return;
  $("#access-off").hidden = true;
  $("#access-declared tbody").replaceChildren(...view.declared.map((permission) => el("tr", {}, [
    el("td", { textContent: permission.kind }),
    el("td", { textContent: permission.target }),
    el("td", { textContent: permission.mode || "" }),
    el("td", {}, revocationsFor(permission).map(({ label, revocation }) => el("button", {
      textContent: label, className: "danger", onclick: () => revoke(name, revocation),
    }))),
  ])));
  const now = Date.now() / 1000;
  $("#access-rules tbody").replaceChildren(...view.rules.map((rule) => {
    const state = ruleState(rule, now);
    // 승인 마감 (approve_until) 이 지난 대기는 만료다 — 승인할 수 없다
    const lapsed = rule.effect === "pending" && state === "active"
      && rule.approve_until !== null && rule.approve_until !== undefined && rule.approve_until <= now;
    const waiting = rule.effect === "pending" && state === "active" && !lapsed;
    const shown = lapsed ? "expired" : waiting ? "pending" : state;
    const buttons = waiting ? grantButtons(rule) : [];
    const row = el("tr", { id: `rule-${rule.rule_id}` }, [
      el("td", { textContent: rule.effect }),
      el("td", { textContent: rule.kind }),
      el("td", { textContent: rule.target }),
      el("td", { textContent: rule.mode || "" }),
      el("td", { textContent: rule.decided_by }),
      el("td", { textContent: rule.requested_by || "" }),
      el("td", { textContent: rule.reason }),
      el("td", { textContent: when(rule.expires_at) }),
      el("td", { textContent: waiting ? "대기" : shown, className: `rule-${shown}` }),
      el("td", {}, waiting ? buttons : lapsed ? [] : state === "active" ? [el("button", {
        textContent: rule.effect === "deny" ? "되돌리기" : "끝내기", onclick: () => lift(rule),
      })] : []),
    ]);
    if (waiting && rule.approve_until !== null && rule.approve_until !== undefined) {
      row.dataset.approveUntil = String(rule.approve_until);
    }
    return row;
  }));
  $("#access-ceilings").textContent = view.ceilings.length
    ? JSON.stringify(view.ceilings, null, 2)
    : "상한이 없으면 확장도 없습니다";
  $("#access-ceilings").className = view.ceilings.length ? "detail" : "detail muted";
  $("#access-denials tbody").replaceChildren(...view.denials.map((denial) => el("tr", {}, [
    el("td", { textContent: when(denial.at) }),
    el("td", { textContent: denial.kind }),
    el("td", { textContent: denial.target }),
    el("td", { textContent: denial.mode || "" }),
    el("td", { textContent: denial.decided_by }),
  ])));
}

async function revoke(agent, revocation) {
  const reason = $("#access-reason").value.trim();
  if (!reason) return report(new Error("회수 사유를 적으세요 — 기록에 남습니다"));
  try {
    const rule = await api.revoke({ agent, reason, ...revocation });
    status(`회수됨: ${rule.target}${rule.mode ? ` (${rule.mode})` : ""} — ${rule.rule_id}`);
    await loadAccess();
  } catch (err) { report(err); }
}

async function lift(rule) {
  try {
    await api.liftRule(rule.rule_id);
    status(`되돌림: ${rule.target} — ${rule.rule_id}`);
    await loadAccess();
  } catch (err) { report(err); }
}

$("#access-form").addEventListener("submit", (event) => { event.preventDefault(); loadAccess(); });
$("#access-agent").addEventListener("change", () => { clearAccess(); loadAccess(); });
document.querySelector("#tabs button[data-tab=access]").addEventListener("click", loadAccess);

// --- 계정 (#1106) — 초대 코드와 가입 계정. 운영자 경로, 계정 저장소가 없으면 라우트가 없다 (404) -----

const accountsTabButton = document.querySelector("#tabs button[data-tab=accounts]");
// 발급한 코드 원문은 이 DOM 에만 둔다 — storage 에 쓰지 않고, 다음 발급 · 탭 재로드 · 로그아웃 때 지운다
const hideIssuedCode = () => {
  $("#invite-code").textContent = "";
  $("#invite-issued").hidden = true;
};
function showAccountsTab(visible) {
  accountsTabButton.hidden = !visible;
  if (visible) return;
  hideIssuedCode();
  pendingGeneration++;
  pendingLoad = null;
  pendingCards.clear();
  grantLoad = null;
  grantCards.clear();
  showDecisionError("");
  $("#pending-grants-list").replaceChildren();
  $("#pending-grants-note").textContent = "";
  $("#pending-grants-error").textContent = "";
  $("#pending-asks-list").replaceChildren();
  $("#pending-asks-note").textContent = "";
  $("#pending-asks-error").textContent = "";
  // 운영자 데이터를 숨긴 탭에 남기지 않는다
  $("#invites tbody").replaceChildren();
  $("#accounts tbody").replaceChildren();
  $("#external-access-list").replaceChildren();
  $("#external-access-error").textContent = "";
  if (accountsTabButton.classList.contains("active")) document.querySelector("#tabs button[data-tab=catalog]").click();
}
const accountsError = (text) => { $("#accounts-error").textContent = text; };
// 요청을 보낸 연결이 끝났으면 (로그아웃 · 자격 교체 · user 세션은 api 를 바꾸고, 세션 상실은 탭을 숨긴다)
// 늦게 온 응답을 화면에 쓰지 않는다 — 로그아웃된 화면에 초대 코드 원문이 남지 않게
const accountsStale = (client) => client !== api || accountsTabButton.hidden;
const pendingStale = (client, generation) => accountsStale(client) || generation !== pendingGeneration;

async function loadAccounts() {
  const client = api;
  accountsError("");
  let invites, accounts;
  try {
    [{ invites }, { accounts }] = await Promise.all([client.invites(), client.accounts()]);
    if (accountsStale(client)) return;
  } catch (err) {
    if (accountsStale(client)) return;
    const off = accessOff(err);
    $("#accounts-off").hidden = !off;
    $("#accounts-on").hidden = off;
    if (!off) accountsError(`계정 조회 실패: ${err.message}`);
    return;
  }
  $("#accounts-off").hidden = true;
  $("#accounts-on").hidden = false;
  $("#invites tbody").replaceChildren(...invites.map((invite) => el("tr", {}, [
    el("td", { textContent: invite.id }),
    el("td", { textContent: invite.state, className: invite.state === "unused" ? "rule-active" : "rule-lifted" }),
    el("td", { textContent: when(invite.created_at) }),
    el("td", { textContent: when(invite.expires_at) }),
    el("td", { textContent: invite.used_by || "" }),
    el("td", { textContent: when(invite.used_at) }),
    el("td", {}, invite.state === "unused" ? [el("button", { type: "button", className: "danger", textContent: "폐기",
      onclick: () => accountAction((client) => client.revokeInvite(invite.id), (r) => `초대 폐기: ${r.id}`) })] : []),
  ])));
  $("#accounts tbody").replaceChildren(...accounts.map((account) => {
    const active = account.status === "active";
    const toggle = (activate) => el("button", { type: "button", className: activate ? "" : "danger", textContent: activate ? "활성화" : "비활성화",
      onclick: () => accountAction((client) => client.setAccountActive(account.name, activate), (r) => `계정 ${r.name}: ${r.status}`) });
    // 이름이 깨진 행은 가리킬 수 없고, 상태가 깨진 행은 어느 쪽으로든 덮어써 고친다
    const buttons = account.name === null ? []
      : account.status === null ? [toggle(false), toggle(true)] : [toggle(!active)];
    return el("tr", {}, [
      el("td", { textContent: account.name ?? "(이름 없음)" }),
      el("td", { textContent: [account.status, account.damaged && "손상됨"].filter(Boolean).join(" · "),
        className: account.damaged ? "status-failed" : active ? "rule-active" : "rule-lifted" }),
      el("td", { textContent: when(account.created_at) }),
      el("td", {}, buttons),
    ]);
  }));
}

async function accountAction(action, done) {
  const client = api;
  let result;
  try { result = await action(client); }
  catch (err) { if (!accountsStale(client)) accountsError(err.message); return; }
  if (accountsStale(client)) return;
  status(done(result));
  await loadAccounts();
}

$("#invite-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  hideIssuedCode();
  const client = api;
  try {
    const invite = await client.issueInvite(Number($("#invite-days").value) * 24 * 3600);
    if (accountsStale(client)) return;
    $("#invite-code").textContent = invite.code;
    $("#invite-issued").hidden = false;
    status(`초대 코드 발급: ${invite.id} — 만료 ${when(invite.expires_at)}`);
  } catch (err) { if (!accountsStale(client)) accountsError(`발급 실패: ${err.message}`); return; }
  await loadAccounts();
});
// 외부 접속 승인 — 서버가 준 대상과 지문을 그대로 보여 주고, 누른 항목의 지문을 보낸다.
async function loadExternalAccess(message = "") {
  const client = api;
  $("#external-access-error").textContent = message;
  try {
    const { items } = await client.externalAccess();
    if (accountsStale(client)) return;
    $("#external-access-list").replaceChildren(...(items.length ? items.map((item) => {
      const name = agentShown(item.agent);
      const heading = name === item.agent ? item.agent : `${name} · ${item.agent}`;
      const state = item.state === "approved" ? "외부 접속 승인됨" : "외부 접속 승인 대기";
      const targets = (item.targets || []).map(targetItem);
      const button = el("button", {
        type: "button", className: item.state === "approved" ? "danger" : "",
        textContent: item.state === "approved" ? "승인 회수" : "외부 접속 승인",
        onclick: async () => {
          button.disabled = true;
          try {
            if (item.state === "approved") await client.revokeExternalAccess(item.agent);
            else await client.approveExternalAccess(item.agent, item.fingerprint);
            if (accountsStale(client)) return;
            await loadExternalAccess();
            await loadCatalog();
          } catch (err) {
            if (accountsStale(client)) return;
            if (err instanceof ApiError && err.status === 400 && err.code === "VAL_002" && err.details.reason === "fingerprint_mismatch") {
              await loadExternalAccess("대상이 변경되었습니다. 새 대상을 확인한 뒤 다시 승인하세요.");
            } else $("#external-access-error").textContent = err.message;
          } finally { button.disabled = false; }
        },
      });
      return el("article", { className: "approval-item" }, [
        el("div", { className: "approval-heading" }, [
          el("h3", { textContent: heading }),
          el("span", { className: `external-badge external-badge-${item.state}`, textContent: state }),
        ]),
        el("p", { className: "approval-owner", textContent: `소유자: ${item.owner || "—"}` }),
        el("ul", { className: "approval-targets" }, targets),
        button,
      ]);
    }) : [el("p", { className: "muted", textContent: "승인을 기다리는 외부 접속이 없습니다." })]));
  } catch (err) {
    if (!accountsStale(client)) $("#external-access-error").textContent = `외부 접속 조회 실패: ${err.message}`;
  }
}
accountsTabButton.addEventListener("click", () => { hideIssuedCode(); loadExternalAccess(); loadAccounts(); });

// --- 대화 세션 (#1168) ------------------------------------------------------------
// 늦은 응답은 버린다: 연결 (api) · 세대 (clearSessions 가 올린다) · 요청 순번 · 고른 세션이 모두 같을 때만 그린다

let sessionGeneration = 0;
let sessionListSequence = 0;
let sessionDetailSequence = 0;
let sessionTargetsSequence = 0;
let selectedSessionId = null;
let shownSession = null; // 상세가 지금 그린 세션 — followup · 닫기를 이것으로 판단한다
let sessionDeployments = []; // 새 세션 폼의 이름 · 배포 후보
let sessionBusy = false;
const DEFAULT_FOLLOWUP = "new_run";
const IGNORED_BY = {
  followup: "진행 중 run 이 있어 followup (ignore) 대로 무시됨",
  submission: "run 으로 제출하지 못함",
};
// steer 턴의 followup 무시는 진행 중 run 에 지시를 넣지 못한 것이다 (ignore 를 고른 것과 다르다)
const ignoredReason = (turn) => (turn.role === "steer" && turn.ignored_by === "followup"
  ? "진행 중 run 에 지시를 전달하지 못함" : IGNORED_BY[turn.ignored_by] || turn.ignored_by);
const sessionStale = (client, generation) => client !== api || generation !== sessionGeneration;
// 행동 (만들기 · 보내기 · 닫기) 의 실패는 다음 행동이나 닫기까지 남는다 — 목록 · 상세 새로고침이 지우지 않는다
const showSessionActionError = (text) => {
  $("#session-action-error-text").textContent = text;
  $("#session-action-error").hidden = !text;
};
$("#session-action-dismiss").addEventListener("click", () => showSessionActionError(""));

function clearSessionDetail() {
  shownSession = null;
  $("#session-detail-title").textContent = "세션";
  for (const id of ["#session-detail-note", "#session-detail-error", "#session-summary"]) $(id).textContent = "";
  $("#session-turns").replaceChildren();
  $("#session-text").value = "";
  $("#session-followup").value = DEFAULT_FOLLOWUP;
}

// 앞 연결 · 앞 계정의 세션 화면을 지운다
function clearSessions() {
  sessionGeneration++;
  selectedSessionId = null;
  sessionDeployments = [];
  sessionBusy = false;
  clearSessionDetail();
  $("#session-detail").hidden = true;
  $("#sessions tbody").replaceChildren();
  for (const id of ["#sessions-note", "#sessions-error", "#session-targets-note"]) $(id).textContent = "";
  showSessionActionError("");
  fillSessionTargets();
}

const sessionTarget = (target) => {
  const name = target.graph ? `graph ${graphShown(target.graph)}` : `agent ${agentShown(target.agent)}`;
  return target.deployment ? `${name} · ${target.deployment}` : name;
};

function fillSessionTargets() {
  const kind = $("#session-kind").value;
  // 그래프 대상은 서버가 ready 배포만 받는다 (degraded 는 NF_001) — 에이전트 대상은 degraded 도 받는다
  const live = sessionDeployments.filter((d) => (kind === "graph" ? d.status === "ready" : RUNNABLE_DEPLOYMENT.has(d.status)));
  const names = kind === "graph" ? live.map((d) => d.graph) : live.flatMap((d) => d.agents.map((a) => a.name));
  fillSelect("#session-name", [...new Set(names)].map((n) => [n, kind === "graph" ? graphShown(n) : agentShown(n)]));
  const name = $("#session-name").value;
  const owners = live.filter((d) => (kind === "graph" ? d.graph === name : d.agents.some((a) => a.name === name)));
  fillSelect("#session-deployment", [["", "(지정 안 함)"], ...owners.map((d) => [d.deployment_id, d.deployment_id])]);
  // 그래프 대상은 result_key, 에이전트 대상은 reply_key — 다른 쪽은 서버가 거절한다
  $("#session-result-label").hidden = kind !== "graph";
  $("#session-result-key").disabled = kind !== "graph";
  $("#session-reply-label").hidden = kind !== "agent";
  $("#session-reply-key").disabled = kind !== "agent";
  $("#session-create-button").disabled = !name;
}
$("#session-kind").addEventListener("change", fillSessionTargets);
$("#session-name").addEventListener("change", fillSessionTargets);

async function loadSessionTargets() {
  const client = api;
  const generation = sessionGeneration;
  const sequence = ++sessionTargetsSequence;
  const current = () => !sessionStale(client, generation) && sequence === sessionTargetsSequence;
  try {
    const { items } = await client.deployments();
    if (!current()) return;
    sessionDeployments = items;
    fillSessionTargets();
    $("#session-targets-note").textContent = $("#session-name").value ? "" : "준비된 배포가 없습니다 — 배포 탭에서 먼저 배포하세요.";
  } catch (err) {
    if (current()) $("#session-targets-note").textContent = `배포 목록을 읽지 못했습니다: ${err.message}`;
  }
}

async function loadSessions() {
  const client = api;
  const generation = sessionGeneration;
  const sequence = ++sessionListSequence;
  const current = () => !sessionStale(client, generation) && sequence === sessionListSequence;
  $("#sessions-note").textContent = "세션 목록을 불러오는 중…";
  try {
    const { sessions } = await client.sessions();
    if (!current()) return;
    $("#sessions tbody").replaceChildren(...(sessions.length ? sessions.map((s) => el("tr", { ariaCurrent: s.session_id === selectedSessionId ? "true" : null }, [
      el("td", { textContent: s.session_id }),
      el("td", { textContent: sessionTarget(s.target) }),
      el("td", { textContent: s.status }),
      el("td", { textContent: s.active_run || "—" }),
      el("td", { textContent: when(s.last_activity) }),
      el("td", {}, [el("button", { type: "button", textContent: "보기", onclick: () => showSessionDetail(s.session_id) })]),
    ])) : [el("tr", {}, [el("td", { colSpan: 6, className: "muted", textContent: "세션이 없습니다 — 위에서 새 세션을 만드세요." })])]));
    $("#sessions-error").textContent = "";
  } catch (err) {
    if (current()) $("#sessions-error").textContent = `세션 목록을 읽지 못했습니다: ${err.message}`;
  } finally {
    if (current()) $("#sessions-note").textContent = "";
  }
}

function syncSessionForm() {
  const open = shownSession?.status === "open";
  const active = Boolean(shownSession?.active_run);
  const followup = $("#session-followup");
  // followup 은 진행 중 run 이 있을 때만 뜻이 있다 — 없으면 서버 기본 (new_run) 으로 보낸다
  followup.disabled = !open || !active;
  if (followup.disabled) followup.value = DEFAULT_FOLLOWUP;
  $("#session-followup-hint").textContent = !shownSession ? "" : !open ? "닫힌 세션에는 보낼 수 없습니다."
    : active ? `진행 중 run ${shownSession.active_run} — 다음 메시지를 어떻게 할지 고르세요.` : "진행 중 run 이 없어 새 run 으로 제출합니다.";
  // 상세를 읽지 못한 동안에도 쓰던 글은 고칠 수 있게 둔다 — 닫힌 것을 아는 세션만 끈다 (보내기는 위에서 막는다)
  $("#session-text").disabled = Boolean(shownSession) && !open;
  $("#session-send").disabled = !open || sessionBusy;
  $("#session-close").disabled = !open || sessionBusy;
}

function renderSession(view) {
  shownSession = view;
  $("#session-detail-title").textContent = `세션 ${view.session_id}`;
  $("#session-summary").textContent = `상태: ${view.status} · 대상: ${sessionTarget(view.target)} · 진행 중 run: ${view.active_run || "없음"}`
    + ` · input_key: ${view.target.input_key} · 만든 곳: ${view.created_by} · 마지막 활동: ${when(view.last_activity)}`;
  $("#session-turns").replaceChildren(...(view.turns.length ? view.turns.map((turn) => el("li", { className: "session-turn" }, [
    el("div", { className: "session-turn-meta", textContent: `#${turn.seq} ${turn.role} · ${turn.state} · ${when(turn.at)}${turn.run_id ? ` · run ${turn.run_id}` : ""}` }),
    el("pre", { className: "session-turn-text", textContent: turn.text }),
    ...(turn.ignored_by ? [el("p", { className: "session-turn-ignored", textContent: `무시됨 — ${ignoredReason(turn)} (${turn.ignored_by})` })] : []),
  ])) : [el("li", { className: "muted", textContent: "아직 턴이 없습니다 — 첫 메시지를 보내세요." })]));
  syncSessionForm();
}

async function showSessionDetail(id) {
  const client = api;
  const generation = sessionGeneration;
  const sequence = ++sessionDetailSequence;
  const current = () => !sessionStale(client, generation) && sequence === sessionDetailSequence && selectedSessionId === id;
  // 다른 세션을 고르면 앞 세션의 내용을 바로 지운다 — 같은 세션의 새로고침은 그대로 두고 덮는다
  if (selectedSessionId !== id) clearSessionDetail();
  selectedSessionId = id;
  $("#session-detail").hidden = false;
  if (!shownSession) $("#session-detail-title").textContent = `세션 ${id}`;
  $("#session-detail-note").textContent = "불러오는 중…";
  syncSessionForm();
  for (const row of document.querySelectorAll("#sessions tbody tr")) {
    row.ariaCurrent = row.firstChild?.textContent === id ? "true" : null;
  }
  try {
    const view = await client.session(id);
    if (!current()) return;
    renderSession(view);
    $("#session-detail-error").textContent = "";
  } catch (err) {
    if (current()) $("#session-detail-error").textContent = `세션을 읽지 못했습니다: ${err.message}`;
  } finally {
    if (current()) $("#session-detail-note").textContent = "";
  }
}

const sessionRefusal = (id, err) => {
  const reason = err instanceof ApiError && err.code === "GRAPH_006" ? err.details.reason : null;
  if (reason === "closed") return `세션이 닫혔습니다 (${id}) — 새 세션을 만드세요.`;
  if (reason === "contended") return `다른 요청과 겹쳤습니다 (${id}) — 잠시 뒤 다시 시도하세요.`;
  return `${id}: ${err instanceof ApiError ? err.message : String(err)}`;
};

// 보내기 · 닫기 뒤에는 목록과 (그 세션을 아직 보고 있으면) 상세를 다시 읽는다
async function afterSessionAction(client, generation, id) {
  if (sessionStale(client, generation)) return;
  await Promise.all([loadSessions(), selectedSessionId === id ? showSessionDetail(id) : null]);
}

async function sessionAction(run) {
  const id = selectedSessionId;
  if (!id || !shownSession || sessionBusy) return;
  const client = api;
  const generation = sessionGeneration;
  sessionBusy = true;
  syncSessionForm();
  showSessionActionError("");
  try {
    await run(client, id, generation);
  } catch (err) {
    if (!sessionStale(client, generation)) showSessionActionError(sessionRefusal(id, err));
  } finally {
    if (!sessionStale(client, generation)) { sessionBusy = false; syncSessionForm(); }
  }
  await afterSessionAction(client, generation, id);
}

$("#session-message").addEventListener("submit", (event) => {
  event.preventDefault();
  const text = $("#session-text").value;
  const followup = $("#session-followup");
  const chosen = followup.value;
  const body = { text };
  if (!followup.disabled) body.followup = chosen;
  sessionAction(async (client, id, generation) => {
    const outcome = await client.sendSessionMessage(id, body);
    if (sessionStale(client, generation)) return;
    const sent = `메시지 #${outcome.seq}: ${outcome.result}${outcome.run_id ? ` (run ${outcome.run_id})` : ""}`;
    if (outcome.session_id !== id) {
      // 조용히 닫힌 세션의 메시지는 서버가 이어받은 새 세션에 넣는다 — 그 세션으로 옮겨 간다
      status(`새 세션 ${outcome.session_id} 로 이어졌습니다 — ${sent}`);
      if (selectedSessionId !== id) return;
      // 보내는 사이 새로 쓴 글은 옮겨 간 세션에 남긴다 — 상세를 바꾸면 (clearSessionDetail) 비워지므로
      const typed = $("#session-text").value;
      const picked = followup.value;
      const opening = showSessionDetail(outcome.session_id);
      if (typed !== text) $("#session-text").value = typed;
      await opening;
      // 보내는 사이 바꾼 followup 도 옮겨 간 세션에서 고를 수 있으면 되살린다
      if (picked !== chosen && selectedSessionId === outcome.session_id && !followup.disabled) followup.value = picked;
      return;
    }
    status(sent);
    if (selectedSessionId !== id) return;
    // 보내는 사이 고친 입력은 덮지 않는다 — 보낸 그대로일 때만 비운다
    if ($("#session-text").value === text) $("#session-text").value = "";
    if (followup.value === chosen) followup.value = DEFAULT_FOLLOWUP;
  });
});
$("#session-close").addEventListener("click", () => sessionAction(async (client, id, generation) => {
  await client.closeSession(id);
  if (!sessionStale(client, generation)) status(`세션 닫음: ${id}`);
}));

$("#session-create").addEventListener("submit", async (event) => {
  event.preventDefault();
  const kind = $("#session-kind").value;
  const target = { [kind]: $("#session-name").value, input_key: $("#session-input-key").value.trim() };
  // 비운 선택 필드는 보내지 않는다
  const optional = { deployment: "#session-deployment", history_key: "#session-history-key",
    [kind === "agent" ? "reply_key" : "result_key"]: kind === "agent" ? "#session-reply-key" : "#session-result-key" };
  for (const [key, selector] of Object.entries(optional)) {
    const value = $(selector).value.trim();
    if (value) target[key] = value;
  }
  const client = api;
  const generation = sessionGeneration;
  const button = $("#session-create-button");
  button.disabled = true;
  showSessionActionError("");
  let created;
  try {
    created = await client.createSession(target);
  } catch (err) {
    if (!sessionStale(client, generation)) showSessionActionError(`세션을 만들지 못했습니다: ${err instanceof ApiError ? err.message : String(err)}`);
    return;
  } finally {
    if (!sessionStale(client, generation)) button.disabled = !$("#session-name").value;
  }
  if (sessionStale(client, generation)) return;
  status(`세션 만듦: ${created.session_id}`);
  await loadSessions();
  if (!sessionStale(client, generation)) await showSessionDetail(created.session_id);
});

function refreshSessionsTab() {
  if (!hasSession() || sessionRole === "user") return;
  loadSessionTargets();
  loadSessions();
  if (selectedSessionId) showSessionDetail(selectedSessionId);
}
document.querySelector("#tabs button[data-tab=sessions]").addEventListener("click", refreshSessionsTab);

// --- 시작 ---------------------------------------------------------------------

$("#token").value = sessionStorage.getItem("aaestro.token") || "";
addRow("edge", ["START", ""]);
startSession();
