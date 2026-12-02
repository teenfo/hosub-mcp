"""외장 디스크 감시: 판정 규칙(2026-12-02 실제 장애 포함) · since 유지 · 대시보드/MCP 노출."""

from __future__ import annotations

import json
import tempfile

import pytest
from starlette.testclient import TestClient

from src import storage_health as sh
from src.audit import AuditLog
from src.registry import Registry
from src.server import build_app, build_context, build_mcp
from tests.conftest import FakeRunner

FSTAB = """# comment
UUID=0f628239-cfd6-4e01-a510-fbc09f9c977d /data ext4 defaults,nofail 0 2
UUID=48D4E5D8D4E5C870 /mnt/hdd ntfs-3g rw,noatime,nofail,uid=1000 0 0
"""
OK_MOUNTS = """/dev/sdb1 /data ext4 rw,relatime 0 0
/dev/sdd2 /mnt/hdd fuseblk rw,noatime,user_id=0 0 0
"""
# 실제 장애: 커널이 디스크를 sdb 로 다시 잡았는데 /data 는 사라진 sda1 을 ro 로 붙잡고 있음
INCIDENT_MOUNTS = """/dev/sda1 /data ext4 ro,relatime 0 0
/dev/sdd2 /mnt/hdd fuseblk rw,noatime,user_id=0 0 0
"""


@pytest.fixture
def uuids(tmp_path):
    """가짜 /dev/disk/by-uuid — 링크가 가리키는 장치 파일도 만든다."""
    dev = tmp_path / "dev"
    dev.mkdir()
    by = tmp_path / "by-uuid"
    by.mkdir()
    devices = {}

    def plug(uuid, name):
        target = dev / name
        target.touch()
        (by / uuid).symlink_to(target)
        devices[f"/dev/{name}"] = str(target)

    plug("0f628239-cfd6-4e01-a510-fbc09f9c977d", "sdb1")
    plug("48D4E5D8D4E5C870", "sdd2")
    return by, devices


def _check(target, mounts_text, uuids, *, probe=lambda p: None, present=("/dev/sdb1", "/dev/sdd2")):
    by, devices = uuids
    mounts = sh.parse_table(mounts_text)
    # /proc/mounts 의 /dev/sdX 를 가짜 dev 경로로 바꿔 realpath 비교가 되게 한다
    mounts = {k: (devices.get(v[0], v[0]), v[1], v[2]) for k, v in mounts.items()}
    present_real = {devices.get(p, p) for p in present}
    return sh.check_mount(target, mounts, sh.parse_table(FSTAB), by_uuid=str(by),
                          dev_exists=lambda p: p in present_real, probe=probe)


def test_healthy(uuids):
    for t in ("/data", "/mnt/hdd"):
        r = _check(t, OK_MOUNTS, uuids)
        assert r["ok"] and r["problem"] is None


def test_incident_2026_12_02_is_stale_with_new_device(uuids):
    r = _check("/data", INCIDENT_MOUNTS, uuids)
    assert not r["ok"] and r["problem"] == "stale"
    assert "다시 인식" in r["detail"] and r["expected_device"].endswith("sdb1")
    assert "영상" in r["impact"]
    assert _check("/mnt/hdd", INCIDENT_MOUNTS, uuids)["ok"]


def test_stale_even_if_old_node_still_exists(uuids):
    # 장치 노드가 남아 있어도 UUID 가 가리키는 장치와 다르면 stale
    r = _check("/data", INCIDENT_MOUNTS, uuids, present=("/dev/sda1", "/dev/sdb1", "/dev/sdd2"))
    assert r["problem"] == "stale"


def test_read_only(uuids):
    r = _check("/data", OK_MOUNTS.replace("ext4 rw,", "ext4 ro,"), uuids)
    assert r["problem"] == "read_only"


def test_not_mounted_vs_absent(uuids, tmp_path):
    r = _check("/data", "/dev/sdd2 /mnt/hdd fuseblk rw 0 0\n", uuids)
    assert r["problem"] == "not_mounted"
    by, _ = uuids
    (by / "0f628239-cfd6-4e01-a510-fbc09f9c977d").unlink()
    r = _check("/data", "/dev/sdd2 /mnt/hdd fuseblk rw 0 0\n", uuids)
    assert r["problem"] == "disk_absent"


@pytest.mark.parametrize("probe_result", ["io_error", "hung"])
def test_probe_failures(uuids, probe_result):
    r = _check("/data", OK_MOUNTS, uuids, probe=lambda p: probe_result)
    assert r["problem"] == probe_result and r["message"]


def test_real_probe(tmp_path):
    assert sh._probe(str(tmp_path)) is None
    assert sh._probe(str(tmp_path / "missing")) == "io_error"


def test_unescape_octal_keeps_korean():
    t = sh.parse_table("/dev/sdc1 /mnt/내\\040하드 ext4 rw 0 0\n")
    assert "/mnt/내 하드" in t


def test_state_keeps_since_and_records_incident(tmp_path, monkeypatch):
    monkeypatch.setenv("HOSUB_STORAGE_STATE", str(tmp_path / "s.json"))
    bad = [{"path": "/data", "ok": False, "problem": "stale", "message": "x"}]
    good = [{"path": "/data", "ok": True, "problem": None}]
    sh.update_state(good, now="T0")
    s1 = sh.update_state(bad, now="T1")
    assert s1["mounts"]["/data"]["since"] == "T1"
    s2 = sh.update_state(bad, now="T2")
    assert s2["mounts"]["/data"]["since"] == "T1"  # 계속되는 장애는 처음 시각 유지
    s3 = sh.update_state(good, now="T3")
    assert s3["mounts"]["/data"]["since"] is None
    assert s3["mounts"]["/data"]["last_incident"] == {"problem": "stale", "from": "T1", "to": "T3"}
    s4 = sh.update_state(good, now="T4")
    assert s4["mounts"]["/data"]["last_incident"]["to"] == "T3"  # 다음 장애 전까지 유지


def test_main_always_exits_zero(monkeypatch, tmp_path):
    monkeypatch.setenv("HOSUB_STORAGE_STATE", str(tmp_path / "s.json"))
    monkeypatch.setattr(sh, "check_all", lambda: [{"path": "/data", "ok": False, "problem": "stale", "message": "m"}])
    assert sh.main() == 0
    assert json.loads((tmp_path / "s.json").read_text())["mounts"]["/data"]["problem"] == "stale"


def _fake_summary(monkeypatch, tmp_path, ok):
    monkeypatch.setenv("HOSUB_STORAGE_STATE", str(tmp_path / "s.json"))
    r = {"path": "/data", "label": "데이터 디스크", "impact": "영상", "ok": ok,
         "problem": None if ok else "stale", "message": None if ok else "끊김", "detail": None}
    monkeypatch.setattr(sh, "check_all", lambda: [dict(r)])
    sh.update_state([dict(r)], now="2026-12-02T09:19:00+09:00")


def test_summary_merges_since(monkeypatch, tmp_path):
    _fake_summary(monkeypatch, tmp_path, ok=False)
    s = sh.summary()
    assert s["ok"] is False and s["mounts"][0]["since"] == "2026-12-02T09:19:00+09:00"
    assert s["monitor_last_run"] == "2026-12-02T09:19:00+09:00"


async def test_mcp_system_status_includes_storage(monkeypatch, tmp_path):
    _fake_summary(monkeypatch, tmp_path, ok=False)
    ctx = build_context(Registry.from_dict({}), FakeRunner(), AuditLog(tempfile.mktemp(suffix=".db")))
    res = await build_mcp(ctx).call_tool("get_system_status", {})
    data = json.loads(res[0].text) if isinstance(res, list) else json.loads(res[0][0].text)
    assert data["storage"]["ok"] is False and data["storage"]["mounts"][0]["problem"] == "stale"


def test_dashboard_storage_api(monkeypatch, tmp_path):
    _fake_summary(monkeypatch, tmp_path, ok=True)
    app = build_app(registry=Registry.from_dict({}), runner=FakeRunner(),
                    audit=AuditLog(tempfile.mktemp(suffix=".db")), mcp_token="t" * 40,
                    dash_password="pw-secret", session_secret="session-secret-abcdefgh")
    with TestClient(app) as c:
        assert c.get("/api/storage").status_code == 401
        c.post("/login", data={"password": "pw-secret"}, follow_redirects=False)
        body = c.get("/api/storage").json()
        assert body["ok"] is True and body["mounts"][0]["path"] == "/data"
