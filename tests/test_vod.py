"""영상 VOD: 변환 계획·실제 ffmpeg 변환·게시·삭제·대시보드 API."""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import time

import pytest
from starlette.testclient import TestClient

from src import vod
from src.audit import AuditLog
from src.registry import Registry
from src.server import build_app
from tests.conftest import FakeRunner

HAS_FFMPEG = shutil.which("ffmpeg") is not None and shutil.which("ffprobe") is not None
needs_ffmpeg = pytest.mark.skipif(not HAS_FFMPEG, reason="ffmpeg 필요")


@pytest.fixture
def base(tmp_path, monkeypatch):
    b = tmp_path / "vod"
    monkeypatch.setenv("HOSUB_VOD_ROOT", str(b))
    monkeypatch.setenv("HOSUB_VOD_PUBLIC_BASE", "https://example.test/v")
    vod.ensure_dirs(b)
    return b


def _make_video(path, size="1280x720", seconds=5, audio=True):
    cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
           "-f", "lavfi", "-i", f"testsrc2=size={size}:rate=30:duration={seconds}"]
    if audio:
        cmd += ["-f", "lavfi", "-i", f"sine=frequency=440:duration={seconds}", "-c:a", "aac"]
    cmd += ["-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", str(path)]
    subprocess.run(cmd, check=True)
    old = time.time() - 120  # "복사가 끝난" 파일로 보이게
    os.utime(path, (old, old))


# --- 순수 로직 ------------------------------------------------------------------


@pytest.mark.parametrize("name,expected", [
    ("movie.mp4", "movie.mp4"),
    ("../../etc/passwd.mp4", "passwd.mp4"),
    ("C:\\Users\\a\\clip.MOV", "clip.MOV"),
    (".hidden.mkv", "hidden.mkv"),
    ("evil.sh", None),
    ("noext", None),
    ("", None),
])
def test_safe_filename(name, expected):
    assert vod.safe_filename(name) == expected


@pytest.mark.parametrize("w,h,expected", [
    (3840, 2160, ["1920x1080", "1280x720"]),
    (1920, 1080, ["1920x1080", "1280x720"]),
    (1080, 1920, ["1080x1920", "720x1280"]),  # 폰 세로 영상 — 짧은 변 기준
    (1280, 720, ["1280x720"]),
    (854, 480, ["854x480"]),
    (640, 360, ["640x360"]),
])
def test_renditions_never_upscale(w, h, expected):
    p = vod.Probe(width=w, height=h, duration=10, has_audio=True, fps=30)
    assert [f"{r['width']}x{r['height']}" for r in vod.renditions(p)] == expected


def test_ffmpeg_argv_audio_and_silent(tmp_path):
    p = vod.Probe(width=1920, height=1080, duration=10, has_audio=True, fps=30)
    argv = vod.ffmpeg_argv(tmp_path / "in.mp4", tmp_path / "out", p, vod.renditions(p))
    assert argv[argv.index("-var_stream_map") + 1] == "v:0,a:0 v:1,a:1"
    silent = vod.Probe(width=1920, height=1080, duration=10, has_audio=False, fps=30)
    argv = vod.ffmpeg_argv(tmp_path / "in.mp4", tmp_path / "out", silent, vod.renditions(silent))
    assert argv[argv.index("-var_stream_map") + 1] == "v:0 v:1"
    assert "0:a:0" not in argv


def test_player_escapes_title():
    html = vod.render_player({"title": '<script>alert(1)</script>"', "poster": True})
    assert "<script>alert(1)" not in html
    assert "&lt;script&gt;" in html
    assert "../_player/hls.min.js" in html


def test_player_has_share_preview_tags(base):
    meta = {"key": "AAAAAAAAAAAAAAAA", "title": '오로라 "헌터" <b>', "poster": True,
            "duration": 2906.4, "source": "1280x720"}
    page = vod.render_player(meta)
    url = "https://example.test/v/AAAAAAAAAAAAAAAA/"
    assert f'<meta property="og:image" content="{url}poster.jpg">' in page
    assert f'<meta property="og:url" content="{url}">' in page
    assert '<meta property="og:image:width" content="1280">' in page
    assert '<meta property="og:image:height" content="720">' in page
    assert 'og:title" content="오로라 &quot;헌터&quot; &lt;b&gt;"' in page
    assert "재생 시간 48:26" in page
    assert 'twitter:card" content="summary_large_image"' in page
    # 썸네일이 없으면 이미지 태그를 내지 않는다(깨진 미리보기 방지)
    assert "og:image" not in vod.render_player({**meta, "poster": False})


def test_refresh_players_rewrites_old_pages(base):
    key = "BBBBBBBBBBBBBBBB"
    (base / "public" / key).mkdir()
    (base / "public" / key / "index.html").write_text("old")
    vod.write_meta(base, key, {"key": key, "title": "t", "poster": True, "duration": 5, "source": "640x360"})
    assert vod.refresh_players(base) == 1
    assert "og:image" in (base / "public" / key / "index.html").read_text()
    assert vod.refresh_players(base) == 0  # 이미 최신이면 건드리지 않는다


def test_ready_files_skips_partial_and_fresh(base):
    inbox = base / "inbox"
    (inbox / ".up-1-a.mp4.part").write_bytes(b"x")
    (inbox / "b.mp4.part").write_bytes(b"x")
    fresh = inbox / "fresh.mp4"
    fresh.write_bytes(b"x")
    old = inbox / "old.mp4"
    old.write_bytes(b"x")
    t = time.time() - 120
    os.utime(old, (t, t))
    assert vod.ready_files(base) == [old]


def test_recover_requeues_interrupted(base):
    (base / "work" / "clip.mp4").write_bytes(b"x")
    (base / "work" / "abc.out").mkdir()
    (base / "work" / "status.json").write_text("{}")
    vod.recover(base)
    assert (base / "inbox" / "clip.mp4").exists()
    assert list((base / "work").iterdir()) == []


def test_invalid_keys_rejected(base):
    assert vod.delete(base, "../meta") is False
    assert vod.rename(base, "../../x", "t") is None


# --- 실제 변환 ------------------------------------------------------------------


@needs_ffmpeg
def test_transcode_publish_rename_delete(base):
    _make_video(base / "inbox" / "가족 영상.mp4", size="1920x1080", seconds=6)
    vod.worker(base, once=True)

    lib = vod.list_library(base)
    assert len(lib["videos"]) == 1 and not lib["queue"] and not lib["failed"]
    v = lib["videos"][0]
    key = v["key"]
    assert vod.valid_key(key)
    assert v["title"] == "가족 영상"
    assert v["url"] == f"https://example.test/v/{key}/"
    assert v["renditions"] == ["1920x1080", "1280x720"]
    assert 5 < v["duration"] < 7

    pub = base / "public" / key
    master = (pub / "master.m3u8").read_text()
    assert "v0/index.m3u8" in master and "v1/index.m3u8" in master
    assert "RESOLUTION=1920x1080" in master
    assert list((pub / "v0").glob("seg_*.ts")) and list((pub / "v1").glob("seg_*.ts"))
    assert "#EXT-X-ENDLIST" in (pub / "v0" / "index.m3u8").read_text()
    assert (pub / "poster.jpg").stat().st_size > 0
    assert (base / "public" / "_player" / "hls.min.js").exists()
    # 메타·원본은 공개 디렉터리 밖에 있다
    assert not (pub / "meta.json").exists()
    assert (base / "originals" / f"{key}.mp4").exists()
    assert list((base / "inbox").iterdir()) == [] and list((base / "work").iterdir()) == []

    assert vod.rename(base, key, "<b>새 제목</b>")["title"] == "<b>새 제목</b>"
    assert "&lt;b&gt;새 제목" in (pub / "index.html").read_text()

    assert vod.delete(base, key)
    assert not pub.exists() and vod.list_library(base)["videos"] == []
    assert not list((base / "originals").iterdir())


@needs_ffmpeg
def test_transcode_small_silent_video(base):
    _make_video(base / "inbox" / "silent.mov", size="640x360", seconds=3, audio=False)
    vod.worker(base, once=True)
    (v,) = vod.list_library(base)["videos"]
    assert v["renditions"] == ["640x360"]


@needs_ffmpeg
def test_broken_file_goes_to_failed_and_can_retry(base):
    bad = base / "inbox" / "broken.mp4"
    bad.write_bytes(b"not a video at all")
    t = time.time() - 120
    os.utime(bad, (t, t))
    vod.worker(base, once=True)
    lib = vod.list_library(base)
    assert lib["videos"] == [] and len(lib["failed"]) == 1
    assert lib["failed"][0]["name"] == "broken.mp4" and lib["failed"][0]["log_tail"]
    assert list((base / "work").iterdir()) == []
    assert vod.retry_failed(base, "broken.mp4")
    assert (base / "inbox" / "broken.mp4").exists()
    assert not (base / "failed" / "broken.mp4.log").exists()


# --- 대시보드 API ----------------------------------------------------------------


@pytest.fixture
def client(base):
    app = build_app(
        registry=Registry.from_dict({}),
        runner=FakeRunner(),
        audit=AuditLog(tempfile.mktemp(suffix=".db")),
        mcp_token="t" * 40,
        dash_password="pw-secret",
        session_secret="session-secret-abcdefgh",
    )
    with TestClient(app) as c:
        yield c


def _login(c):
    assert c.post("/login", data={"password": "pw-secret"}, follow_redirects=False).status_code == 302


def test_vod_api_requires_login(client):
    assert client.get("/api/vod").status_code == 401
    r = client.post("/api/vod/upload?name=a.mp4", content=b"x")
    assert r.status_code == 401
    assert client.delete("/api/vod/AAAAAAAAAAAAAAAA").status_code == 401


def test_vod_upload_lands_in_inbox(client, base):
    _login(client)
    r = client.post("/api/vod/upload?name=../../x/clip.mp4", content=b"data" * 1000)
    assert r.status_code == 200 and r.json()["name"] == "clip.mp4"
    r2 = client.post("/api/vod/upload?name=clip.mp4", content=b"other")
    assert r2.json()["name"] == "clip (2).mp4"  # 덮어쓰지 않는다
    assert (base / "inbox" / "clip.mp4").read_bytes() == b"data" * 1000
    assert not [f for f in (base / "inbox").iterdir() if f.name.endswith(".part")]
    lib = client.get("/api/vod").json()
    assert lib["ok"] and {q["name"] for q in lib["queue"]} == {"clip.mp4", "clip (2).mp4"}


def test_vod_upload_rejects_non_video_and_empty(client, base):
    _login(client)
    assert client.post("/api/vod/upload?name=run.sh", content=b"x").status_code == 400
    assert client.post("/api/vod/upload?name=a.mp4", content=b"").status_code == 400
    assert list((base / "inbox").iterdir()) == []


def test_vod_upload_size_cap(client, base, monkeypatch):
    _login(client)
    r = client.post("/api/vod/upload?name=a.mp4", content=b"x",
                    headers={"Content-Length": str(10**15)})
    assert r.status_code in (400, 413)
    assert list((base / "inbox").iterdir()) == []


@needs_ffmpeg
def test_vod_api_rename_delete(client, base):
    _make_video(base / "inbox" / "a.mp4", size="640x360", seconds=2)
    vod.worker(base, once=True)
    _login(client)
    (v,) = client.get("/api/vod").json()["videos"]
    r = client.post(f"/api/vod/{v['key']}/title", json={"title": "제목"})
    assert r.json() == {"ok": True, "title": "제목"}
    assert client.delete(f"/api/vod/{v['key']}").json()["ok"]
    assert client.get("/api/vod").json()["videos"] == []
    assert client.delete(f"/api/vod/{v['key']}").status_code == 404
