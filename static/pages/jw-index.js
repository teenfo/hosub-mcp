import { fetchJSON, el } from "../app.js";

// jw-mcp 삽화·동영상 색인 목록 (사용자 요청 2026-12-06 "정리된 목록을 대시보드에서").
//
// 데이터는 jw-mcp 의 /api/dash/illustrations · /videos (스펙 12절)를
// /api/jw/* 로 프록시해 받는다. 조회 전용 — 이 화면은 아무것도 바꾸지 않는다.
//
// 색인 글(그림 설명·요약·태그)은 로컬 LLM 이 만든 값이 섞여 있다. 전부 텍스트
// 노드로만 넣고 innerHTML 에 넣지 않는다. 그림은 wol.jw.org 공개 이미지를
// 브라우저가 직접 불러온다(lazy).
//
// 폴링하지 않는다 — 색인은 월 1회 갱신이라 새로 고칠 이유가 없다.

const PAGE_SIZE = 24;

const linkOut = (href, text, cls = "") =>
  el("a", { href, target: "_blank", rel: "noopener noreferrer", class: cls }, text);

function failure(d) {
  const msg = d.status === "unconfigured"
    ? `연결 정보가 없습니다. ${d.reason || ""}`
    : `jw-mcp 에 연결하지 못했습니다. ${d.error || ""} ${d.hint || ""}`;
  return el("div", { class: "alert alert-warning mb-0" }, msg.trim());
}

function select(options, value, placeholder) {
  const s = el("select", { class: "form-select form-select-sm" });
  s.appendChild(el("option", { value: "" }, placeholder));
  for (const o of options) {
    if (o.group) {
      const g = el("optgroup", { label: o.group });
      for (const x of o.items) g.appendChild(el("option", { value: x.value }, x.label));
      s.appendChild(g);
    } else {
      s.appendChild(el("option", { value: o.value }, o.label));
    }
  }
  s.value = value || "";
  return s;
}

function pager(page, size, total, go) {
  const last = Math.max(1, Math.ceil(total / size));
  const prev = el("button", { class: "btn btn-sm btn-outline-secondary", type: "button" }, "이전");
  const next = el("button", { class: "btn btn-sm btn-outline-secondary", type: "button" }, "다음");
  prev.disabled = page <= 1;
  next.disabled = page >= last;
  prev.addEventListener("click", () => go(page - 1));
  next.addEventListener("click", () => go(page + 1));
  return el("div", { class: "d-flex align-items-center gap-2 justify-content-end" }, [
    prev, el("span", { class: "small text-secondary" }, `${page} / ${last}`), next,
  ]);
}

// ---------------------------------------------------------------- 그림 모달

let imageModal = null;
function showImage(src, title, articleUrl) {
  if (!imageModal) {
    const titleEl = el("h6", { class: "modal-title text-truncate" });
    const imgEl = el("img", { alt: "", class: "img-fluid d-block mx-auto",
                              style: "max-height:75vh; object-fit:contain" });
    const openEl = linkOut("#", "새 창으로", "btn btn-sm btn-outline-secondary");
    const articleEl = linkOut("#", "기사 보기", "btn btn-sm btn-outline-primary");
    const node = el("div", { class: "modal fade", tabindex: "-1" },
      el("div", { class: "modal-dialog modal-dialog-centered modal-xl" },
        el("div", { class: "modal-content" }, [
          el("div", { class: "modal-header py-2" }, [
            titleEl,
            el("button", { class: "btn-close", type: "button", "data-bs-dismiss": "modal", "aria-label": "닫기" }),
          ]),
          el("div", { class: "modal-body p-2 bg-body-tertiary" }, imgEl),
          el("div", { class: "modal-footer py-2" }, [articleEl, openEl,
            el("button", { class: "btn btn-sm btn-secondary", type: "button", "data-bs-dismiss": "modal" }, "닫기")]),
        ])));
    document.body.appendChild(node);
    imageModal = { modal: new bootstrap.Modal(node), titleEl, imgEl, openEl, articleEl };
  }
  const m = imageModal;
  m.titleEl.textContent = title;
  m.imgEl.src = src;
  m.openEl.href = src;
  m.articleEl.href = articleUrl || "#";
  m.articleEl.classList.toggle("d-none", !articleUrl);
  m.modal.show();
}

// ---------------------------------------------------------------- 삽화

function illusCard(it, onTag) {
  // 그림은 서버(jw-mcp)를 거쳐 받는다 — 휴대폰 브라우저에서 wol.jw.org 그림이 바로
  // 안 열리는 일이 있었다(2026-12-06). 깨져도 설명 글이 카드를 덮지 않게 alt 는 비운다.
  // v= 는 원본 그림 주소에서 뽑은 버전 — 월간 교체로 같은 id 에 다른 그림이 와도
  // 브라우저 캐시(7일)가 옛 그림을 보여 주지 않게 한다. 서버는 이 값을 쓰지 않는다.
  const ver = String(it.image || "").split("/").slice(-3).join("-");
  const src = `/api/jw/illustrations/${encodeURIComponent(it.id)}/image?v=${encodeURIComponent(ver)}`;
  const img = el("img", {
    src, alt: "", loading: "lazy",
    class: "card-img-top", style: "aspect-ratio:16/10; object-fit:cover; background:#eee",
  });
  // 그림은 새 창이 아니라 모달로 크게 본다(사용자 요청 2026-12-07). 새 창을 원하면
  // 모달 안의 "새 창으로" 링크를 쓴다.
  const imgLink = el("a", { href: src, class: "d-block", role: "button" });
  imgLink.appendChild(img);
  imgLink.addEventListener("click", (e) => {
    e.preventDefault();
    showImage(src, it.caption || it.article_title || "삽화", it.article_url);
  });

  const meta = [it.pub_label, it.page ? `${it.page}면` : null, it.paras ? `${it.paras}항` : null]
    .filter(Boolean).join(" · ");
  const tags = el("div", { class: "d-flex flex-wrap gap-1 mt-2" });
  for (const t of it.tags || []) {
    const b = el("button", { type: "button", class: "btn btn-sm btn-outline-primary py-0 px-2" }, t);
    b.addEventListener("click", () => onTag({ tag: t }));
    tags.appendChild(b);
  }
  for (const p of it.people || []) {
    const b = el("button", { type: "button", class: "btn btn-sm btn-outline-success py-0 px-2" }, p);
    b.addEventListener("click", () => onTag({ person: p }));
    tags.appendChild(b);
  }

  const body = el("div", { class: "card-body p-2 small" }, [
    el("div", { class: "fw-semibold" }, linkOut(it.article_url, it.article_title || "(제목 없음)", "link-body-emphasis")),
    el("div", { class: "text-secondary" }, meta),
    it.heading ? el("div", { class: "text-secondary" }, `소제목: ${it.heading}`) : null,
    it.caption ? el("div", { class: "mt-1 fst-italic" }, it.caption) : null,
    el("div", { class: "mt-1" }, it.summary || it.alt || ""),
    tags,
  ]);

  if (it.section?.summary || it.alt) {
    const det = el("details", { class: "mt-2" }, [
      el("summary", { class: "text-secondary" }, "그림 설명·단락 요점"),
      it.alt ? el("div", { class: "mt-1" }, [el("span", { class: "text-secondary" }, "그림 설명: "), it.alt]) : null,
      it.section?.summary
        ? el("div", { class: "mt-1" }, [
            el("span", { class: "text-secondary" },
              `단락(${it.section.heading}${it.section.paras ? `, ${it.section.paras}항` : ""}): `),
            it.section.summary,
          ])
        : null,
      it.scriptures ? el("div", { class: "mt-1 text-secondary" }, `성구: ${it.scriptures}`) : null,
    ]);
    body.appendChild(det);
  }
  return el("div", { class: "col-12 col-sm-6 col-lg-4 col-xxl-3" },
    el("div", { class: "card h-100 shadow-sm" }, [imgLink, body]));
}

function renderIllustrations(box) {
  const state = { q: "", pub: "", issue: "", tag: "", person: "", page: 1 };
  let facets = null;
  const filters = el("div", { class: "row g-2 align-items-end mb-3" });
  const status = el("div", { class: "small text-secondary mb-2" });
  const grid = el("div", { class: "row g-3" });
  const foot = el("div", { class: "mt-3" });
  box.append(filters, status, grid, foot);

  const drawFilters = () => {
    filters.innerHTML = "";
    const q = el("input", { class: "form-control form-control-sm", placeholder: "검색어 (예: 기도 청소년)", value: state.q });
    const pub = select((facets?.pubs || []).map((p) => ({ value: p.pub, label: `${p.label || p.pub} (${p.n})` })), state.pub, "출판물 전체");
    const year = select((facets?.years || []).map((y) => ({ value: y.year, label: `${y.year} (${y.n})` })), state.issue, "연도 전체");
    const tag = select((facets?.tag_axes || []).map((a) => ({
      group: a.axis, items: a.tags.map((t) => ({ value: t.tag, label: `${t.tag} (${t.n})` })),
    })), state.tag, "태그 전체");
    const person = select((facets?.people || []).map((p) => ({ value: p.name, label: `${p.name} (${p.n})` })), state.person, "인물·장소 전체");
    const apply = () => {
      Object.assign(state, { q: q.value.trim(), pub: pub.value, issue: year.value, tag: tag.value, person: person.value, page: 1 });
      load();
    };
    q.addEventListener("keydown", (e) => { if (e.key === "Enter") apply(); });
    for (const s of [pub, year, tag, person]) s.addEventListener("change", apply);
    const go = el("button", { class: "btn btn-sm btn-primary w-100", type: "button" }, "찾기");
    go.addEventListener("click", apply);
    const reset = el("button", { class: "btn btn-sm btn-outline-secondary w-100", type: "button" }, "초기화");
    reset.addEventListener("click", () => {
      Object.assign(state, { q: "", pub: "", issue: "", tag: "", person: "", page: 1 });
      load();
    });
    const col = (w, c) => el("div", { class: w }, c);
    // 선택지 글자가 잘리지 않게 고른 칸은 내용 너비(auto)로 둔다.
    filters.append(
      col("col-12 col-lg", q), col("col-6 col-lg-auto", pub), col("col-6 col-lg-auto", year),
      col("col-6 col-lg-auto", tag), col("col-6 col-lg-auto", person),
      col("col-3 col-lg-auto", go), col("col-3 col-lg-auto", reset),
    );
  };

  let gen = 0;
  const load = async () => {
    // 늦게 도착한 옛 검색 결과가 새 결과를 덮지 않게 마지막 요청만 그린다.
    const my = ++gen;
    status.textContent = "불러오는 중…";
    const qs = new URLSearchParams();
    for (const [k, v] of Object.entries(state)) if (v !== "" && v != null) qs.set(k, v);
    qs.set("size", PAGE_SIZE);
    let d;
    try {
      d = await fetchJSON(`/api/jw/illustrations?${qs}`);
    } catch (e) {
      d = { status: "error", error: String(e) };
    }
    if (my !== gen) return;
    grid.innerHTML = "";
    foot.innerHTML = "";
    if (d.status !== "ok") {
      status.textContent = "";
      grid.appendChild(el("div", { class: "col-12" }, failure(d)));
      return;
    }
    if (!d.available) {
      status.textContent = "삽화 색인이 아직 없습니다.";
      return;
    }
    if (!facets) facets = d.facets;
    drawFilters();
    const active = [state.q && `"${state.q}"`, state.tag && `#${state.tag}`, state.person && `@${state.person}`].filter(Boolean).join(" ");
    status.textContent = `${d.total}개${active ? ` — ${active}` : ""}`;
    const onTag = (f) => { Object.assign(state, { tag: "", person: "", ...f, page: 1 }); load(); window.scrollTo(0, 0); };
    for (const it of d.items) grid.appendChild(illusCard(it, onTag));
    foot.appendChild(pager(d.page, d.size, d.total, (p) => { state.page = p; load(); window.scrollTo(0, 0); }));
  };

  drawFilters();
  load();
}

// ---------------------------------------------------------------- 동영상

function renderVideos(box) {
  const state = { q: "", source: "", experience: "", page: 1 };
  let facets = null;
  const filters = el("div", { class: "row g-2 align-items-end mb-3" });
  const status = el("div", { class: "small text-secondary mb-2" });
  const list = el("div", { class: "list-group" });
  const foot = el("div", { class: "mt-3" });
  box.append(filters, status, list, foot);

  const drawFilters = () => {
    filters.innerHTML = "";
    const q = el("input", { class: "form-control form-control-sm", placeholder: "검색어 (예: 박해 인내)", value: state.q });
    const src = select((facets?.sources || []).map((s) => ({ value: s.source, label: `${s.label || s.source} (${s.n})` })), state.source, "분류 전체");
    const exp = el("input", { class: "form-check-input", type: "checkbox", id: "jwv-exp" });
    exp.checked = state.experience === "1";
    const apply = () => {
      Object.assign(state, { q: q.value.trim(), source: src.value, experience: exp.checked ? "1" : "", page: 1 });
      load();
    };
    q.addEventListener("keydown", (e) => { if (e.key === "Enter") apply(); });
    src.addEventListener("change", apply);
    exp.addEventListener("change", apply);
    const go = el("button", { class: "btn btn-sm btn-primary w-100", type: "button" }, "찾기");
    go.addEventListener("click", apply);
    filters.append(
      el("div", { class: "col-12 col-md-5" }, q),
      el("div", { class: "col-6 col-md-3" }, src),
      el("div", { class: "col-6 col-md-2" }, el("div", { class: "form-check" }, [
        exp, el("label", { class: "form-check-label small", for: "jwv-exp" }, "경험담만"),
      ])),
      el("div", { class: "col-12 col-md-2" }, go),
    );
  };

  const segmentsBox = async (v, holder) => {
    holder.textContent = "구간 불러오는 중…";
    let d;
    try {
      d = await fetchJSON(`/api/jw/videos/${v.id}/segments?${new URLSearchParams({ q: state.q })}`);
    } catch (e) {
      d = { status: "error", error: String(e) };
    }
    holder.innerHTML = "";
    if (d.status !== "ok") {
      holder.appendChild(failure(d));
      return false; // 실패 — 다시 펼치면 다시 요청한다
    }
    const tbl = el("table", { class: "table table-sm small mb-0" });
    const tb = el("tbody");
    for (const s of d.segments) {
      tb.appendChild(el("tr", { class: s.matched ? "table-warning" : "" }, [
        el("td", { class: "text-nowrap text-secondary", style: "width:7rem" }, `${s.start}–${s.end}`),
        el("td", {}, [
          s.experience ? el("span", { class: "badge text-bg-success me-1" }, "경험담") : null,
          s.summary || "(요약 없음)",
          s.keywords?.length ? el("div", { class: "text-secondary" }, s.keywords.join(", ")) : null,
          s.scriptures ? el("div", { class: "text-secondary" }, `성구: ${s.scriptures}`) : null,
        ]),
      ]));
    }
    tbl.appendChild(tb);
    holder.appendChild(tbl);
    return true;
  };

  const row = (v) => {
    const holder = el("div", { class: "mt-2 d-none" });
    let loaded = false;
    const toggle = el("button", { class: "btn btn-sm btn-outline-secondary", type: "button" }, `구간 ${v.segments}`);
    toggle.addEventListener("click", () => {
      holder.classList.toggle("d-none");
      if (!loaded && !holder.classList.contains("d-none")) {
        loaded = true;
        segmentsBox(v, holder).then((ok) => { if (!ok) loaded = false; });
      }
    });
    const badges = [
      v.duration ? el("span", { class: "badge text-bg-light border" }, v.duration) : null,
      v.experiences ? el("span", { class: "badge text-bg-success" }, `경험담 ${v.experiences}`) : null,
      v.hits ? el("span", { class: "badge text-bg-warning" }, `맞은 구간 ${v.hits}`) : null,
      v.summarized < v.segments ? el("span", { class: "badge text-bg-secondary" }, `요약 ${v.summarized}/${v.segments}`) : null,
    ];
    return el("div", { class: "list-group-item" }, [
      el("div", { class: "d-flex flex-wrap gap-2 align-items-center" }, [
        el("span", { class: "fw-semibold" }, linkOut(v.url, v.title, "link-body-emphasis")),
        ...badges,
        el("span", { class: "ms-auto" }, toggle),
      ]),
      el("div", { class: "small text-secondary" }, [v.source_label, v.published].filter(Boolean).join(" · ")),
      v.summary ? el("div", { class: "small mt-1" }, v.summary) : null,
      holder,
    ]);
  };

  let gen = 0;
  const load = async () => {
    const my = ++gen; // 옛 응답 무시(삽화 쪽과 같은 이유)
    status.textContent = "불러오는 중…";
    const qs = new URLSearchParams();
    for (const [k, v] of Object.entries(state)) if (v !== "" && v != null) qs.set(k, v);
    qs.set("size", PAGE_SIZE);
    let d;
    try {
      d = await fetchJSON(`/api/jw/videos?${qs}`);
    } catch (e) {
      d = { status: "error", error: String(e) };
    }
    if (my !== gen) return;
    list.innerHTML = "";
    foot.innerHTML = "";
    if (d.status !== "ok") {
      status.textContent = "";
      list.appendChild(failure(d));
      return;
    }
    if (!d.available) {
      status.textContent = "동영상 색인이 아직 없습니다.";
      return;
    }
    if (!facets) { facets = d.facets; drawFilters(); }
    status.textContent = `${d.total}편${state.q ? ` — "${state.q}"` : ""}`;
    for (const v of d.items) list.appendChild(row(v));
    foot.appendChild(pager(d.page, d.size, d.total, (p) => { state.page = p; load(); window.scrollTo(0, 0); }));
  };

  drawFilters();
  load();
}

export default {
  id: "jw-index",
  title: "JW 색인",
  icon: "bi-images",
  group: "jw-mcp",
  async render(container) {
    const tabs = el("ul", { class: "nav nav-tabs mb-3" });
    const panes = {
      illus: el("div"),
      video: el("div", { class: "d-none" }),
    };
    const started = new Set();
    const show = (key) => {
      for (const [k, pane] of Object.entries(panes)) pane.classList.toggle("d-none", k !== key);
      for (const a of tabs.querySelectorAll("a")) a.classList.toggle("active", a.dataset.key === key);
      if (!started.has(key)) {
        started.add(key);
        (key === "illus" ? renderIllustrations : renderVideos)(panes[key]);
      }
    };
    for (const [key, label] of [["illus", "삽화"], ["video", "동영상"]]) {
      const a = el("a", { class: "nav-link", href: "#", "data-key": key }, label);
      a.addEventListener("click", (e) => { e.preventDefault(); show(key); });
      tabs.appendChild(el("li", { class: "nav-item" }, a));
    }
    container.append(tabs, panes.illus, panes.video);
    show("illus");
  },
};
