"""VOD 자막 — 자막 파일을 읽어 HLS 자막 트랙(WebVTT)으로 붙인다.

화면에 새겨 넣지(burn-in) 않고 **트랙으로** 붙인다:
  - 시청자가 끄거나 언어를 고를 수 있다 (한국어 기본 켜짐)
  - 영상을 다시 인코딩하지 않는다 — 이미 게시된 영상에도 몇 초 만에 붙는다
  - 아이폰 기본 플레이어(네이티브 HLS)와 hls.js(안드로이드·PC) 모두 마스터 재생목록의
    EXT-X-MEDIA TYPE=SUBTITLES 를 읽는다. <track> 태그만으로는 아이폰 전체화면에서 안 보인다.

입력: .smi/.sami, .srt, .vtt, .ass/.ssa, 그리고 컨테이너 안의 텍스트 자막 스트림(mkv 등).

SMI 는 직접 파싱한다 — ffmpeg 의 SAMI 읽기는 클래스(KRCC/ENCC)를 구분하지 않아
한 파일에 든 한국어·영어를 한 화면에 섞어 버린다. 옛 SMI 는 대개 CP949 라서
UTF-8 이 아니면 CP949 로 읽고, 깨진 바이트는 대체 문자로 넘긴다(파일 전체를 버리지 않음).
"""

from __future__ import annotations

import html
import math
import os
import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path

SUB_EXTS = {".smi", ".sami", ".srt", ".vtt", ".ass", ".ssa"}
# 컨테이너 안 자막 중 텍스트로 뽑을 수 있는 것 (PGS·DVD 같은 그림 자막은 제외)
TEXT_SUB_CODECS = {"subrip", "srt", "ass", "ssa", "webvtt", "mov_text", "text"}
LANG_NAMES = {"ko": "한국어", "en": "English", "ja": "日本語", "zh": "中文"}
_ISO3 = {"kor": "ko", "eng": "en", "jpn": "ja", "chi": "zh", "zho": "zh", "chn": "zh"}
_SEG_SECONDS = 30
_DEFAULT_PTS = 126000  # ffmpeg mpegts 의 기본 시작 지연 1.4초(90kHz) — 측정 실패 시 대체값


@dataclass
class Cue:
    start: int  # ms
    end: int  # ms
    text: str


def decode_text(raw: bytes) -> str:
    if raw.startswith(b"\xef\xbb\xbf"):
        return raw[3:].decode("utf-8", "replace")
    if raw[:2] in (b"\xff\xfe", b"\xfe\xff"):
        return raw.decode("utf-16", "replace")
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode("cp949", "replace")


def norm_lang(code: str | None) -> str | None:
    """'ko', 'KO-KR', 'kor', 'en', 'eng' … → 2글자. 모르면 None."""
    c = (code or "").strip().lower().replace("_", "-").split("-")[0]
    if len(c) == 3:
        c = _ISO3.get(c, "")
    if c in ("kr",):
        c = "ko"
    return c if re.fullmatch(r"[a-z]{2}", c or "") else None


def lang_from_filename(path: Path) -> str | None:
    """'제목.en.srt' → 'en'. 이름에 언어가 없으면 None."""
    parts = path.name.rsplit(".", 2)
    return norm_lang(parts[-2]) if len(parts) == 3 else None


def _clean(fragment: str) -> str:
    s = re.sub(r"(?i)<br\s*/?>", "\n", fragment)
    s = re.sub(r"<[^>]+>", "", s)
    s = html.unescape(s).replace("\xa0", " ")
    lines = [ln.strip() for ln in s.replace("\r", "").split("\n")]
    return "\n".join(ln for ln in lines if ln)


def _cues_from_events(events: list[tuple[int, str]], last_ms: int = 5000) -> list[Cue]:
    """(시작 ms, 텍스트) 사건 목록 → 큐. 다음 사건(빈 줄 포함)이 끝 시각이다."""
    events.sort(key=lambda e: e[0])
    merged: list[tuple[int, str]] = []
    for t, text in events:  # 같은 시각의 사건은 한 큐로
        if merged and merged[-1][0] == t:
            prev = merged[-1][1]
            merged[-1] = (t, "\n".join(x for x in (prev, text) if x))
        else:
            merged.append((t, text))
    cues = []
    for i, (t, text) in enumerate(merged):
        if not text:
            continue
        end = merged[i + 1][0] if i + 1 < len(merged) else t + last_ms
        if end > t:
            cues.append(Cue(t, end, text))
    return cues


def parse_sami(text: str) -> dict[str, list[Cue]]:
    """SMI → {언어: 큐}. 클래스의 언어는 STYLE 의 lang: 을 따르고, 없으면 이름(KRCC/ENCC)으로 추정."""
    class_lang: dict[str, str] = {}
    for m in re.finditer(r"\.([\w-]+)\s*\{([^}]*)\}", text):
        lm = re.search(r"lang\s*:\s*([\w-]+)", m.group(2), re.I)
        if lm and norm_lang(lm.group(1)):
            class_lang[m.group(1).lower()] = norm_lang(lm.group(1))

    def lang_of(cls: str | None) -> str:
        c = (cls or "").lower()
        if c in class_lang:
            return class_lang[c]
        for prefix, lang in (("kr", "ko"), ("ko", "ko"), ("en", "en"), ("us", "en"),
                             ("jp", "ja"), ("ja", "ja"), ("cn", "zh"), ("zh", "zh")):
            if c.startswith(prefix):
                return lang
        return "ko"

    events: dict[str, list[tuple[int, str]]] = {}
    for part in re.split(r"(?i)<sync\b", text)[1:]:
        sm = re.match(r"[^>]*?start\s*=\s*[\"']?(-?\d+)", part, re.I)
        if not sm:
            continue
        start = max(0, int(sm.group(1)))
        body = part[part.find(">") + 1:] if ">" in part else ""
        body = re.split(r"(?i)</body>", body)[0]
        ps = list(re.finditer(r"(?is)<p\b([^>]*)>(.*?)(?=<p\b|$)", body))
        chunks = [(re.search(r"(?i)class\s*=\s*[\"']?([\w-]+)", m.group(1)), m.group(2)) for m in ps] \
            or [(None, body)]
        for cm, frag in chunks:
            lang = lang_of(cm.group(1) if cm else None)
            events.setdefault(lang, []).append((start, _clean(frag)))
    return {lang: cues for lang, ev in events.items() if (cues := _cues_from_events(ev))}


_TIME_RE = re.compile(
    r"(?:(\d+):)?(\d{1,2}):(\d{2})[.,](\d{1,3})\s*-->\s*(?:(\d+):)?(\d{1,2}):(\d{2})[.,](\d{1,3})"
)


def _ms(h, m, s, frac) -> int:
    return ((int(h or 0) * 60 + int(m)) * 60 + int(s)) * 1000 + int(frac.ljust(3, "0")[:3])


def parse_srt_vtt(text: str) -> list[Cue]:
    cues = []
    for block in re.split(r"\r?\n\s*\r?\n", text.replace("﻿", "")):
        lines = block.strip().splitlines()
        for i, ln in enumerate(lines):
            m = _TIME_RE.search(ln)
            if m:
                g = m.groups()
                body = _clean("\n".join(lines[i + 1:]))
                start, end = _ms(*g[:4]), _ms(*g[4:])
                if body and end > start:
                    cues.append(Cue(start, end, body))
                break
    return sorted(cues, key=lambda c: c.start)


def load_file(path: Path, lang: str | None = None) -> dict[str, list[Cue]]:
    """자막 파일 하나 → {언어: 큐}. lang 을 주면 단일 언어 파일의 언어로 쓴다."""
    ext = path.suffix.lower()
    text = decode_text(path.read_bytes())
    if ext in (".smi", ".sami"):
        tracks = parse_sami(text)
        if lang and len(tracks) == 1:  # 단일 언어 SMI 인데 언어를 지정한 경우
            tracks = {lang: next(iter(tracks.values()))}
        return tracks
    lang = lang or lang_from_filename(path) or "ko"
    if ext in (".srt", ".vtt"):
        cues = parse_srt_vtt(text)
    elif ext in (".ass", ".ssa"):
        cues = _ffmpeg_to_cues(text, ext)
    else:
        raise ValueError(f"지원하지 않는 자막 형식: {ext}")
    return {lang: cues} if cues else {}


def _ffmpeg_to_cues(text: str, ext: str) -> list[Cue]:
    with tempfile.TemporaryDirectory() as td:
        src = Path(td) / f"in{ext}"
        src.write_text(text, encoding="utf-8")
        out = subprocess.run(
            ["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-i", str(src), "-f", "srt", "-"],
            capture_output=True, timeout=120,
        )
    if out.returncode != 0:
        raise RuntimeError(f"자막 변환 실패: {out.stderr.decode(errors='replace')[-300:]}")
    return parse_srt_vtt(out.stdout.decode("utf-8", "replace"))


def extract_embedded(src: Path, streams: list[tuple[int, str | None]]) -> dict[str, list[Cue]]:
    """컨테이너 안 텍스트 자막 스트림들 → {언어: 큐}. 같은 언어가 둘이면 앞의 것."""
    tracks: dict[str, list[Cue]] = {}
    for index, lang in streams:
        out = subprocess.run(
            ["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-i", str(src),
             "-map", f"0:{index}", "-f", "srt", "-"],
            capture_output=True, timeout=300,
        )
        if out.returncode != 0:
            continue
        cues = parse_srt_vtt(decode_text(out.stdout))
        lang = lang or "ko"
        if cues and lang not in tracks:
            tracks[lang] = cues
    return tracks


# --- HLS 자막 트랙 --------------------------------------------------------------


def _vtt_time(ms: int) -> str:
    h, rem = divmod(max(0, ms), 3_600_000)
    m, rem = divmod(rem, 60_000)
    s, frac = divmod(rem, 1000)
    return f"{h:02d}:{m:02d}:{s:02d}.{frac:03d}"


def first_pts(seg: Path) -> int:
    """영상 첫 세그먼트의 시작 PTS(90kHz). 자막 시각을 영상 시각에 맞추는 기준."""
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=start_time", "-of", "default=nw=1:nk=1", str(seg)],
            capture_output=True, text=True, timeout=30,
        )
        return round(float(out.stdout.strip()) * 90000)
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return _DEFAULT_PTS


def write_track(pub: Path, lang: str, cues: list[Cue], duration: float, pts: int) -> None:
    """pub/sub_<lang>/ 에 30초 단위 WebVTT 세그먼트 + 재생목록을 쓴다(원자적 교체)."""
    final = pub / f"sub_{lang}"
    tmp = pub / f".sub_{lang}.tmp"
    shutil.rmtree(tmp, ignore_errors=True)
    tmp.mkdir()
    header = f"WEBVTT\nX-TIMESTAMP-MAP=MPEGTS:{pts},LOCAL:00:00:00.000\n\n"
    total_ms = max(int(duration * 1000), max((c.end for c in cues), default=0))
    n = max(1, math.ceil(total_ms / (_SEG_SECONDS * 1000)))
    pl = ["#EXTM3U", "#EXT-X-VERSION:3", f"#EXT-X-TARGETDURATION:{_SEG_SECONDS}",
          "#EXT-X-MEDIA-SEQUENCE:0", "#EXT-X-PLAYLIST-TYPE:VOD"]
    for i in range(n):
        a, b = i * _SEG_SECONDS * 1000, min((i + 1) * _SEG_SECONDS * 1000, total_ms)
        # 경계에 걸친 큐는 양쪽 세그먼트에 다 넣는다(플레이어가 중복을 걸러 낸다)
        body = "".join(
            f"{_vtt_time(c.start)} --> {_vtt_time(c.end)}\n{c.text}\n\n"
            for c in cues if c.end > a and c.start < b
        )
        (tmp / f"seg_{i:05d}.vtt").write_text(header + body, encoding="utf-8")
        pl += [f"#EXTINF:{max(b - a, 1) / 1000:.3f},", f"seg_{i:05d}.vtt"]
    pl.append("#EXT-X-ENDLIST")
    (tmp / "index.m3u8").write_text("\n".join(pl) + "\n", encoding="utf-8")
    shutil.rmtree(final, ignore_errors=True)
    os.rename(tmp, final)


def order_langs(langs) -> list[str]:
    """한국어를 맨 앞(기본)으로."""
    return sorted(set(langs), key=lambda l: (l != "ko", l != "en", l))


def rewrite_master(master: Path, langs: list[str]) -> None:
    """master.m3u8 에 자막 렌디션을 넣는다. 여러 번 불러도 결과가 같다(멱등)."""
    lines = [ln for ln in master.read_text(encoding="utf-8").splitlines()
             if not ln.startswith("#EXT-X-MEDIA:TYPE=SUBTITLES")]
    lines = [re.sub(r',SUBTITLES="[^"]*"', "", ln) for ln in lines]
    langs = order_langs(langs)
    if langs:
        media = [
            f'#EXT-X-MEDIA:TYPE=SUBTITLES,GROUP-ID="subs",NAME="{LANG_NAMES.get(l, l)}",'
            f'LANGUAGE="{l}",DEFAULT={"YES" if i == 0 else "NO"},AUTOSELECT=YES,'
            f'FORCED=NO,URI="sub_{l}/index.m3u8"'
            for i, l in enumerate(langs)
        ]
        at = next((i + 1 for i, ln in enumerate(lines) if ln.startswith("#EXT-X-VERSION")), 1)
        lines[at:at] = media
        lines = [ln + ',SUBTITLES="subs"' if ln.startswith("#EXT-X-STREAM-INF") else ln for ln in lines]
    tmp = master.with_suffix(".m3u8.tmp")
    tmp.write_text("\n".join(lines) + "\n", encoding="utf-8")
    os.replace(tmp, master)


def attach(pub: Path, meta: dict, tracks: dict[str, list[Cue]]) -> list[str]:
    """게시(또는 게시 직전) 디렉터리에 자막 트랙들을 붙이고 meta['subtitles'] 를 갱신한다."""
    tracks = {l: c for l, c in tracks.items() if c}
    if not tracks:
        return []
    seg0 = pub / "v0" / "seg_00000.ts"
    pts = first_pts(seg0) if seg0.exists() else _DEFAULT_PTS
    for lang, cues in tracks.items():
        write_track(pub, lang, cues, float(meta.get("duration") or 0), pts)
    langs = order_langs(set(meta.get("subtitles") or []) | set(tracks))
    meta["subtitles"] = langs
    rewrite_master(pub / "master.m3u8", langs)
    return order_langs(tracks)
