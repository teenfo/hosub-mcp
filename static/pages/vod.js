// 영상 VOD — 업로드 → 자동 변환(HLS) → 공개 링크.
// 시청 페이지는 https://hosub.duckdns.org/v/<키>/ (로그인 없음, 링크를 아는 사람만).
// API: src/dashboard.py 의 /api/vod*, 변환 워커: src/vod.py (hosub-vod.service)
import { fetchJSON, el, badge, bar } from "../app.js";

const LANG = { ko: "한국어", en: "영어", ja: "일본어", zh: "중국어" };

function fmtBytes(n) {
  if (!n && n !== 0) return "";
  const u = ["B", "KB", "MB", "GB", "TB"];
  let i = 0;
  while (n >= 1024 && i < u.length - 1) { n /= 1024; i++; }
  return n.toFixed(i >= 3 ? 1 : 0) + u[i];
}
function fmtDur(s) {
  s = Math.round(s || 0);
  const h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60), x = s % 60;
  const p = (v) => String(v).padStart(2, "0");
  return h ? `${h}:${p(m)}:${p(x)}` : `${m}:${p(x)}`;
}

async function send(method, path, body) {
  const res = await fetch(path, {
    method,
    headers: { "Content-Type": "application/json", Accept: "application/json" },
    body: body ? JSON.stringify(body) : undefined,
  });
  if (res.status === 401) { window.location.href = "/login"; throw new Error("unauthorized"); }
  return res.json().catch(() => ({ ok: false, error: "HTTP " + res.status }));
}

// fetch 는 업로드 진행률을 못 주므로 XHR
function uploadFile(file, onProgress) {
  return new Promise((resolve) => {
    const xhr = new XMLHttpRequest();
    xhr.open("POST", "/api/vod/upload?name=" + encodeURIComponent(file.name));
    xhr.setRequestHeader("Content-Type", "application/octet-stream");
    xhr.upload.onprogress = (e) => { if (e.lengthComputable) onProgress(e.loaded / e.total * 100); };
    xhr.onload = () => {
      if (xhr.status === 401) { window.location.href = "/login"; return; }
      let r; try { r = JSON.parse(xhr.responseText); } catch { r = { ok: false, error: "HTTP " + xhr.status }; }
      resolve(r);
    };
    xhr.onerror = () => resolve({ ok: false, error: "네트워크 오류 — 연결이 끊겼습니다." });
    xhr.send(file);
  });
}

async function copyText(text, btn) {
  try {
    await navigator.clipboard.writeText(text);
  } catch {
    window.prompt("링크를 복사하세요", text);
    return;
  }
  const old = btn.innerHTML;
  btn.innerHTML = '<i class="bi bi-check2"></i> 복사됨';
  setTimeout(() => { btn.innerHTML = old; }, 1500);
}

export default {
  id: "vod",
  title: "재생 목록",
  icon: "bi-play-btn",
  async render(container, ctx) {
    const row = el("div", { class: "row g-3" });
    container.appendChild(row);

    // --- 업로드 카드 ---
    const upCol = el("div", { class: "col-12 col-xl-5" });
    const upCard = el("div", { class: "card shadow-sm h-100" });
    upCard.appendChild(el("div", { class: "card-header", html: '<i class="bi bi-cloud-arrow-up"></i> 영상 올리기' }));
    const upBody = el("div", { class: "card-body" });
    const input = el("input", { type: "file", class: "form-control", accept: "video/*,.mkv,.mts,.m2ts,.smi,.srt,.vtt,.ass", multiple: "" });
    const upList = el("div", { class: "mt-3 d-flex flex-column gap-2" });
    upBody.append(
      input,
      el("div", { class: "form-text" },
        "올리면 자동으로 변환(1080p·720p)된 뒤 위 목록에 공유 링크가 생깁니다. "
        + "자막(.smi·.srt)은 영상과 같은 이름으로 함께 고르면 자동으로 붙습니다(언어가 여럿이면 '제목.en.srt')."),
      upList,
    );
    upCard.appendChild(upBody);
    upCol.appendChild(upCard);

    // --- 진행 카드 (대기·변환·실패) ---
    const qCol = el("div", { class: "col-12 col-xl-7" });
    const qCard = el("div", { class: "card shadow-sm h-100" });
    const qHeader = el("div", { class: "card-header d-flex justify-content-between align-items-center" }, [
      el("span", { html: '<i class="bi bi-hourglass-split"></i> 변환 현황' }),
      el("span", { class: "small text-secondary" }),
    ]);
    const qBody = el("div", { class: "card-body" });
    qCard.append(qHeader, qBody);
    qCol.appendChild(qCard);

    // --- 영상 목록 ---
    const libCol = el("div", { class: "col-12" });
    const libCard = el("div", { class: "card shadow-sm" });
    libCard.appendChild(el("div", { class: "card-header", html: '<i class="bi bi-collection-play"></i> 실시간 재생 목록 <span class="text-secondary small">— 링크를 받은 사람은 로그인 없이 바로 재생</span>' }));
    const libBody = el("div", { class: "card-body" });
    libCard.appendChild(libBody);
    libCol.appendChild(libCard);

    // 재생 목록이 이 페이지의 주인공 — 맨 위에 둔다
    row.append(libCol, upCol, qCol);

    let lastLibSig = "";

    const renderQueue = (res) => {
      qBody.innerHTML = "";
      if (res.disk) {
        qHeader.lastChild.textContent = `남은 공간 ${fmtBytes(res.disk.free)} / ${fmtBytes(res.disk.total)}`;
      }
      if (!res.queue.length && !res.failed.length) {
        qBody.appendChild(el("div", { class: "text-secondary small" }, "변환 대기 중인 영상이 없습니다."));
        return;
      }
      for (const q of res.queue) {
        const line = el("div", { class: "mb-3" }, [
          el("div", { class: "d-flex justify-content-between small" }, [
            el("span", { class: "text-truncate me-2" }, q.name),
            q.state === "processing"
              ? badge(q.percent != null ? `변환 중 ${q.percent}%` : "변환 시작", "primary")
              : badge("대기", "secondary"),
          ]),
        ]);
        if (q.state === "processing") line.appendChild(el("div", { class: "mt-1" }, bar(q.percent || 0, 101, 101)));
        qBody.appendChild(line);
      }
      for (const f of res.failed) {
        const retry = el("button", { class: "btn btn-sm btn-outline-primary" }, "다시 시도");
        const del = el("button", { class: "btn btn-sm btn-outline-danger" }, "지우기");
        retry.onclick = async () => { await send("POST", "/api/vod/failed/" + encodeURIComponent(f.name)); load(); };
        del.onclick = async () => {
          if (!confirm(`실패한 원본 '${f.name}' 을 지울까요?`)) return;
          await send("DELETE", "/api/vod/failed/" + encodeURIComponent(f.name)); load();
        };
        qBody.appendChild(el("div", { class: "alert alert-warning py-2 small mb-2" }, [
          el("div", { class: "d-flex justify-content-between align-items-center gap-2" }, [
            el("span", { class: "fw-medium text-truncate" }, "변환 실패: " + f.name),
            el("span", { class: "d-flex gap-1 flex-shrink-0" }, [retry, del]),
          ]),
          el("pre", { class: "mono small mb-0 mt-2", style: "white-space:pre-wrap;max-height:120px;overflow:auto" },
            f.log_tail || ""),
        ]));
      }
    };

    const renderLibrary = (videos) => {
      libBody.innerHTML = "";
      if (!videos.length) {
        libBody.appendChild(el("div", { class: "text-secondary small" }, "아직 재생 가능한 영상이 없습니다."));
        return;
      }
      const list = el("div", { class: "d-flex flex-column gap-3" });
      for (const v of videos) {
        const thumb = v.poster
          ? el("img", { src: `/v/${v.key}/poster.jpg`, alt: "", loading: "lazy",
                        style: "width:160px;aspect-ratio:16/9;object-fit:cover;border-radius:6px;background:#000" })
          : el("div", { style: "width:160px;aspect-ratio:16/9;border-radius:6px;background:#222" });
        const copyBtn = el("button", { class: "btn btn-sm btn-primary", html: '<i class="bi bi-link-45deg"></i> 링크 복사' });
        copyBtn.onclick = () => copyText(v.url, copyBtn);
        const openBtn = el("a", { class: "btn btn-sm btn-outline-secondary", href: v.url, target: "_blank", rel: "noopener",
                                  html: '<i class="bi bi-box-arrow-up-right"></i> 열기' });
        const renBtn = el("button", { class: "btn btn-sm btn-outline-secondary", html: '<i class="bi bi-pencil"></i> 제목' });
        renBtn.onclick = async () => {
          const t = window.prompt("새 제목", v.title);
          if (t == null || !t.trim()) return;
          const r = await send("POST", `/api/vod/${v.key}/title`, { title: t });
          if (!r.ok) alert(r.error || "실패"); load(true);
        };
        const subInput = el("input", { type: "file", accept: ".smi,.sami,.srt,.vtt,.ass,.ssa", style: "display:none" });
        const subBtn = el("button", { class: "btn btn-sm btn-outline-secondary", html: '<i class="bi bi-badge-cc"></i> 자막 추가' });
        subBtn.onclick = () => subInput.click();
        subInput.onchange = async () => {
          const f = subInput.files[0];
          subInput.value = "";
          if (!f) return;
          subBtn.disabled = true;
          const res = await fetch(`/api/vod/${v.key}/subtitles?name=${encodeURIComponent(f.name)}`, {
            method: "POST", headers: { "Content-Type": "application/octet-stream" }, body: f,
          });
          const r = await res.json().catch(() => ({ ok: false, error: "HTTP " + res.status }));
          subBtn.disabled = false;
          if (!r.ok) alert(r.error || "자막을 붙이지 못했습니다.");
          load(true);
        };
        const delBtn = el("button", { class: "btn btn-sm btn-outline-danger", html: '<i class="bi bi-trash"></i> 삭제' });
        delBtn.onclick = async () => {
          if (!confirm(`'${v.title}' 을 삭제할까요?\n공유한 링크도 바로 열리지 않게 됩니다. 되돌릴 수 없습니다.`)) return;
          const r = await send("DELETE", `/api/vod/${v.key}`);
          if (!r.ok) alert(r.error || "실패"); load(true);
        };
        list.appendChild(el("div", { class: "d-flex gap-3 align-items-start flex-wrap" }, [
          thumb,
          el("div", { class: "flex-grow-1", style: "min-width:220px" }, [
            el("div", { class: "fw-medium" }, v.title),
            el("div", { class: "small text-secondary mt-1" },
              `${fmtDur(v.duration)} · ${(v.renditions || []).map((r) => r.split("x")[1] + "p").join("/")}`
              + ((v.subtitles || []).length ? ` · 자막 ${v.subtitles.map((l) => LANG[l] || l).join("·")}` : "")
              + ` · ${fmtBytes(v.size)} · ${(v.created_at || "").slice(0, 16).replace("T", " ")}`),
            el("div", { class: "mono small text-secondary text-truncate mt-1" }, v.url),
            el("div", { class: "d-flex gap-1 flex-wrap mt-2" }, [copyBtn, openBtn, renBtn, subBtn, subInput, delBtn]),
          ]),
        ]));
      }
      libBody.appendChild(list);
    };

    const load = async (force = false) => {
      let res;
      try { res = await fetchJSON("/api/vod"); } catch (e) { return; }
      if (!res.ok) {
        qBody.innerHTML = "";
        qBody.appendChild(el("div", { class: "alert alert-warning mb-0 small" }, res.error || "VOD 정보를 가져오지 못했습니다."));
        return;
      }
      renderQueue(res);
      // 목록은 바뀌었을 때만 다시 그린다(썸네일 깜빡임 방지)
      const sig = JSON.stringify(res.videos.map((v) => [v.key, v.title, v.subtitles]));
      if (force || sig !== lastLibSig) { lastLibSig = sig; renderLibrary(res.videos); }
    };

    const SUB_RE = /\.(smi|sami|srt|vtt|ass|ssa)$/i;
    input.onchange = async () => {
      // 자막을 먼저 올린다 — 워커가 영상을 집을 때 짝 자막이 이미 있어야 한다
      const files = [...input.files].sort((a, b) => SUB_RE.test(b.name) - SUB_RE.test(a.name));
      input.value = "";
      for (const file of files) {
        const label = el("div", { class: "d-flex justify-content-between small" }, [
          el("span", { class: "text-truncate me-2" }, file.name),
          el("span", { class: "text-secondary flex-shrink-0" }, fmtBytes(file.size)),
        ]);
        const pb = el("div", { class: "progress", style: "height:8px" },
          el("div", { class: "progress-bar", style: "width:0%" }));
        const msg = el("div", { class: "small text-secondary" }, "올리는 중… 이 페이지를 닫지 마세요.");
        upList.prepend(el("div", {}, [label, pb, msg]));
        const r = await uploadFile(file, (p) => {
          pb.firstChild.style.width = p.toFixed(1) + "%";
          msg.textContent = `올리는 중 ${p.toFixed(0)}% — 이 페이지를 닫지 마세요.`;
        });
        if (r.ok) {
          pb.firstChild.classList.add("bg-success");
          msg.textContent = "업로드 완료 — 곧 변환이 시작됩니다.";
        } else {
          pb.firstChild.classList.add("bg-danger");
          msg.className = "small text-danger";
          msg.textContent = r.error || "업로드 실패";
        }
        load();
      }
    };

    await load(true);
    ctx.addTimer(setInterval(load, 5000));
  },
};
