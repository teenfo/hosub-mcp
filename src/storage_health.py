"""외장 디스크 감시 — /data·/mnt/hdd 가 살아 있는지 1분마다 확인한다.

2026-12-02 09:18 에 /data(Samsung T5 EVO, USB)가 2초 끊겼다 다시 잡혔다. 커널은 디스크를
새 이름(sda → sdb)으로 다시 인식했지만 /data 는 사라진 sda1 을 붙잡은 채 읽기 전용으로
잠겼고, 영상·LLM 게이트웨이·앨범이 **10시간 동안 아무도 모르게** 멈춰 있었다.

판정 (위에서부터 먼저 걸리는 것 하나):
  disk_absent  마운트도 없고 fstab 의 UUID 디스크도 안 보임 → 디스크가 빠짐
  not_mounted  디스크는 보이는데 마운트가 안 됨
  stale        마운트가 사라진 장치(/dev/sda1 없음)나 지금의 UUID 장치와 다른 장치를 가리킴
               → 이번 장애. 다시 인식된 장치를 함께 알려 준다
  read_only    fstab 은 rw 인데 ro 로 걸려 있음(커널이 I/O 오류 뒤 잠근 경우)
  io_error     마운트 지점을 읽을 때 입출력 오류
  hung         5초 안에 응답 없음

`python -m src.storage_health` 를 systemd 타이머(hosub-storage-check.timer)가 1분마다
부르고, 결과를 런스테이트(data/storage-health.json — 감시 대상이 아닌 시스템 디스크)에
남긴다. 문제가 처음 보인 시각(since)과 마지막 장애 기록이 여기서 나온다. 대시보드는 이
파일과 실시간 점검을 합쳐 모든 페이지 맨 위에 경고를 띄운다.
"""

from __future__ import annotations

import json
import os
import re
import sys
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

KST = timezone(timedelta(hours=9))

PROC_MOUNTS = "/proc/self/mounts"
FSTAB = "/etc/fstab"
BY_UUID = "/dev/disk/by-uuid"
_PROBE_SECONDS = 5.0

# 무엇이 멈추는지 — 경고에 같이 보여 준다
IMPACT = {
    "/data": "영상 재생·변환, LLM 게이트웨이, Roxlogy 앨범, 서버 데이터 미러",
    "/mnt/hdd": "외장하드 공유(SMB), 일일 백업, 영상 원본 보관",
}
LABEL = {"/data": "데이터 디스크", "/mnt/hdd": "외장하드"}
PROBLEM_TEXT = {
    "disk_absent": "디스크가 연결돼 있지 않습니다",
    "not_mounted": "디스크는 연결돼 있지만 마운트되지 않았습니다",
    "stale": "디스크 연결이 끊겼습니다 — 마운트가 사라진 장치를 가리킵니다",
    "read_only": "읽기 전용으로 잠겼습니다 (입출력 오류 뒤 커널이 보호 모드로 전환)",
    "io_error": "읽을 때 입출력 오류가 납니다",
    "hung": "디스크가 응답하지 않습니다",
}


def _now() -> str:
    return datetime.now(KST).isoformat(timespec="seconds")


def targets() -> list[str]:
    raw = os.environ.get("HOSUB_STORAGE_MOUNTS", "/data,/mnt/hdd")
    return [t.strip().rstrip("/") or "/" for t in raw.split(",") if t.strip()]


def state_path() -> Path:
    return Path(os.environ.get("HOSUB_STORAGE_STATE", "data/storage-health.json"))


def _unescape(s: str) -> str:
    # /proc/mounts·fstab 은 공백을 \040 등 8진수로 적는다(한글은 그대로 둔다)
    return re.sub(r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), s)


def parse_table(text: str) -> dict[str, tuple[str, str, str]]:
    """mounts/fstab 공통: {마운트 지점: (장치, 파일시스템, 옵션)}. 나중 줄이 이긴다."""
    out = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split()
        if len(parts) < 4:
            continue
        out[_unescape(parts[1]).rstrip("/") or "/"] = (_unescape(parts[0]), parts[2], parts[3])
    return out


def resolve_spec(spec: str, by_uuid: str = BY_UUID) -> str | None:
    """fstab 장치 표기 → 지금 실제 장치(/dev/sdb1). 디스크가 없으면 None."""
    if spec.startswith("UUID="):
        p = os.path.join(by_uuid, spec[5:])
    elif spec.startswith("/dev/"):
        p = spec
    else:
        return None
    return os.path.realpath(p) if os.path.exists(p) else None


def _probe(path: str, timeout: float = _PROBE_SECONDS) -> str | None:
    """마운트 지점을 실제로 읽어 본다. 죽은 디스크는 멈출 수 있어 별도 스레드 + 시간 제한."""
    result: list[str | None] = []

    def run():
        try:
            with os.scandir(path) as it:
                for _ in it:
                    break
            result.append(None)
        except PermissionError:
            result.append(None)  # 권한 없음 = 디스크는 살아 있다(외장하드는 choho 전용)
        except OSError:
            result.append("io_error")

    t = threading.Thread(target=run, daemon=True)
    t.start()
    t.join(timeout)
    return result[0] if result else "hung"


def check_mount(target: str, mounts: dict, fstab: dict, *, by_uuid: str = BY_UUID,
                dev_exists=os.path.exists, probe=_probe) -> dict:
    fs = fstab.get(target)
    expected = resolve_spec(fs[0], by_uuid) if fs else None
    m = mounts.get(target)
    res = {"path": target, "label": LABEL.get(target, target), "impact": IMPACT.get(target, ""),
           "ok": True, "problem": None, "detail": None,
           "device": m[0] if m else None, "expected_device": expected}
    problem = detail = None
    if m is None:
        problem = "not_mounted" if expected else "disk_absent"
    else:
        src, _, opts = m
        if src.startswith("/dev/") and not dev_exists(src):
            problem = "stale"
        elif expected and src.startswith("/dev/") and os.path.realpath(src) != expected:
            problem = "stale"
        elif "ro" in opts.split(",") and fs and "ro" not in fs[2].split(","):
            problem = "read_only"
        else:
            problem = probe(target)
        if problem == "stale":
            detail = (f"{src} 은 사라졌고 디스크는 {expected} 로 다시 인식됐습니다 — 다시 마운트가 필요합니다"
                      if expected else f"{src} 장치가 사라졌습니다 — 디스크 연결을 확인하세요")
    if problem:
        res.update(ok=False, problem=problem, message=PROBLEM_TEXT[problem], detail=detail)
    return res


def _read(path: str) -> str:
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.read()
    except OSError:
        return ""


def check_all() -> list[dict]:
    mounts = parse_table(_read(PROC_MOUNTS))
    fstab = parse_table(_read(FSTAB))
    return [check_mount(t, mounts, fstab) for t in targets() if t in fstab or t in mounts]


def _load_state() -> dict:
    try:
        return json.loads(state_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def update_state(results: list[dict], now: str | None = None) -> dict:
    """since(문제가 처음 보인 시각)·마지막 장애 기록을 유지해 저장한다. 바뀐 것만 로그."""
    now = now or _now()
    prev = _load_state().get("mounts", {})
    mounts = {}
    events = []
    for r in results:
        p = prev.get(r["path"], {})
        rec = {"ok": r["ok"], "problem": r["problem"], "last_check": now,
               "last_incident": p.get("last_incident")}
        if r["ok"]:
            rec["since"] = None
            if not p.get("ok", True) and p.get("since"):
                rec["last_incident"] = {"problem": p.get("problem"), "from": p["since"], "to": now}
                events.append(f"복구됨: {r['path']} ({p.get('problem')}, {p['since']} ~ {now})")
        else:
            rec["since"] = p.get("since") if not p.get("ok", True) else now
            if p.get("ok", True) or p.get("problem") != r["problem"]:
                events.append(f"장애: {r['path']} {r['problem']} — {r.get('message')} {r.get('detail') or ''}")
        mounts[r["path"]] = rec
    state = {"checked_at": now, "mounts": mounts}
    sp = state_path()
    try:
        sp.parent.mkdir(parents=True, exist_ok=True)
        tmp = sp.with_suffix(".tmp")
        tmp.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, sp)
    except OSError:
        pass
    for e in events:
        print(e, file=sys.stderr if e.startswith("장애") else sys.stdout, flush=True)
    return state


def summary(live: bool = True) -> dict:
    """대시보드·MCP 용: 실시간 점검 + 런스테이트의 since·지난 장애를 합친다."""
    results = check_all() if live else []
    st = _load_state()
    smounts = st.get("mounts", {})
    for r in results:
        s = smounts.get(r["path"], {})
        r["since"] = s.get("since") if not r["ok"] else None  # 타이머가 아직 못 봤으면 None
        r["last_incident"] = s.get("last_incident")
    return {
        "ok": all(r["ok"] for r in results),
        "checked_at": _now(),
        "monitor_last_run": st.get("checked_at"),
        "mounts": results,
    }


def main() -> int:
    # 장애여도 0 으로 끝낸다 — 1분마다 "실패한 유닛"이 쌓이면 진짜 실패가 묻힌다.
    # 장애는 런스테이트·저널(stderr)·대시보드 경고로 알린다.
    update_state(check_all())
    return 0


if __name__ == "__main__":
    sys.exit(main())
