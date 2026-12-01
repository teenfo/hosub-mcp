"""VOD 자막(트랙) · 원본 보관 검증."""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from src import vod, vod_subs
from src.audit import AuditLog
from src.registry import Registry
from src.server import build_app
from tests.conftest import FakeRunner

HAS_FFMPEG = shutil.which("ffmpeg") is not None and shutil.which("ffprobe") is not None
needs_ffmpeg = pytest.mark.skipif(not HAS_FFMPEG, reason="ffmpeg 필요")

# 실제 파일(누가 전기자동차를 죽였나.smi)과 같은 구조: STYLE 에 언어, KRCC1/ENCC 가 섞임
SAMI = """<SAMI>
<HEAD>
<STYLE TYPE="text/css">
<!--
.KRCC1 { Name:한국어; lang:ko-KR; SAMIType:CC; }
.KRCC2 { Name:한국어; lang:ko-KR; SAMIType:CC; }
.ENCC { Name:영어; lang:en-US; SAMIType:CC; }
-->
</STYLE>
</HEAD>
<BODY>
<SYNC Start=1000><P Class=KRCC1>
HOLLYWOOD FOREVER<br>
묘지
<SYNC Start=1200><P Class=ENCC>Hollywood Forever<br>Cemetery
<SYNC Start=2500><P Class=KRCC1>&nbsp;
<SYNC Start=2600><P Class=ENCC>&nbsp;
<SYNC Start=4000><P Class=KRCC1>누가 전기자동차를 <font color=yellow>죽였는가?</font>
<SYNC Start=6000><P Class=KRCC1>&nbsp;
</BODY>
</SAMI>
"""


def test_parse_sami_splits_languages_cp949():
    raw = SAMI.encode("cp949") + b"\xff\xfe broken"  # 실제 파일처럼 중간에 깨진 바이트
    tracks = vod_subs.parse_sami(vod_subs.decode_text(raw))
    assert set(tracks) == {"ko", "en"}
    ko = tracks["ko"]
    assert [(c.start, c.end) for c in ko] == [(1000, 2500), (4000, 6000)]
    assert ko[0].text == "HOLLYWOOD FOREVER\n묘지"
    assert ko[1].text == "누가 전기자동차를 죽였는가?"  # 태그 제거
    assert [(c.start, c.end, c.text) for c in tracks["en"]] == [(1200, 2600, "Hollywood Forever\nCemetery")]


def test_parse_sami_without_style_guesses_by_class_name():
    text = "<SYNC Start=0><P Class=KRCC>안녕\n<SYNC Start=500><P Class=ENUSCC>hi\n<SYNC Start=900><P Class=KRCC>&nbsp;"
    tracks = vod_subs.parse_sami(text)
    assert tracks["ko"][0].text == "안녕" and tracks["ko"][0].end == 900
    assert tracks["en"][0].text == "hi"


def test_parse_srt_and_vtt():
    srt = "1\n00:00:01,000 --> 00:00:02,500\n첫 줄<i>강조</i>\n둘째 줄\n\n2\n00:01:00,000 --> 00:01:01,000\nB\n"
    cues = vod_subs.parse_srt_vtt(srt)
    assert [(c.start, c.end) for c in cues] == [(1000, 2500), (60000, 61000)]
    assert cues[0].text == "첫 줄강조\n둘째 줄"
    vtt = "WEBVTT\n\n00:01.000 --> 00:02.000\nshort form\n"
    assert vod_subs.parse_srt_vtt(vtt)[0].start == 1000


@pytest.mark.parametrize("name,lang", [
    ("제목.en.srt", "en"), ("제목.kor.smi", "ko"), ("제목.srt", None), ("a.b.c.srt", None),
])
def test_lang_from_filename(name, lang):
    assert vod_subs.lang_from_filename(Path(name)) == lang


def test_rewrite_master_is_idempotent(tmp_path):
    m = tmp_path / "master.m3u8"
    orig = ('#EXTM3U\n#EXT-X-VERSION:6\n#EXT-X-STREAM-INF:BANDWIDTH=1,RESOLUTION=1280x720,CODECS="avc1"\n'
            "v0/index.m3u8\n")
    m.write_text(orig)
    vod_subs.rewrite_master(m, ["en", "ko"])
    once = m.read_text()
    vod_subs.rewrite_master(m, ["en", "ko"])
    assert m.read_text() == once
    lines = once.splitlines()
    assert lines[2].startswith('#EXT-X-MEDIA:TYPE=SUBTITLES,GROUP-ID="subs",NAME="한국어",LANGUAGE="ko",DEFAULT=YES')
    assert 'LANGUAGE="en",DEFAULT=NO' in lines[3]
    assert lines[4].endswith(',SUBTITLES="subs"') and lines[4].count("SUBTITLES") == 1
    vod_subs.rewrite_master(m, [])  # 자막 전부 빼면 원래대로
    assert m.read_text() == orig


def test_write_track_segments(tmp_path):
    cues = [vod_subs.Cue(1000, 2000, "a"), vod_subs.Cue(29_000, 31_000, "경계"), vod_subs.Cue(65_000, 66_000, "c")]
    vod_subs.write_track(tmp_path, "ko", cues, 70.0, 126000)
    d = tmp_path / "sub_ko"
    pl = (d / "index.m3u8").read_text()
    assert pl.count("#EXTINF") == 3 and "#EXT-X-ENDLIST" in pl
    s0, s1 = (d / "seg_00000.vtt").read_text(), (d / "seg_00001.vtt").read_text()
    assert s0.startswith("WEBVTT\nX-TIMESTAMP-MAP=MPEGTS:126000,LOCAL:00:00:00.000")
    assert "00:00:01.000 --> 00:00:02.000\na" in s0
    assert "경계" in s0 and "경계" in s1  # 경계에 걸친 큐는 양쪽에
    assert "c" in (d / "seg_00002.vtt").read_text()


# --- 실제 변환과 함께 -------------------------------------------------------------


@pytest.fixture
def base(tmp_path, monkeypatch):
    b = tmp_path / "vod"
    monkeypatch.setenv("HOSUB_VOD_ROOT", str(b))
    monkeypatch.setenv("HOSUB_VOD_PUBLIC_BASE", "https://example.test/v")
    monkeypatch.delenv("HOSUB_VOD_ARCHIVE", raising=False)
    vod.ensure_dirs(b)
    return b


def _make_video(path, seconds=6, with_sub=False):
    cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
           "-f", "lavfi", "-i", f"testsrc2=size=640x360:rate=30:duration={seconds}",
           "-f", "lavfi", "-i", f"sine=duration={seconds}"]
    if with_sub:
        srt = Path(path).with_suffix(".in.srt")
        srt.write_text("1\n00:00:01,000 --> 00:00:03,000\n안쪽 자막\n", encoding="utf-8")
        cmd += ["-i", str(srt), "-map", "0:v", "-map", "1:a", "-map", "2:s", "-c:s", "mov_text",
                "-metadata:s:s:0", "language=kor"]
    cmd += ["-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-c:a", "aac", str(path)]
    subprocess.run(cmd, check=True)
    if with_sub:
        srt.unlink()
    old = time.time() - 120
    os.utime(path, (old, old))


@needs_ffmpeg
def test_sidecar_smi_becomes_tracks_and_archived(base, tmp_path, monkeypatch):
    archive = tmp_path / "hdd" / "10_재생목록 원본"
    (tmp_path / "hdd").mkdir()
    monkeypatch.setenv("HOSUB_VOD_ARCHIVE", str(archive))
    (base / "inbox" / "다큐.smi").write_bytes(SAMI.encode("cp949"))
    _make_video(base / "inbox" / "다큐.mp4")
    vod.worker(base, once=True)

    (v,) = vod.list_library(base)["videos"]
    assert v["subtitles"] == ["ko", "en"]
    pub = base / "public" / v["key"]
    master = (pub / "master.m3u8").read_text()
    assert 'URI="sub_ko/index.m3u8"' in master and 'SUBTITLES="subs"' in master
    seg = (pub / "sub_ko" / "seg_00000.vtt").read_text()
    assert "묘지" in seg and "X-TIMESTAMP-MAP=MPEGTS:" in seg
    # 원본은 보관소에 '제목.확장자', 자막은 같은 이름 — 서버에는 남지 않는다
    assert sorted(p.name for p in archive.iterdir()) == ["다큐.mp4", "다큐.smi"]
    assert v["archived_path"] == str(archive / "다큐.mp4")
    assert list((base / "originals").iterdir()) == [] and list((base / "inbox").iterdir()) == []
    assert "subtitleTrack" in (pub / "index.html").read_text()


@needs_ffmpeg
def test_embedded_subtitle_stream_extracted(base):
    _make_video(base / "inbox" / "mkv식.mp4", with_sub=True)
    vod.worker(base, once=True)
    (v,) = vod.list_library(base)["videos"]
    assert v["subtitles"] == ["ko"]
    assert "안쪽 자막" in (base / "public" / v["key"] / "sub_ko" / "seg_00000.vtt").read_text()


@needs_ffmpeg
def test_import_from_hdd_keeps_single_original(base, tmp_path):
    hdd = tmp_path / "hdd" / "03_영화·드라마" / "오로라"
    hdd.mkdir(parents=True)
    _make_video(hdd / "오로라.mp4", seconds=3)
    (hdd / "오로라.en.srt").write_text("1\n00:00:00,500 --> 00:00:01,500\nAurora\n", encoding="utf-8")
    vod.import_source(base, str(hdd / "오로라.mp4"))
    vod.worker(base, once=True)
    (v,) = vod.list_library(base)["videos"]
    assert v["source_path"] == str(hdd / "오로라.mp4")
    assert v["subtitles"] == ["en"]
    # 하드 원본은 그대로, 서버 사본·표시 파일은 없음
    assert (hdd / "오로라.mp4").exists() and (hdd / "오로라.en.srt").exists()
    assert list((base / "originals").iterdir()) == []
    assert [p.name for p in (base / "inbox").iterdir()] == []


@needs_ffmpeg
def test_add_subtitles_later_and_link_source(base, tmp_path):
    _make_video(base / "inbox" / "a.mp4", seconds=3)
    vod.worker(base, once=True)
    (v,) = vod.list_library(base)["videos"]
    key = v["key"]
    smi = tmp_path / "a.smi"
    smi.write_bytes(SAMI.encode("cp949"))
    assert vod.add_subtitles(base, key, smi) == ["ko", "en"]
    assert vod.add_subtitles(base, key, smi) == ["ko", "en"]  # 다시 붙여도 중복 렌디션 없음
    master = (base / "public" / key / "master.m3u8").read_text()
    assert master.count("TYPE=SUBTITLES") == 2

    # 서버 원본 ↔ 하드 원본: 내용이 같을 때만 서버 사본을 지운다
    other = tmp_path / "different.mp4"
    other.write_bytes(b"x")
    assert vod.link_source(base, key, str(other)) is False
    assert list((base / "originals").glob(f"{key}.*"))
    same = tmp_path / "same.mp4"
    shutil.copy(next((base / "originals").glob(f"{key}.*")), same)
    assert vod.link_source(base, key, str(same)) is True
    assert not list((base / "originals").glob(f"{key}.*"))
    assert vod.read_meta(base, key)["source_path"] == str(same)


@needs_ffmpeg
def test_archive_existing_moves_original(base, tmp_path):
    _make_video(base / "inbox" / "b.mp4", seconds=2)
    vod.worker(base, once=True)
    (v,) = vod.list_library(base)["videos"]
    dest_dir = tmp_path / "hdd" / "05_JW" / "연설"
    (tmp_path / "hdd" / "05_JW").mkdir(parents=True)
    dest = vod.archive_existing(base, v["key"], str(dest_dir), "공개 강연 (100)")
    assert dest == dest_dir / "공개 강연 (100).mp4" and dest.exists()
    assert not list((base / "originals").iterdir())
    # 같은 이름이 있으면 ' (2)'
    _make_video(base / "inbox" / "c.mp4", seconds=2)
    vod.worker(base, once=True)
    key2 = next(x["key"] for x in vod.list_library(base)["videos"] if x["key"] != v["key"])
    assert vod.archive_existing(base, key2, str(dest_dir), "공개 강연 (100)").name == "공개 강연 (100) (2).mp4"


def test_archive_unavailable_falls_back(base, monkeypatch):
    monkeypatch.setenv("HOSUB_VOD_ARCHIVE", "/nonexistent-disk/10_재생목록 원본")
    assert vod.archive_available(vod.archive_root()) is False


# --- 대시보드 ----------------------------------------------------------------


@pytest.fixture
def client(base):
    app = build_app(
        registry=Registry.from_dict({}), runner=FakeRunner(),
        audit=AuditLog(tempfile.mktemp(suffix=".db")), mcp_token="t" * 40,
        dash_password="pw-secret", session_secret="session-secret-abcdefgh",
    )
    with TestClient(app) as c:
        assert c.post("/login", data={"password": "pw-secret"}, follow_redirects=False).status_code == 302
        yield c


@needs_ffmpeg
def test_dashboard_subtitles_endpoint(client, base):
    _make_video(base / "inbox" / "d.mp4", seconds=3)
    vod.worker(base, once=True)
    (v,) = client.get("/api/vod").json()["videos"]
    r = client.post(f"/api/vod/{v['key']}/subtitles?name=d.smi", content=SAMI.encode("cp949"))
    assert r.json() == {"ok": True, "languages": ["ko", "en"]}
    assert client.get("/api/vod").json()["videos"][0]["subtitles"] == ["ko", "en"]
    assert client.post(f"/api/vod/{v['key']}/subtitles?name=x.mp4", content=b"x").status_code == 400
    assert client.post("/api/vod/AAAAAAAAAAAAAAAA/subtitles?name=x.srt", content=b"x").status_code == 404
    assert not [f for f in (base / "work").iterdir() if f.name.startswith(".sub-")]


def test_dashboard_upload_accepts_subtitle_sidecar(client, base):
    r = client.post("/api/vod/upload?name=영화.smi", content=SAMI.encode("cp949"))
    assert r.json()["ok"] and (base / "inbox" / "영화.smi").exists()
    # 자막 파일만으로는 변환 대기열에 뜨지 않는다(짝 영상을 기다림)
    assert client.get("/api/vod").json()["queue"] == []
