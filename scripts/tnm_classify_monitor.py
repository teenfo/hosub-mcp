"""TNM 뉴스 분류 모델 교체 모니터 — 교체 전(이전 모델) vs 교체 후(새 모델)를 같은 지표로 비교한다.

2026-12-04 classify_news 를 qwen2.5:14b → qwen4:35b-a3b 로 바꾸며 만들었다.
TNM 이 남기는 결과(tnm_analyses · tnm_llm_calls)와 게이트웨이 가드 기록(jobs.metrics_json.guard)을 읽기만 한다.

실행(서버, root — 게이트웨이 DB 읽기 권한 필요):
  sudo /opt/hosub-mcp/tnm/.venv/bin/python /opt/hosub-mcp/scripts/tnm_classify_monitor.py \
      [--new qwen4:35b-a3b] [--old qwen2.5:14b] [--days 7] [--save]
--save 면 /opt/hosub-mcp/data/monitor/tnm-classify-<시각>.json 에도 남긴다(추이 비교용).
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import time
from collections import Counter
from pathlib import Path

import psycopg

GATEWAY_DB = "file:/data/llm-gateway/llmgw.db?mode=ro"
TNM_ENV = Path("/opt/hosub-mcp/tnm/.env")
OUT_DIR = Path("/opt/hosub-mcp/data/monitor")


def _dsn() -> str:
    if os.environ.get("TNM_DB_DSN"):
        return os.environ["TNM_DB_DSN"]
    for line in TNM_ENV.read_text().splitlines():
        if line.startswith("TNM_DB_DSN="):
            return line.split("=", 1)[1].strip().strip('"').strip("'")
    raise SystemExit("TNM_DB_DSN 없음")


def _pct(a: int, b: int) -> float | None:
    return round(a / b * 100, 2) if b else None


def _q(xs: list[float], p: float) -> float | None:
    if not xs:
        return None
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(len(xs) * p))]


def tnm_stats(cur, model: str, since: str, until: str | None) -> dict:
    w = "model_name = %s and created_at >= %s" + (" and created_at < %s" if until else "")
    args = [model, since] + ([until] if until else [])
    cur.execute(f"select status, category, is_material, impact_direction, confidence, "
                f"latency_ms, retries, warn_hallucination from tnm_analyses where {w}", args)
    rows = cur.fetchall()
    ok = [r for r in rows if r[0] == "ok"]
    failed = sum(1 for r in rows if r[0] == "llm_failed")
    lat = [r[5] for r in ok if r[5] is not None]
    wc = "model_name = %s and called_at >= %s" + (" and called_at < %s" if until else "")
    cur.execute(f"select attempt, ok, error from tnm_llm_calls where {wc}", args)
    calls = cur.fetchall()
    first = [c for c in calls if c[0] == 1]
    errs = Counter((c[2] or "")[:40] for c in calls if not c[1])
    n_ok = len(ok)
    return {
        "items": len(rows), "ok": n_ok, "llm_failed": failed,
        "failed_pct": _pct(failed, len(rows)),
        "first_try_schema_ok_pct": _pct(sum(1 for c in first if c[1]), len(first)),
        "retried_pct": _pct(sum(1 for r in ok if (r[6] or 0) > 0), n_ok),
        "hallucination_warn_pct": _pct(sum(1 for r in ok if r[7]), n_ok),
        "latency_ms_p50": _q(lat, .5), "latency_ms_p90": _q(lat, .9),
        "material_pct": _pct(sum(1 for r in ok if r[2]), n_ok),
        "category_pct": {k: _pct(v, n_ok) for k, v in Counter(r[1] for r in ok).most_common()},
        "direction_pct": {k: _pct(v, n_ok) for k, v in Counter(r[3] for r in ok).most_common()},
        "confidence_avg": round(sum(float(r[4]) for r in ok if r[4] is not None) / n_ok, 3) if n_ok else None,
        "schema_errors_top": errs.most_common(5),
    }


def guard_stats(model: str, since_iso: str) -> dict:
    db = sqlite3.connect(GATEWAY_DB, uri=True)
    rows = db.execute(
        "select status, metrics_json from jobs where role='classify_news' and model=? and created_at >= ?",
        (model, since_iso)).fetchall()
    db.close()
    guards = [json.loads(m or "{}").get("guard") for _, m in rows]
    g = [x for x in guards if x]
    n = len(rows)
    return {
        "jobs": n, "failed_jobs": sum(1 for s, _ in rows if s != "succeeded"),
        "foreign_before_pct": _pct(sum(1 for x in g if x.get("foreign_before")), n),
        "repaired_ok": sum(1 for x in g if x.get("foreign_before") and not x.get("stripped")
                           and not x.get("repair_rejected")),
        "stripped": sum(1 for x in g if x.get("stripped")),
        "repair_rejected": sum(1 for x in g if "repair_rejected" in x),
        "repair_error": sum(1 for x in g if x.get("repair_error")),
        "math_fixes": sum(len(x.get("math_fixes") or []) for x in g),
        "foreign_samples": [x["foreign_before"] for x in g if x.get("foreign_before")][:8],
    }


def pending(cur) -> int:
    cur.execute("select count(*) from tnm_raw_items r left join tnm_analyses a on a.raw_item_id = r.id "
                "where a.id is null and r.collected_at > now() - interval '14 days'")
    return cur.fetchone()[0]


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--new", default="qwen4:35b-a3b")
    ap.add_argument("--old", default="qwen2.5:14b")
    ap.add_argument("--switched", default="2026-12-04T06:10:00+00:00", help="교체 시각(UTC)")
    ap.add_argument("--days", type=int, default=7, help="이전 모델 기준 구간(교체 전 마지막 N일 운영분)")
    ap.add_argument("--save", action="store_true")
    a = ap.parse_args()
    with psycopg.connect(_dsn()) as conn, conn.cursor() as cur:
        cur.execute("select max(created_at) from tnm_analyses where model_name = %s", (a.old,))
        old_last = cur.fetchone()[0]
        old_since = (old_last.timestamp() - a.days * 86400) if old_last else 0
        old_since_iso = time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime(old_since))
        rep = {
            "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "pending_unclassified": pending(cur),
            "old": {"model": a.old, "window": [old_since_iso, str(old_last)],
                    **tnm_stats(cur, a.old, old_since_iso, a.switched)},
            "new": {"model": a.new, "window": [a.switched, "now"],
                    **tnm_stats(cur, a.new, a.switched, None)},
        }
    rep["new"]["guard"] = guard_stats(a.new, a.switched)
    print(json.dumps(rep, ensure_ascii=False, indent=1, default=str))
    if a.save:
        OUT_DIR.mkdir(parents=True, exist_ok=True)
        (OUT_DIR / f"tnm-classify-{time.strftime('%Y%m%d-%H%M')}.json").write_text(
            json.dumps(rep, ensure_ascii=False, indent=1, default=str))


if __name__ == "__main__":
    main()
