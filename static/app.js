// 대시보드 셸 + 해시 라우터 (Bootstrap 5 admin, 멀티 페이지).
//
// 새 페이지 추가:
//   1) static/pages/<이름>.js 를 만들어 default 로 { id, title, icon, render(container, ctx) } export
//   2) static/pages/index.js 의 PAGES 배열에 import 한 줄 추가
// 사이드바 링크와 라우팅은 PAGES 로부터 자동 생성된다.
//
// 페이지 render(container, ctx): container 를 채운다. 주기 갱신이 필요하면
// ctx.addTimer(setInterval(...)) 로 등록하면 페이지 이동 시 자동 정리된다.

import { PAGES } from "./pages/index.js";

// --- 공용 유틸 (페이지/패널에서 import) ---
export async function fetchJSON(path) {
  const res = await fetch(path, { headers: { Accept: "application/json" } });
  if (res.status === 401) {
    window.location.href = "/login";
    throw new Error("unauthorized");
  }
  if (!res.ok) throw new Error("HTTP " + res.status);
  return res.json();
}

export function el(tag, attrs = {}, children = []) {
  const node = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (v == null) continue;
    if (k === "class") node.className = v;
    else if (k === "html") node.innerHTML = v;
    else node.setAttribute(k, v);
  }
  for (const c of [].concat(children)) {
    if (c == null) continue;
    // 숫자·불리언 등 비문자 원시값도 텍스트로 — appendChild(숫자)는 TypeError
    node.appendChild(c instanceof Node ? c : document.createTextNode(String(c)));
  }
  return node;
}

export function bar(percent, warnAt = 75, errAt = 90) {
  const p = Math.max(0, Math.min(100, percent));
  const tone = p >= errAt ? "danger" : p >= warnAt ? "warning" : "success";
  const wrap = el("div", { class: "progress", role: "progressbar", style: "height:8px" });
  wrap.appendChild(el("div", { class: `progress-bar text-bg-${tone}`, style: `width:${p}%` }));
  return wrap;
}

export function badge(text, tone) {
  return el("span", { class: `badge text-bg-${tone}` }, text);
}

// 카드 컬럼 헬퍼: 페이지에서 카드 그리드를 쉽게 구성
export function card(titleHtml, bodyNode, { wide = false, icon = "" } = {}) {
  const col = el("div", { class: wide ? "col-12" : "col-12 col-xl-6" });
  const c = el("div", { class: "card shadow-sm h-100" });
  c.appendChild(
    el("div", { class: "card-header" }, el("span", { html: (icon ? `<i class="bi ${icon}"></i>` : "") + titleHtml }))
  );
  const body = el("div", { class: "card-body" });
  if (bodyNode) body.appendChild(bodyNode);
  c.appendChild(body);
  col.appendChild(c);
  return { col, body };
}

// 패널 배열(대시보드 페이지)을 카드로 마운트. ctx.addTimer 로 폴링 정리.
export function mountPanels(container, panels, ctx) {
  const row = el("div", { class: "row g-3" });
  container.appendChild(row);
  for (const panel of panels) {
    const { col, body } = card(panel.title, null, { wide: panel.wide, icon: panel.icon });
    col.id = "panel-" + panel.id;
    row.appendChild(col);
    const tick = async () => {
      try {
        await panel.render(body);
      } catch (e) {
        if (e && e.message === "unauthorized") return;
        body.innerHTML = "";
        body.appendChild(el("div", { class: "text-danger small" }, "불러오기 실패: " + e.message));
      }
    };
    tick();
    if (panel.refreshMs) ctx.addTimer(setInterval(tick, panel.refreshMs));
  }
}

// --- 사이드바 생성 ---
const nav = document.getElementById("sidebar-nav");
let lastGroup = null;
for (const p of PAGES) {
  // 그룹이 바뀌면 그룹 헤더를 한 번 넣고, 그룹 소속 페이지는 들여쓴다.
  if (p.group && p.group !== lastGroup) {
    nav.appendChild(
      el("li", { class: "nav-item mt-2" },
        el("span", { class: "nav-group-header",
          html: `<i class="bi bi-collection"></i> ${p.group}` }))
    );
  }
  lastGroup = p.group || null;
  nav.appendChild(
    el("li", { class: "nav-item" }, [
      el("a", { class: "nav-link" + (p.group ? " ps-4" : ""), href: "#/" + p.id, "data-route": p.id },
        el("span", { html: `<i class="bi ${p.icon}"></i> ${p.title}` })),
    ])
  );
}

// --- 라우터 ---
const content = document.getElementById("content");
const pageTitle = document.getElementById("page-title");
let timers = [];
function clearTimers() {
  timers.forEach(clearInterval);
  timers = [];
}
function routeId() {
  return location.hash.replace(/^#\/?/, "") || PAGES[0].id;
}
async function renderRoute() {
  clearTimers();
  const id = routeId();
  const page = PAGES.find((p) => p.id === id || (p.aliases || []).includes(id)) || PAGES[0];
  content.innerHTML = "";
  // 사이드바 활성화
  document.querySelectorAll("#sidebar-nav .nav-link").forEach((l) =>
    l.classList.toggle("active", l.getAttribute("data-route") === page.id)
  );
  pageTitle.innerHTML = `<i class="bi ${page.icon}"></i> ${page.title}`;
  // 모바일에서 페이지 선택 시 사이드바 닫기
  const oc = window.bootstrap && bootstrap.Offcanvas.getInstance(document.getElementById("sidebar"));
  if (oc) oc.hide();
  const ctx = { addTimer: (t) => timers.push(t) };
  try {
    await page.render(content, ctx);
  } catch (e) {
    if (e && e.message === "unauthorized") return;
    content.appendChild(el("div", { class: "alert alert-danger" }, "페이지 오류: " + e.message));
  }
}
window.addEventListener("hashchange", renderRoute);
renderRoute();

// --- 외장 디스크 경고 (모든 페이지 상단) ---
// 2026-12-02 에 /data 가 끊긴 채 10시간 동안 아무도 몰랐다. 감시 타이머(1분)의 결과를
// 1분마다 읽어, 문제가 있으면 어느 페이지에 있든 맨 위에 띄운다. API: /api/storage
const storageBanner = el("div", { id: "storage-banner" });
content.parentNode.insertBefore(storageBanner, content);
// 상단 상태 버튼(항상 보임)과, 누르면 뜨는 디스크별 상세 모달.
// (예전에는 페이지 맨 위에 카드로 펼쳐져 본문을 밀어냈다)
const storagePill = document.getElementById("storage-pill");
const storageSub = el("div", { class: "small text-secondary" });
const storageBody = el("div", { class: "modal-body pt-2" });
const storageModalEl = el("div", { class: "modal fade", id: "storage-modal", tabindex: "-1",
                                   "aria-labelledby": "storage-modal-title" },
  el("div", { class: "modal-dialog modal-dialog-centered modal-lg modal-dialog-scrollable" },
    el("div", { class: "modal-content" }, [
      el("div", { class: "modal-header py-2" }, [
        el("div", {}, [
          el("h5", { class: "modal-title", id: "storage-modal-title",
                     html: '<i class="bi bi-device-hdd"></i> 외장 디스크 상태' }),
          storageSub,
        ]),
        el("button", { class: "btn-close", type: "button", "data-bs-dismiss": "modal",
                       "aria-label": "닫기" }),
      ]),
      storageBody,
      el("div", { class: "modal-footer py-2" },
        el("button", { class: "btn btn-sm btn-secondary", type: "button",
                       "data-bs-dismiss": "modal" }, "닫기")),
    ])));
document.body.appendChild(storageModalEl);
const storageModal = new bootstrap.Modal(storageModalEl);
let storageModalOpen = false;
storageModalEl.addEventListener("show.bs.modal", () => { storageModalOpen = true; });
storageModalEl.addEventListener("hidden.bs.modal", () => { storageModalOpen = false; });
let lastStorage = null;
storagePill.addEventListener("click", () => {
  storageModalOpen = true;
  renderStorageDetail();
  storageModal.show();
});

const PROBLEM_KO = {
  disk_absent: "디스크 빠짐", not_mounted: "마운트 안 됨", stale: "연결 끊김",
  read_only: "읽기 전용 잠김", io_error: "입출력 오류", hung: "응답 없음",
};

function setPill(tone, text, title) {
  const color = { ok: "text-success", bad: "text-danger", unknown: "text-secondary" }[tone];
  storagePill.className = "btn btn-sm " + (tone === "bad" ? "btn-outline-danger" : "btn-outline-secondary");
  storagePill.title = title;
  storagePill.innerHTML = "";
  storagePill.append(el("i", { class: `bi bi-circle-fill ${color}` }), " ",
    el("span", { class: "d-none d-sm-inline" }, text));
}

function renderStorageDetail() {
  if (!storageModalOpen) return;   // 열려 있을 때만 그린다(1분 갱신도 열린 동안 반영)
  const s = lastStorage;
  storageSub.textContent =
    s && s.monitor_last_run ? `1분마다 점검 · 마지막 ${fmtKst(s.monitor_last_run)}` : "감시 기록 없음";
  storageBody.innerHTML = "";
  const body = storageBody;
  if (!s) {
    body.appendChild(el("div", { class: "small text-secondary" }, "상태를 불러오지 못했습니다."));
  } else if (!(s.mounts || []).length) {
    body.appendChild(el("div", { class: "small text-secondary" }, "감시 대상 디스크가 없습니다."));
  } else {
    for (const m of s.mounts || []) {
      const li = m.last_incident;
      body.appendChild(el("div", { class: "d-flex flex-wrap gap-2 align-items-baseline py-1 small" }, [
        el("i", { class: `bi bi-circle-fill ${m.ok ? "text-success" : "text-danger"}` }),
        el("span", { class: "fw-medium" }, `${m.label} (${m.path})`),
        el("span", { class: m.ok ? "text-success" : "text-danger" },
          m.ok ? "정상" : `${PROBLEM_KO[m.problem] || m.problem}${m.since ? " · " + fmtKst(m.since) + "부터" : ""}`),
        el("span", { class: "text-secondary mono" }, m.device || ""),
        li ? el("span", { class: "text-secondary" },
          `· 지난 장애: ${PROBLEM_KO[li.problem] || li.problem} ${fmtKst(li.from)} ~ ${fmtKst(li.to)}`) : null,
      ]));
    }
  }
}

// 서버 기준 한국 시간으로 표시한다(보는 사람이 중국 등 다른 시간대에 있어도 같은 시각)
function fmtKst(iso) {
  if (!iso) return "";
  const p = Object.fromEntries(new Intl.DateTimeFormat("ko-KR", {
    timeZone: "Asia/Seoul", month: "numeric", day: "numeric", hour: "2-digit", minute: "2-digit", hour12: false,
  }).formatToParts(new Date(iso)).map((x) => [x.type, x.value]));
  return `${p.month}/${p.day} ${p.hour}:${p.minute} (한국)`;
}
function fmtSpan(iso) {
  const m = Math.max(0, Math.round((Date.now() - new Date(iso)) / 60000));
  return m < 60 ? `${m}분` : `${Math.floor(m / 60)}시간 ${m % 60}분`;
}

async function refreshStorageBanner() {
  let s;
  try {
    const r = await fetch("/api/storage", { headers: { Accept: "application/json" } });
    if (!r.ok) throw new Error("HTTP " + r.status);
    s = await r.json();
  } catch {
    lastStorage = null;
    setPill("unknown", "디스크 ?", "디스크 상태를 불러오지 못했습니다");
    renderStorageDetail();
    return;
  }
  lastStorage = s;
  const stale = s.monitor_last_run && Date.now() - new Date(s.monitor_last_run) > 5 * 60000;
  const bad = (s.mounts || []).filter((m) => !m.ok);
  if (bad.length) setPill("bad", "디스크 장애", bad.map((m) => `${m.path}: ${m.message}`).join("\n"));
  else if (stale || !s.monitor_last_run) setPill("unknown", "디스크 감시 멈춤", "디스크 감시 타이머가 돌지 않습니다");
  else setPill("ok", "디스크 정상", (s.mounts || []).map((m) => `${m.path} 정상`).join(", ") + " · 누르면 자세히");
  renderStorageDetail();
  storageBanner.innerHTML = "";
  for (const m of s.mounts || []) {
    if (m.ok) {
      // 최근 24시간 안에 복구된 장애는 한 줄로 알려 준다(닫으면 그 장애는 다시 안 보임)
      const li = m.last_incident;
      const key = li && `hosub:storage-ack:${m.path}:${li.from}`;
      let acked = false;
      try { acked = key && localStorage.getItem(key); } catch { /* 저장소 막힘 */ }
      if (li && Date.now() - new Date(li.to) < 86400000 && !acked) {
        const close = el("button", { type: "button", class: "btn-close btn-sm ms-2", "aria-label": "닫기" });
        close.onclick = () => { try { localStorage.setItem(key, "1"); } catch { /* */ } refreshStorageBanner(); };
        storageBanner.appendChild(el("div", { class: "alert alert-warning py-2 small d-flex align-items-center" }, [
          el("span", { class: "flex-grow-1" },
            `${m.label}(${m.path}) 장애가 있었고 복구됐습니다: ${fmtKst(li.from)} ~ ${fmtKst(li.to)}. `
            + "그 사이 업로드·작업은 다시 해야 할 수 있습니다."),
          close,
        ]));
      }
      continue;
    }
    storageBanner.appendChild(el("div", { class: "alert alert-danger mb-3", role: "alert" }, [
      el("div", { class: "fw-semibold", html: '<i class="bi bi-exclamation-octagon-fill"></i> ' }, [
        `${m.label}(${m.path}) — ${m.message}`,
      ]),
      el("div", { class: "small mt-1" },
        (m.since ? `${fmtKst(m.since)}부터 · ${fmtSpan(m.since)}째. ` : "방금 감지됨. ")
        + (m.impact ? `멈춘 기능: ${m.impact}.` : "")),
      m.detail ? el("div", { class: "small mt-1 mono" }, m.detail) : null,
      el("div", { class: "small mt-1" },
        "Claude 에게 「hosub 디스크 복구해 줘」라고 요청하세요 (절차: docs/STORAGE.md)."),
    ]));
  }
  // 감시 자체가 멈췄으면 경고도 조용해진다 — 그것도 알린다
  if (s.monitor_last_run && Date.now() - new Date(s.monitor_last_run) > 5 * 60000) {
    storageBanner.appendChild(el("div", { class: "alert alert-secondary py-2 small" },
      `디스크 감시가 ${fmtSpan(s.monitor_last_run)}째 실행되지 않았습니다 (hosub-storage-check.timer 확인 필요).`));
  }
}
refreshStorageBanner();
setInterval(refreshStorageBanner, 60000);

// --- 테마 토글 ---
const themeBtn = document.getElementById("theme-toggle");
function applyThemeIcon() {
  const cur = document.documentElement.getAttribute("data-bs-theme");
  themeBtn.innerHTML = cur === "dark" ? '<i class="bi bi-sun"></i>' : '<i class="bi bi-moon-stars"></i>';
}
applyThemeIcon();
themeBtn.addEventListener("click", () => {
  const next = document.documentElement.getAttribute("data-bs-theme") === "dark" ? "light" : "dark";
  document.documentElement.setAttribute("data-bs-theme", next);
  localStorage.setItem("hosub-theme", next);
  applyThemeIcon();
});

// --- 시계 ---
function updateClock() {
  const c = document.getElementById("clock");
  if (c) c.textContent = new Date().toLocaleString("ko-KR");
}
updateClock();
setInterval(updateClock, 1000);

// --- 이스터에그 (코나미 → 파티) ---
(function easterEgg() {
  const seq = ["ArrowUp", "ArrowUp", "ArrowDown", "ArrowDown", "ArrowLeft", "ArrowRight", "ArrowLeft", "ArrowRight", "b", "a"];
  let i = 0;
  window.addEventListener("keydown", (e) => {
    i = e.key === seq[i] ? i + 1 : 0;
    if (i === seq.length) {
      document.body.classList.toggle("hosub-party");
      i = 0;
    }
  });
})();
