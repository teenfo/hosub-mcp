"""영상 VOD — 올린 영상을 HLS 로 변환해 링크로 공개한다.

흐름:
    대시보드 업로드(또는 inbox/ 에 파일 복사)
      → 워커(hosub-vod.service)가 HLS 로 변환 (1080p·720p, 회선에 따라 자동 전환)
      → public/<키>/ 에 게시
      → Caddy 가 https://hosub.duckdns.org/v/<키>/ 로 정적 서빙 (계정 없음, 링크 공유)

디렉터리 (HOSUB_VOD_ROOT, 기본 /data/vod — 같은 파일시스템이어야 rename 이 원자적이다):
    inbox/      변환 대기. '.' 으로 시작하거나 .part 로 끝나는 파일은 아직 쓰는 중이라 건너뛴다.
    work/       변환 중인 원본과 출력(<키>.out/). 워커가 죽으면 재기동 시 inbox/ 로 되돌린다.
    public/     공개 디렉터리 — Caddy 가 이곳만 낸다. <키>/ 와 _player/(hls.js).
    meta/       <키>.json — 제목·원본 이름·길이 등. **공개되지 않는다.**
    originals/  원본 보관(<키>.<확장자>) — **보관소(HOSUB_VOD_ARCHIVE)를 못 쓸 때만**.
                원본은 외장하드 한 곳에만 둔다: 보관소가 있으면 거기로 옮기고, 외장하드에서
                가져온 영상(.source 표시)이면 사본을 지운다. 같은 영상이 두 벌 남지 않게.
    failed/     변환 실패한 원본 + <이름>.log

보안:
    키는 secrets.token_urlsafe(12) — 96비트라 추측할 수 없다. public/ 은 폴더 목록을
    내지 않으므로(Caddy browse 없음) 링크를 받은 사람만 볼 수 있다. 업로드·이름변경·삭제는
    대시보드 로그인(세션) 뒤에만 있다.

워커는 CPU 를 오래 쓴다(1시간 영상 ≈ 30~40분). 트레이딩 장중 매매를 방해하지 않도록
systemd 유닛에서 Nice·CPUWeight·IOSchedulingClass=idle 로 우선순위를 낮춘다.
"""

from __future__ import annotations

import html
import json
import logging
import os
import re
import secrets
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import vod_subs
from .vod_subs import SUB_EXTS

log = logging.getLogger("hosub.vod")

KST = timezone(timedelta(hours=9))
REPO_ROOT = Path(__file__).resolve().parent.parent
HLS_JS = REPO_ROOT / "static" / "vendor" / "hls" / "hls.min.js"

VIDEO_EXTS = {".mp4", ".mov", ".m4v", ".mkv", ".webm", ".avi", ".ts", ".mts", ".m2ts", ".wmv", ".flv", ".3gp"}
_KEY_RE = re.compile(r"^[A-Za-z0-9_-]{16}$")
_SUBDIRS = ("inbox", "work", "public", "meta", "originals", "failed")
# inbox 파일이 이만큼 안 바뀌어야 "다 복사됐다"로 본다 (scp·SMB 로 넣는 경우 대비)
_STABLE_SECONDS = 30
_TITLE_MAX = 200

# 화질 사다리 — 짧은 변 기준. (짧은 변, 최대 비트레이트 kbps, CRF)
# 10명 안팎 동시 시청 × 최대 5Mbps = 50Mbps 가 집 업로드 상한의 기준이다.
_LADDER = ((1080, 5000, 21), (720, 2800, 22))
_LOW = (1500, 23)  # 720p 미만 원본


def root() -> Path:
    return Path(os.environ.get("HOSUB_VOD_ROOT", "/data/vod"))


def public_base() -> str:
    return os.environ.get("HOSUB_VOD_PUBLIC_BASE", "https://hosub.duckdns.org/v").rstrip("/")


def ensure_dirs(base: Path) -> None:
    for d in _SUBDIRS:
        (base / d).mkdir(parents=True, exist_ok=True)


def new_key() -> str:
    return secrets.token_urlsafe(12)  # 16자, 96비트


def valid_key(key: str) -> bool:
    return bool(_KEY_RE.match(key or ""))


def safe_filename(name: str, *, allow_subs: bool = False) -> str | None:
    """업로드 파일 이름 정리. 경로 성분 제거, 영상(allow_subs 면 자막 포함)이 아니면 None."""
    name = os.path.basename((name or "").replace("\\", "/")).strip()
    name = re.sub(r"[\x00-\x1f/]", "", name).lstrip(".")
    allowed = VIDEO_EXTS | SUB_EXTS if allow_subs else VIDEO_EXTS
    if not name or Path(name).suffix.lower() not in allowed:
        return None
    return name[:180]


def _now() -> str:
    return datetime.now(KST).isoformat(timespec="seconds")


# --- 메타 ---------------------------------------------------------------------


def read_meta(base: Path, key: str) -> dict | None:
    try:
        return json.loads((base / "meta" / f"{key}.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def write_meta(base: Path, key: str, meta: dict) -> None:
    p = base / "meta" / f"{key}.json"
    tmp = p.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(meta, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, p)


def _dir_size(p: Path) -> int:
    total = 0
    for f in p.rglob("*"):
        try:
            if f.is_file():
                total += f.stat().st_size
        except OSError:
            pass
    return total


def list_library(base: Path) -> dict:
    """대시보드용 전체 현황: 게시된 영상 + 대기·변환 중 + 실패."""
    videos = []
    for mp in (base / "meta").glob("*.json"):
        try:
            m = json.loads(mp.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        key = m.get("key")
        if not valid_key(key or "") or not (base / "public" / key).is_dir():
            continue
        m["url"] = f"{public_base()}/{key}/"
        videos.append(m)
    videos.sort(key=lambda m: m.get("created_at", ""), reverse=True)

    queue = []
    for f in sorted((base / "inbox").iterdir()) if (base / "inbox").is_dir() else []:
        if f.is_file() and not f.name.startswith(".") and f.suffix.lower() in VIDEO_EXTS:
            queue.append({"name": f.name, "size": f.stat().st_size, "state": "queued"})
    status = _read_status(base)
    if status:
        queue.insert(0, {**status, "state": "processing"})

    failed = []
    if (base / "failed").is_dir():
        for f in sorted((base / "failed").iterdir()):
            if f.is_file() and not f.name.endswith(".log"):
                lg = f.with_name(f.name + ".log")
                tail = lg.read_text(encoding="utf-8", errors="replace")[-1500:] if lg.exists() else ""
                failed.append({"name": f.name, "size": f.stat().st_size, "log_tail": tail})

    try:
        du = shutil.disk_usage(base)
        disk = {"total": du.total, "used": du.used, "free": du.free}
    except OSError:
        disk = None
    return {"videos": videos, "queue": queue, "failed": failed, "disk": disk, "root": str(base)}


def rename(base: Path, key: str, title: str) -> dict | None:
    meta = read_meta(base, key) if valid_key(key) else None
    if meta is None:
        return None
    meta["title"] = (title or "").strip()[:_TITLE_MAX] or meta.get("title") or "영상"
    write_meta(base, key, meta)
    pub = base / "public" / key
    if pub.is_dir():
        (pub / "index.html").write_text(render_player(meta), encoding="utf-8")
    return meta


def delete(base: Path, key: str) -> bool:
    """공개 링크·메타·원본을 모두 지운다. 링크는 즉시 404 가 된다."""
    if not valid_key(key):
        return False
    found = False
    pub = base / "public" / key
    if pub.is_dir():
        # 먼저 이름을 바꿔 공개 경로에서 즉시 빠지게 한 뒤 지운다
        trash = base / "work" / f".del-{key}-{secrets.token_hex(4)}"
        os.rename(pub, trash)
        shutil.rmtree(trash, ignore_errors=True)
        found = True
    mp = base / "meta" / f"{key}.json"
    if mp.exists():
        mp.unlink()
        found = True
    for f in (base / "originals").glob(f"{key}.*"):
        f.unlink(missing_ok=True)
        found = True
    return found


def delete_failed(base: Path, name: str) -> bool:
    name = os.path.basename(name or "")
    if not name:
        return False
    hit = False
    for f in (base / "failed" / name, base / "failed" / f"{name}.log"):
        if f.is_file():
            f.unlink()
            hit = True
    return hit


def retry_failed(base: Path, name: str) -> bool:
    name = os.path.basename(name or "")
    src = base / "failed" / name
    if not name or not src.is_file():
        return False
    os.replace(src, base / "inbox" / name)
    (base / "failed" / f"{name}.log").unlink(missing_ok=True)
    return True


# --- 변환 ---------------------------------------------------------------------


@dataclass
class Probe:
    width: int
    height: int
    duration: float
    has_audio: bool
    fps: float
    # 컨테이너 안 텍스트 자막: (스트림 index, 언어)
    subs: list = field(default_factory=list)


def probe(path: Path) -> Probe:
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-print_format", "json", "-show_streams", "-show_format", str(path)],
        capture_output=True, text=True, timeout=60,
    )
    if out.returncode != 0:
        raise RuntimeError(f"ffprobe 실패: {out.stderr.strip()[-500:]}")
    data = json.loads(out.stdout or "{}")
    streams = data.get("streams") or []
    v = next((s for s in streams if s.get("codec_type") == "video"
              and not (s.get("disposition") or {}).get("attached_pic")), None)
    if v is None:
        raise RuntimeError("영상 트랙이 없습니다")
    w, h = int(v.get("width") or 0), int(v.get("height") or 0)
    # 폰 세로 영상: 회전 메타데이터가 있으면 ffmpeg 가 자동 회전하므로 가로·세로를 바꿔 계산
    rot = 0
    for sd in v.get("side_data_list") or []:
        if "rotation" in sd:
            rot = int(float(sd["rotation"]))
    rot = int(float((v.get("tags") or {}).get("rotate", rot)))
    if abs(rot) % 180 == 90:
        w, h = h, w
    num, _, den = str(v.get("avg_frame_rate") or "0/1").partition("/")
    try:
        fps = float(num) / float(den or 1)
    except (ValueError, ZeroDivisionError):
        fps = 0.0
    duration = float((data.get("format") or {}).get("duration") or v.get("duration") or 0)
    has_audio = any(s.get("codec_type") == "audio" for s in streams)
    subs = [
        (int(s["index"]), vod_subs.norm_lang((s.get("tags") or {}).get("language")))
        for s in streams
        if s.get("codec_type") == "subtitle" and s.get("codec_name") in vod_subs.TEXT_SUB_CODECS
    ]
    if w <= 0 or h <= 0:
        raise RuntimeError("영상 크기를 알 수 없습니다")
    return Probe(width=w, height=h, duration=duration, has_audio=has_audio, fps=fps, subs=subs)


def _even(x: float) -> int:
    return max(2, int(round(x / 2)) * 2)


def renditions(p: Probe) -> list[dict]:
    """원본 크기로 화질 단계를 정한다. 원본보다 키우지 않는다."""
    short = min(p.width, p.height)
    (hi, hi_kbps, hi_crf), (mid, mid_kbps, mid_crf) = _LADDER
    if short >= hi * 0.92:  # 1000px 이상 → 1080p + 720p
        out = [(min(short, hi), hi_kbps, hi_crf), (mid, mid_kbps, mid_crf)]
    elif short >= mid * 0.97:  # 700px 이상 → 720p 하나
        out = [(min(short, mid), mid_kbps, mid_crf)]
    else:  # 작은 원본은 크기 그대로
        out = [(short, *_LOW)]
    res = []
    for t, kbps, crf in out:
        scale = t / short
        res.append({
            "width": _even(p.width * scale),
            "height": _even(p.height * scale),
            "maxrate": kbps,
            "crf": crf,
        })
    return res


def ffmpeg_argv(src: Path, outdir: Path, p: Probe, rends: list[dict], progress: Path | None = None) -> list[str]:
    n = len(rends)
    split = f"[0:v:0]split={n}" + "".join(f"[s{i}]" for i in range(n))
    scales = ";".join(
        f"[s{i}]scale={r['width']}:{r['height']}:flags=bicubic,format=yuv420p[v{i}]"
        for i, r in enumerate(rends)
    )
    fps_cap = 60 if p.fps > 60 else None
    argv = ["ffmpeg", "-hide_banner", "-nostdin", "-y", "-loglevel", "error"]
    if progress:
        argv += ["-progress", str(progress)]
    argv += ["-i", str(src), "-filter_complex", f"{split};{scales}"]
    for i in range(n):
        argv += ["-map", f"[v{i}]"]
        if p.has_audio:
            argv += ["-map", "0:a:0"]
    argv += ["-c:v", "libx264", "-preset", "veryfast", "-profile:v", "high"]
    for i, r in enumerate(rends):
        argv += [f"-crf:v:{i}", str(r["crf"]),
                 f"-maxrate:v:{i}", f"{r['maxrate']}k",
                 f"-bufsize:v:{i}", f"{r['maxrate'] * 2}k"]
    if fps_cap:
        argv += ["-r", str(fps_cap)]
    # 4초마다 키프레임 → 모든 화질의 세그먼트 경계가 맞아 화질 전환이 매끄럽다
    argv += ["-force_key_frames", "expr:gte(t,n_forced*4)", "-sc_threshold", "0"]
    if p.has_audio:
        argv += ["-c:a", "aac", "-b:a", "128k", "-ac", "2"]
    vmap = " ".join(f"v:{i},a:{i}" if p.has_audio else f"v:{i}" for i in range(n))
    argv += [
        "-f", "hls", "-hls_time", "4", "-hls_playlist_type", "vod",
        "-hls_flags", "independent_segments",
        "-hls_segment_filename", str(outdir / "v%v" / "seg_%05d.ts"),
        "-master_pl_name", "master.m3u8",
        "-var_stream_map", vmap,
        str(outdir / "v%v" / "index.m3u8"),
    ]
    return argv


def _fmt_duration(sec: float) -> str:
    sec = int(round(sec or 0))
    h, m, x = sec // 3600, sec % 3600 // 60, sec % 60
    return f"{h}:{m:02d}:{x:02d}" if h else f"{m}:{x:02d}"


def _share_tags(meta: dict) -> str:
    """메신저 링크 미리보기(Open Graph·Twitter) 태그.

    카카오톡·iMessage·위챗·텔레그램은 링크를 받으면 이 태그를 읽어 썸네일·제목을
    보여 준다. 썸네일은 대시보드 재생 목록과 같은 poster.jpg 이고, 크롤러가 따라갈 수
    있게 **절대 URL** 이어야 한다(상대 경로는 대부분 무시한다).
    """
    key = meta.get("key") or ""
    if not valid_key(key):
        return ""
    page = f"{public_base()}/{key}/"
    title = html.escape(meta.get("title") or "영상", quote=True)
    desc = html.escape(f"재생 시간 {_fmt_duration(meta.get('duration'))}", quote=True)
    tags = [
        '<meta property="og:type" content="video.other">',
        f'<meta property="og:url" content="{page}">',
        f'<meta property="og:title" content="{title}">',
        f'<meta property="og:description" content="{desc}">',
        f'<meta name="description" content="{desc}">',
    ]
    if meta.get("poster"):
        tags.append(f'<meta property="og:image" content="{page}poster.jpg">')
        tags.append('<meta property="og:image:type" content="image/jpeg">')
        # 썸네일 크기 = 원본 비율로 가로 최대 1280 (process() 의 scale 과 같은 규칙)
        try:
            w, h = (int(x) for x in str(meta.get("source", "")).split("x"))
            pw = min(1280, w)
            tags.append(f'<meta property="og:image:width" content="{pw}">')
            tags.append(f'<meta property="og:image:height" content="{_even(h * pw / w)}">')
        except (ValueError, ZeroDivisionError):
            pass
        tags.append('<meta name="twitter:card" content="summary_large_image">')
        tags.append(f'<meta name="twitter:image" content="{page}poster.jpg">')
    tags.append(f'<meta name="twitter:title" content="{title}">')
    return "\n".join(tags)


def render_player(meta: dict) -> str:
    title = html.escape(meta.get("title") or "영상")
    poster = "poster.jpg" if meta.get("poster") else ""
    share = _share_tags(meta)
    return f"""<!doctype html>
<html lang="ko">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex, nofollow">
<meta name="referrer" content="no-referrer">
<title>{title}</title>
{share}
<style>
  :root {{ color-scheme: dark; }}
  html, body {{ margin: 0; background: #0b0b0c; color: #e8e8ea;
    font-family: -apple-system, BlinkMacSystemFont, "Apple SD Gothic Neo", "Noto Sans KR", sans-serif; }}
  main {{ max-width: 1100px; margin: 0 auto; padding: 16px; }}
  video {{ width: 100%; max-height: 80vh; background: #000; border-radius: 8px; display: block; }}
  video::cue {{ font-size: 1.05em; background: rgba(0,0,0,.6); }}
  h1 {{ font-size: 1.15rem; font-weight: 600; margin: 14px 2px 4px; line-height: 1.4; }}
  .err {{ color: #f19999; font-size: .9rem; margin-top: 10px; display: none; }}
</style>
</head>
<body>
<main>
  <video id="v" controls playsinline preload="metadata" {f'poster="{poster}"' if poster else ""}></video>
  <h1>{title}</h1>
  <div class="err" id="err">영상을 불러오지 못했습니다. 잠시 뒤 새로고침해 주세요.</div>
</main>
<script src="../_player/hls.min.js"></script>
<script>
(function () {{
  var v = document.getElementById("v"), src = "master.m3u8";
  function fail() {{ document.getElementById("err").style.display = "block"; }}
  if (window.Hls && Hls.isSupported()) {{
    var hls = new Hls({{ capLevelToPlayerSize: true }});
    hls.on(Hls.Events.ERROR, function (_, d) {{
      if (!d.fatal) return;
      if (d.type === Hls.ErrorTypes.NETWORK_ERROR) hls.startLoad();
      else if (d.type === Hls.ErrorTypes.MEDIA_ERROR) hls.recoverMediaError();
      else fail();
    }});
    hls.on(Hls.Events.MANIFEST_PARSED, function () {{
      // 자막이 있으면 기본(한국어) 트랙을 켠다
      var t = hls.subtitleTracks || [];
      if (t.length) {{
        var i = t.findIndex(function (x) {{ return x.default; }});
        hls.subtitleTrack = i >= 0 ? i : 0;
        hls.subtitleDisplay = true;
      }}
    }});
    hls.loadSource(src);
    hls.attachMedia(v);
  }} else if (v.canPlayType("application/vnd.apple.mpegurl")) {{
    v.src = src;  // iOS Safari: 내장 HLS
    v.addEventListener("error", fail);
    // 내장 플레이어는 자막을 기본으로 숨긴다 — 첫 자막 트랙(한국어)을 켠다
    var shown = false;
    v.textTracks.addEventListener("addtrack", function () {{
      if (shown) return;
      for (var k = 0; k < v.textTracks.length; k++) {{
        var tt = v.textTracks[k];
        if (tt.kind === "subtitles" || tt.kind === "captions") {{ tt.mode = "showing"; shown = true; break; }}
      }}
    }});
  }} else {{ fail(); }}
}})();
</script>
</body>
</html>
"""


def refresh_players(base: Path) -> int:
    """게시된 모든 영상의 index.html 을 현재 템플릿으로 다시 쓴다(미리보기 태그 등 반영)."""
    n = 0
    for mp in (base / "meta").glob("*.json"):
        key = mp.stem
        meta = read_meta(base, key)
        pub = base / "public" / key
        if not meta or not valid_key(key) or not pub.is_dir():
            continue
        new = render_player(meta)
        idx = pub / "index.html"
        if not idx.exists() or idx.read_text(encoding="utf-8") != new:
            tmp = pub / ".index.html.tmp"
            tmp.write_text(new, encoding="utf-8")
            os.replace(tmp, idx)
            n += 1
    return n


def install_player(base: Path) -> None:
    """public/_player/hls.min.js 를 저장소 사본과 맞춘다."""
    dst = base / "public" / "_player" / "hls.min.js"
    dst.parent.mkdir(parents=True, exist_ok=True)
    if HLS_JS.exists() and (not dst.exists() or dst.read_bytes() != HLS_JS.read_bytes()):
        tmp = dst.with_suffix(".tmp")
        shutil.copyfile(HLS_JS, tmp)
        os.replace(tmp, dst)


def _status_path(base: Path) -> Path:
    return base / "work" / "status.json"


def _read_status(base: Path) -> dict | None:
    try:
        st = json.loads(_status_path(base).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    prog = st.get("progress_file")
    dur = st.get("duration") or 0
    if prog and dur:
        try:
            text = Path(prog).read_text(encoding="utf-8", errors="replace")
            ms = [int(m) for m in re.findall(r"out_time_us=(\d+)", text)]
            if ms:
                st["percent"] = round(min(99.9, ms[-1] / 1e6 / dur * 100), 1)
        except OSError:
            pass
    st.pop("progress_file", None)
    return st


def ready_files(base: Path, now: float | None = None) -> list[Path]:
    """inbox 에서 변환할 준비가 된 파일 (오래된 것부터)."""
    now = now or time.time()
    out = []
    for f in (base / "inbox").iterdir():
        if not f.is_file() or f.name.startswith(".") or f.suffix.lower() not in VIDEO_EXTS:
            continue  # 자막 파일은 짝이 되는 영상과 함께 처리된다
        try:
            if now - f.stat().st_mtime < _STABLE_SECONDS:
                continue  # 아직 복사 중일 수 있다
        except OSError:
            continue
        out.append(f)
    return sorted(out, key=lambda f: f.stat().st_mtime)


def recover(base: Path) -> None:
    """워커 재기동 시: 변환 도중 죽은 원본은 inbox 로 되돌리고 반쯤 만든 출력은 지운다."""
    for f in (base / "work").iterdir():
        if f.is_dir():
            shutil.rmtree(f, ignore_errors=True)
        elif f.name in ("status.json",) or f.name.endswith(".progress"):
            f.unlink(missing_ok=True)
        elif f.is_file():
            os.replace(f, base / "inbox" / f.name)
            log.warning("변환 중단된 파일 재대기: %s", f.name)


# --- 자막 · 원본 보관 -------------------------------------------------------------


def _sidecars(inbox: Path, video_name: str) -> list[tuple[Path, str | None]]:
    """영상과 이름이 같은 자막 파일: '제목.smi', '제목.srt', '제목.en.srt' …"""
    stem = Path(video_name).stem
    out = []
    for f in inbox.iterdir():
        if not f.is_file() or f.suffix.lower() not in SUB_EXTS:
            continue
        base = f.name[: -len(f.suffix)]
        if base == stem:
            out.append((f, None))
        elif base.startswith(stem + ".") and vod_subs.norm_lang(base[len(stem) + 1:]):
            out.append((f, vod_subs.norm_lang(base[len(stem) + 1:])))
    return out


def _load_tracks(files: list[tuple[Path, str | None]]) -> dict[str, list]:
    tracks: dict[str, list] = {}
    for f, lang in files:
        try:
            for lg, cues in vod_subs.load_file(f, lang).items():
                tracks.setdefault(lg, cues)  # 먼저 온 것 우선
        except Exception as exc:  # 자막 하나가 깨져도 영상 게시는 막지 않는다
            log.warning("자막 읽기 실패 %s: %s", f.name, exc)
    return tracks


def add_subtitles(base: Path, key: str, path: Path, lang: str | None = None) -> list[str]:
    """이미 게시된 영상에 자막 파일을 붙인다. 붙은 언어 목록을 반환(없으면 [])."""
    meta = read_meta(base, key) if valid_key(key) else None
    pub = base / "public" / key
    if meta is None or not pub.is_dir():
        raise LookupError("영상을 찾을 수 없습니다")
    tracks = vod_subs.load_file(Path(path), vod_subs.norm_lang(lang) if lang else None)
    added = vod_subs.attach(pub, meta, tracks)
    if added:
        write_meta(base, key, meta)
        (pub / "index.html").write_text(render_player(meta), encoding="utf-8")
    return added


def archive_root() -> Path | None:
    p = os.environ.get("HOSUB_VOD_ARCHIVE", "").strip()
    return Path(p) if p else None


def _run_priv(argv: list[str]) -> subprocess.CompletedProcess:
    """보관소(외장하드)는 choho 전용 마운트(umask 077)라 hosub 가 직접 못 쓴다.
    먼저 그냥 해 보고, 막히면 sudo -n 으로 다시 한다(hosub 는 NOPASSWD sudo)."""
    res = subprocess.run(argv, capture_output=True, text=True, timeout=1800)
    if res.returncode != 0 and os.geteuid() != 0 and shutil.which("sudo"):
        res = subprocess.run(["sudo", "-n", *argv], capture_output=True, text=True, timeout=1800)
    return res


def _priv_ok(argv: list[str]) -> bool:
    return _run_priv(argv).returncode == 0


def archive_available(adir: Path | None) -> bool:
    if adir is None:
        return False
    parent = adir.parent
    return _priv_ok(["test", "-d", str(parent)]) and _priv_ok(["mkdir", "-p", str(adir)])


def _safe_title(title: str) -> str:
    t = re.sub(r'[\\/:*?"<>|\x00-\x1f]', " ", title or "").strip(" .")
    return re.sub(r"\s+", " ", t)[:150] or "영상"


def store_file(src: Path, dest_dir: Path, name: str) -> Path:
    """dest_dir/name 으로 복사(겹치면 ' (2)'), 크기를 맞춰 본 뒤 src 를 지운다."""
    stem, ext = os.path.splitext(name)
    dest = dest_dir / name
    n = 2
    while _priv_ok(["test", "-e", str(dest)]):
        dest = dest_dir / f"{stem} ({n}){ext}"
        n += 1
    res = _run_priv(["cp", "--no-preserve=all", "--", str(src), str(dest)])
    if res.returncode != 0:
        raise OSError(f"보관소 복사 실패: {res.stderr.strip()[-300:]}")
    size = _run_priv(["stat", "-c", "%s", str(dest)]).stdout.strip()
    if size != str(src.stat().st_size):
        _run_priv(["rm", "-f", "--", str(dest)])
        raise OSError(f"보관소 복사본 크기 불일치: {dest}")
    src.unlink()
    return dest


def _sub_suffix(path: Path, lang: str | None) -> str:
    return (f".{lang}" if lang and lang != "ko" else "") + path.suffix.lower()


def settle_original(base: Path, key: str, meta: dict, src: Path,
                    sidecars: list[tuple[Path, str | None]], source_path: str | None) -> None:
    """게시 뒤 원본 처리 — 같은 영상이 두 벌 남지 않게.

    1) 외장하드에서 가져온 영상(source_path): 원본이 이미 거기 있으니 사본을 지운다
    2) 보관소(HOSUB_VOD_ARCHIVE)를 쓸 수 있으면 '제목.확장자' 로 옮긴다(자막은 '제목.smi' 등)
    3) 둘 다 아니면 originals/ 에 둔다(예전 방식)
    """
    if source_path:
        meta["source_path"] = source_path
        src.unlink(missing_ok=True)
        for f, _ in sidecars:
            f.unlink(missing_ok=True)
        return
    adir = archive_root()
    try:
        if archive_available(adir):
            title = _safe_title(meta.get("title") or Path(src.name).stem)
            dest = store_file(src, adir, title + src.suffix.lower())
            meta["archived_path"] = str(dest)
            for f, lang in sidecars:
                try:
                    store_file(f, adir, Path(dest.name).stem + _sub_suffix(f, lang))
                except OSError as exc:
                    log.warning("자막 보관 실패 %s: %s", f.name, exc)
            return
    except OSError as exc:
        log.warning("보관소로 옮기지 못함(originals 에 둠): %s", exc)
    os.replace(src, base / "originals" / f"{key}{src.suffix.lower()}")
    for f, lang in sidecars:
        if f.exists():
            os.replace(f, base / "originals" / f"{key}{_sub_suffix(f, lang)}")


def _marker(base: Path, name: str) -> Path:
    """외장하드에서 가져온 영상 표시: inbox/.<이름>.source 에 원래 경로."""
    return base / "inbox" / f".{name}.source"


def process(base: Path, src_in_inbox: Path) -> str:
    """inbox 의 파일 하나를 변환·게시한다. 성공 시 키를 반환, 실패 시 failed/ 로 옮기고 예외."""
    name = src_in_inbox.name
    sidecars = _sidecars(base / "inbox", name)
    marker = _marker(base, name)
    source_path = marker.read_text(encoding="utf-8").strip() if marker.exists() else None
    src = base / "work" / name
    os.replace(src_in_inbox, src)
    key = new_key()
    out = base / "work" / f"{key}.out"
    progress = base / "work" / f"{key}.progress"
    try:
        if src.suffix.lower() not in VIDEO_EXTS:
            raise RuntimeError(f"지원하지 않는 확장자: {src.suffix}")
        p = probe(src)
        rends = renditions(p)
        for i in range(len(rends)):
            (out / f"v{i}").mkdir(parents=True, exist_ok=True)
        _status_path(base).write_text(json.dumps({
            "name": name, "key": key, "duration": p.duration, "started_at": _now(),
            "renditions": [f"{r['width']}x{r['height']}" for r in rends],
            "progress_file": str(progress),
        }, ensure_ascii=False), encoding="utf-8")
        log.info("변환 시작 %s → %s (%s)", name, key, [r["height"] for r in rends])
        t0 = time.monotonic()
        res = subprocess.run(ffmpeg_argv(src, out, p, rends, progress), capture_output=True, text=True)
        if res.returncode != 0:
            raise RuntimeError(f"ffmpeg 실패 (exit {res.returncode}):\n{res.stderr[-3000:]}")
        if not (out / "master.m3u8").exists():
            raise RuntimeError("master.m3u8 이 만들어지지 않았습니다")

        # 썸네일 — 10% 지점 (짧으면 0초)
        at = max(0.0, min(p.duration * 0.1, max(p.duration - 0.5, 0)))
        poster_ok = subprocess.run(
            ["ffmpeg", "-hide_banner", "-nostdin", "-y", "-loglevel", "error", "-ss", f"{at:.2f}",
             "-i", str(src), "-frames:v", "1", "-vf", "scale='min(1280,iw)':-2", "-q:v", "4",
             str(out / "poster.jpg")],
            capture_output=True, timeout=120,
        ).returncode == 0

        meta = {
            "key": key,
            "title": Path(name).stem[:_TITLE_MAX],
            "original_name": name,
            "created_at": _now(),
            "duration": round(p.duration, 2),
            "source": f"{p.width}x{p.height}",
            "renditions": [f"{r['width']}x{r['height']}" for r in rends],
            "poster": poster_ok,
            "size": _dir_size(out),
            "encode_seconds": round(time.monotonic() - t0, 1),
        }
        # 자막: 같은 이름의 자막 파일이 먼저, 없는 언어는 컨테이너 안 자막으로
        tracks = _load_tracks(sidecars)
        if p.subs:
            for lg, cues in vod_subs.extract_embedded(src, p.subs).items():
                tracks.setdefault(lg, cues)
        if tracks:
            vod_subs.attach(out, meta, tracks)
            log.info("자막 %s", meta.get("subtitles"))

        (out / "index.html").write_text(render_player(meta), encoding="utf-8")
        write_meta(base, key, meta)
        os.rename(out, base / "public" / key)  # 원자적 게시
        log.info("게시 완료 %s → %s (%.0fs)", name, key, meta["encode_seconds"])
        # 여기부터는 게시가 끝난 뒤라 실패해도 영상은 살아 있다
        try:
            settle_original(base, key, meta, src, sidecars, source_path)
        except Exception as exc:
            log.error("원본 처리 실패(영상은 게시됨) %s: %s", name, exc)
        finally:
            marker.unlink(missing_ok=True)
            meta["size"] = _dir_size(base / "public" / key)
            write_meta(base, key, meta)
        return key
    except Exception as exc:
        shutil.rmtree(out, ignore_errors=True)
        if src.exists():
            os.replace(src, base / "failed" / name)
        (base / "failed" / f"{name}.log").write_text(f"{_now()}\n{exc}\n", encoding="utf-8")
        log.error("변환 실패 %s: %s", name, str(exc)[:500])
        raise
    finally:
        progress.unlink(missing_ok=True)
        _status_path(base).unlink(missing_ok=True)


def worker(base: Path, interval: float = 10.0, once: bool = False) -> None:
    ensure_dirs(base)
    install_player(base)
    updated = refresh_players(base)  # 템플릿이 바뀌었으면 기존 영상 페이지에도 반영
    if updated:
        log.info("플레이어 페이지 %d개 갱신", updated)
    recover(base)
    log.info("VOD 워커 시작: %s", base)
    while True:
        files = ready_files(base)
        for f in files:
            try:
                process(base, f)
            except Exception:
                pass  # failed/ 로 옮겨졌다 — 다음 파일 계속
        if once:
            return
        if not files:
            time.sleep(interval)


def import_source(base: Path, path: str) -> Path:
    """외장하드 등 다른 곳의 영상을 원본은 그대로 두고 변환 대기열에 넣는다.

    사본을 inbox 로 복사하고 원래 경로를 .source 표시로 남긴다 → 변환이 끝나면 사본을
    지운다(원본은 그 자리에 하나만). 같은 이름의 자막 파일도 함께 가져온다.
    root 로 실행하면 파일 주인을 inbox 주인(hosub)에 맞춘다.
    """
    srcp = Path(path)
    if srcp.suffix.lower() not in VIDEO_EXTS or not srcp.is_file():
        raise ValueError(f"영상 파일이 아닙니다: {path}")
    ensure_dirs(base)
    inbox = base / "inbox"
    st = inbox.stat()
    old = time.time() - _STABLE_SECONDS * 4  # 바로 변환 대상이 되게
    files = [srcp] + [f for f in srcp.parent.iterdir()
                      if f.is_file() and f.suffix.lower() in SUB_EXTS
                      and (f.stem == srcp.stem or f.stem.startswith(srcp.stem + "."))]
    for f in files[1:] + files[:1]:  # 자막 먼저, 영상은 마지막(워커가 영상을 집을 때 자막이 있어야)
        dest = inbox / f.name
        tmp = inbox / f".import-{secrets.token_hex(4)}.part"
        shutil.copyfile(f, tmp)
        if os.geteuid() == 0:
            os.chown(tmp, st.st_uid, st.st_gid)
        if f is srcp:
            m = _marker(base, f.name)
            m.write_text(str(srcp), encoding="utf-8")
            if os.geteuid() == 0:
                os.chown(m, st.st_uid, st.st_gid)
        os.utime(tmp, (old, old))
        os.replace(tmp, dest)
    return inbox / srcp.name


def _sha256(path: Path) -> str:
    import hashlib

    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def link_source(base: Path, key: str, path: str) -> bool:
    """이미 게시된 영상의 서버 원본이 path 와 내용(sha256)까지 같으면 서버 사본을 지운다."""
    meta = read_meta(base, key) if valid_key(key) else None
    locals_ = [f for f in (base / "originals").glob(f"{key}.*") if f.suffix.lower() in VIDEO_EXTS]
    if meta is None or len(locals_) != 1 or not Path(path).is_file():
        return False
    if _sha256(locals_[0]) != _sha256(Path(path)):
        return False
    locals_[0].unlink()
    meta["source_path"] = str(path)
    write_meta(base, key, meta)
    return True


def archive_existing(base: Path, key: str, dest_dir: str | None = None, name: str | None = None) -> Path | None:
    """이미 게시된 영상의 서버 원본(+자막)을 보관소로 옮긴다."""
    meta = read_meta(base, key) if valid_key(key) else None
    adir = Path(dest_dir) if dest_dir else archive_root()
    if meta is None or not archive_available(adir):
        return None
    files = sorted((base / "originals").glob(f"{key}.*"))
    video = next((f for f in files if f.suffix.lower() in VIDEO_EXTS), None)
    if video is None:
        return None
    title = _safe_title(name or meta.get("title") or key)
    dest = store_file(video, adir, title + video.suffix.lower())
    for f in files:
        if f is not video and f.suffix.lower() in SUB_EXTS:
            lang = vod_subs.lang_from_filename(f)
            store_file(f, adir, Path(dest.name).stem + _sub_suffix(f, lang))
    meta["archived_path"] = str(dest)
    write_meta(base, key, meta)
    return dest


def main(argv: list[str]) -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    base = root()
    cmd = argv[1] if len(argv) > 1 else "help"
    if cmd == "worker":
        worker(base)
    elif cmd == "list":
        lib = list_library(base)
        for v in lib["videos"]:
            print(f"{v['key']}  {v.get('duration', 0) / 60:6.1f}분  {v['title']}  {v['url']}")
        for q in lib["queue"]:
            print(f"[{q['state']}] {q['name']} {q.get('percent', '')}")
        for f in lib["failed"]:
            print(f"[failed] {f['name']}")
    elif cmd == "rename" and len(argv) >= 4:
        print("ok" if rename(base, argv[2], " ".join(argv[3:])) else "not found")
    elif cmd == "subs" and len(argv) in (4, 5):
        print("붙은 자막:", add_subtitles(base, argv[2], Path(argv[3]), argv[4] if len(argv) == 5 else None))
    elif cmd == "import" and len(argv) == 3:
        print("대기열:", import_source(base, argv[2]))
    elif cmd == "link-source" and len(argv) == 4:
        print("ok" if link_source(base, argv[2], argv[3]) else "다름 또는 없음 — 지우지 않음")
    elif cmd == "archive" and len(argv) in (3, 4, 5):
        print("보관:", archive_existing(base, argv[2], *(argv[3:5])))
    elif cmd == "refresh":
        print(f"갱신 {refresh_players(base)}개")
    elif cmd == "delete" and len(argv) == 3:
        print("ok" if delete(base, argv[2]) else "not found")
    else:
        print("사용법: python -m src.vod {worker|list|refresh|rename <키> <제목>|delete <키>|subs <키> <자막파일> [언어]|import <영상경로>|link-source <키> <원본경로>|archive <키> [폴더] [이름]}")
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
