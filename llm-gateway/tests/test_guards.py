"""모델 버릇 가드(app/guards.py) — 외국 문자 교정·계산식 검증·스케줄러 연결.

실측 근거(2026-12-04 Qwen4): 한국어 답에 "状态下", "体能", "力が" 가 섞였고,
4:35 → 5:21 을 "10% 느림"(실제 16.7%)으로 반복해서 틀렸다.
"""

from __future__ import annotations

import asyncio
import copy
import json
import time

import pytest

from app import guards
from app.config import ConfigError, RoleConfig
from app.ollama import GenerateResult
from app.scheduler import Scheduler
from app.store import SUCCEEDED
from tests.conftest import ROLES_RAW, FakeOllama

KO = "슬레드 다리가 이미 상태에서 풀리는 상황을 훈련 부하로 재현한다. 페이스를 일정하게 유지하자."


# --- 문자 감지·지우기 -------------------------------------------------------------


def test_detects_chinese_japanese_cyrillic_but_not_english():
    assert guards.foreign_chars("스키에르그에서体能을 아꼈다") == "体能"
    assert guards.foreign_chars("다리가力が 풀렸다 деградация") == "力がдеградация"
    assert guards.foreign_chars("HYROX 페이스 pacing 4:35/km") == ""


def test_is_korean_needs_enough_hangul():
    assert guards.is_korean(KO)
    assert not guards.is_korean("This is an English answer with 前半 inside.")


def test_strip_foreign_keeps_rest():
    assert guards.strip_foreign("4:58으로 只差 23초 벌어졌다.") == "4:58으로 23초 벌어졌다."


# --- 계산식 다시 계산 ------------------------------------------------------------


@pytest.mark.parametrize("text,expected,fixed", [
    # 실제로 틀렸던 유형(분:초 → 비율)
    ("마지막 km 가 (46 ÷ 275) × 100 = 10% 느림", "마지막 km 가 (46 ÷ 275) × 100 = 17% 느림", True),
    ("(321 − 275) ÷ 275 × 100 ≈ 10.1%", "(321 − 275) ÷ 275 × 100 ≈ 16.7%", True),
    ("321 − 275 = 56초", "321 − 275 = 46초", True),
    ("4:58 - 4:35 = 0:33 차이", "4:58 - 4:35 = 0:23 차이", True),
    ("1,000/4 = 30%", "1,000/4 = 25000%", True),  # 적힌 표기(쉼표 없음)를 따른다
    # 맞는 계산·반올림 표기는 그대로
    ("25÷220≈11% 느림", "25÷220≈11% 느림", False),
    ("(12 ÷ 168) × 100 = **약 +7.1%**", "(12 ÷ 168) × 100 = **약 +7.1%**", False),
    ("894/1611 = 55%", "894/1611 = 55%", False),
    ("298 − 275 = 23초", "298 − 275 = 23초", False),
    # 식이 아닌 숫자는 건드리지 않는다
    ("2026-12-04 회의, 하중 80~85% 유지", "2026-12-04 회의, 하중 80~85% 유지", False),
    ("계약기간 2027-01-01 ~ 2029-12-31", "계약기간 2027-01-01 ~ 2029-12-31", False),
])
def test_fix_math(text, expected, fixed):
    out, fixes = guards.fix_math(text)
    assert out == expected
    assert bool(fixes) is fixed


@pytest.mark.parametrize("text,expected", [
    # 실측(2026-12-04 검증): 4분 5초를 265초로 바꿔 45초·20.5% 로 번졌다 — 고리 전체를 바로잡는다
    ("슬레드 풀(4분 5초 = 265초): 265 − 220 = 45초, (45 ÷ 220) × 100 = 약 20.5% 차이",
     "슬레드 풀(4분 5초 = 245초): 245 − 220 = 25초, (25 ÷ 220) × 100 = 약 11.4% 차이"),
    ("4:35(275초) → 5:21(331초): 331 − 275 = 56초",
     "4:35(275초) → 5:21(321초): 321 − 275 = 46초"),
    ("4분 = 250초", "4분 = 240초"),
])
def test_time_conversion_fixed_and_propagated(text, expected):
    out, fixes = guards.fix_math(text)
    assert out == expected
    assert fixes[0]["kind"] == "time"


def test_time_arithmetic_is_read_as_whole_expression():
    """⚠️ 회귀(2026-12-04 평가): 맞는 식 "4분 58초 − 4분 35초 = 23초" 의 뒷부분만 떼어
    "4분 35초 = 23초" 로 읽고 275 로 망가뜨렸다 — 식 전체를 계산해야 한다."""
    ok = "차이가 23초(4분 58초 − 4분 35초 = 23초)로 안정적"
    assert guards.fix_math(ok) == (ok, [])
    assert guards.fix_math("4:35 − 4:58 = 23초 느려짐")[1] == []  # 차이를 절댓값으로 쓴 경우
    # 실측: 합계가 틀렸고(894 → 834) 그 값으로 평균까지 틀렸다
    out, fixes = guards.fix_math("평균(4분 35초 + 4분 58초 + 5분 21초 = 834초 ÷ 3 = **278초**)보다")
    assert out == "평균(4분 35초 + 4분 58초 + 5분 21초 = 894초 ÷ 3 = **298초**)보다"
    assert fixes[0]["kind"] == "time_sum"
    assert guards.fix_math("5:21 − 4:35 = 36초")[0] == "5:21 − 4:35 = 46초"
    assert guards.fix_math("300 − 4분 35초 = 25초")[1] == []  # 앞에 연산자 → 더 큰 식의 일부라 건너뜀


@pytest.mark.parametrize("text,expected", [
    ("894 ÷ 3 = 278", "894 ÷ 3 = 298"),
    ("100 ÷ 3 = 33.3", "100 ÷ 3 = 33.3"),   # 반올림 표기는 맞음
    ("100 ÷ 3 = 33", "100 ÷ 3 = 33"),
])
def test_plain_division(text, expected):
    assert guards.fix_math(text)[0] == expected


@pytest.mark.parametrize("text", [
    "평균 페이스 5:12/km = 312초, 5:03/km = 303초",  # 맞는 변환
    "1시간 5분 = 3900초",                           # 시간 단위가 앞에 붙은 경우는 건너뜀
    "4:35 → 5:21 로 46초 느려짐",                    # 화살표는 기록 변화 표기
    "세트당 5분(30초 휴식 포함)",                     # 괄호 안이 변환이 아님
    "기록 1:05:30 = 3930초",                         # 시:분:초 는 다루지 않음
])
def test_time_conversion_leaves_other_text(text):
    assert guards.fix_math(text) == (text, [])


def test_propagation_only_touches_operands():
    out, _ = guards.fix_math("4분 5초 = 265초. 참가자 265명, 265 − 220 = 45")
    assert "참가자 265명" in out and "245 − 220 = 25" in out


def test_merge_system():
    g = guards.ModelGuard(system_suffix="[규칙] 한글로만")
    assert guards.merge_system("너는 코치다.", g) == "너는 코치다.\n\n[규칙] 한글로만"
    assert guards.merge_system(None, g) == "[규칙] 한글로만"
    assert guards.merge_system("x", None) == "x"


# --- 설정 -----------------------------------------------------------------------


def _roles(guard_cfg: dict) -> RoleConfig:
    raw = copy.deepcopy(ROLES_RAW)
    raw["model_guards"] = guard_cfg
    return RoleConfig.from_dict(raw)


def test_guard_for_prefix_and_longest_match():
    r = _roles({"qwen4": {"korean_script": True}, "qwen4:35b": {"verify_math": True}})
    assert r.guard_for("qwen4:35b-a3b").verify_math is True
    assert r.guard_for("qwen4:9b").korean_script is True
    assert r.guard_for("qwen2.5:14b") is None


def test_guard_config_validation():
    with pytest.raises(ConfigError):
        _roles({"qwen4": {"korean_scirpt": True}})
    with pytest.raises(ConfigError):
        _roles({"qwen4": "yes"})


def test_repo_roles_yaml_has_qwen4_guard_without_hanja():
    """⚠️ 지시문에 한자 예시를 넣으면 모델이 따라 쓴다(실측) — 회귀 방지."""
    import yaml
    from pathlib import Path

    raw = yaml.safe_load((Path(__file__).parent.parent / "config" / "roles.yaml").read_text())
    g = raw["model_guards"]["qwen4"]
    assert g["korean_script"] and g["verify_math"]
    assert guards.foreign_chars(g["system_suffix"]) == ""


# --- 스케줄러 연결 ----------------------------------------------------------------


class ScriptedOllama(FakeOllama):
    """generate 가 순서대로 정해진 답을 돌려준다. 받은 system·options 를 기록."""

    def __init__(self, replies: list[str]):
        super().__init__()
        self.replies = list(replies)
        self.systems: list = []

    async def generate(self, *, model, prompt, system=None, options=None,
                       timeout=180, client=None, keep_alive=None) -> GenerateResult:
        self.calls.append(model)
        self.systems.append(system)
        self.options_seen.append(options)
        text = self.replies.pop(0) if self.replies else prompt
        return GenerateResult(response=text, eval_count=10, duration_ms=5,
                              eval_duration=100_000_000)


async def _run_one(store, roles, fake, *, role="fast", model="small", system="너는 코치다."):
    sched = Scheduler(store, roles, fake, poll_interval=0.01)
    await sched.start()
    try:
        j = store.create_job(service="alpha", role=role, model=model, lane="interactive",
                             prompt="질문", system=system)
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and store.get_job(j["id"])["status"] != SUCCEEDED:
            await asyncio.sleep(0.02)
        return store.get_job(j["id"])
    finally:
        await sched.stop()


GUARD = {"small": {"system_suffix": "[출력 규칙] 한글로만", "korean_script": True,
                   "verify_math": True}}

pytestmark_async = pytest.mark.asyncio


@pytest.mark.asyncio
async def test_scheduler_repairs_foreign_and_fixes_math(store):
    roles = _roles(GUARD)
    dirty = KO + " 스키에르그에서体能을 아꼈다. 처음 대비 (46 ÷ 275) × 100 = 10% 느려졌다."
    clean = KO + " 스키에르그에서 체력을 아꼈다. 처음 대비 (46 ÷ 275) × 100 = 10% 느려졌다."
    fake = ScriptedOllama([dirty, clean])
    job = await _run_one(store, roles, fake)
    assert job["status"] == SUCCEEDED
    assert "体能" not in job["response"] and "체력" in job["response"]
    assert "= 17% 느려졌다" in job["response"]
    # 1) 본 생성에 지시문이 붙었다  2) 교정 패스는 교정 지시문 + 생각 끔
    assert fake.systems[0].endswith("[출력 규칙] 한글로만")
    assert fake.systems[1] == guards.REPAIR_SYSTEM
    assert fake.options_seen[1]["think"] is False
    g = job["metrics"]["guard"] if isinstance(job["metrics"], dict) else json.loads(job["metrics"])["guard"]
    assert g["foreign_before"] == "体能" and g["repair_passes"] == 1
    assert g["math_fixes"][0]["correct"] == "17"


@pytest.mark.asyncio
async def test_second_pass_then_strip(store):
    roles = _roles(GUARD)
    d1 = KO + " 只差 23초 차이와 前半 페이스."
    d2 = KO + " 只差 23초 차이와 전반 페이스."
    fake = ScriptedOllama([d1, d2, d2])  # 두 번 교정해도 只差 가 남는다
    job = await _run_one(store, roles, fake)
    assert guards.foreign_chars(job["response"]) == ""
    assert "전반 페이스" in job["response"] and "23초" in job["response"]
    g = job["metrics"]["guard"] if isinstance(job["metrics"], dict) else json.loads(job["metrics"])["guard"]
    assert g["repair_passes"] == 2 and g["stripped"] == "只差"


@pytest.mark.asyncio
async def test_repair_that_changes_too_much_is_rejected(store):
    roles = _roles(GUARD)
    dirty = KO * 3 + " 体能"
    fake = ScriptedOllama([dirty, "짧게 요약해 버린 다른 글"])
    job = await _run_one(store, roles, fake)
    # 교정본을 버리고 원문에서 외국 문자만 지웠다 — 원래 내용은 보존
    assert job["response"].startswith(KO)
    g = job["metrics"]["guard"] if isinstance(job["metrics"], dict) else json.loads(job["metrics"])["guard"]
    assert "repair_rejected" in g and g["stripped"] == "体能"


@pytest.mark.asyncio
async def test_json_output_stays_valid(store):
    roles = _roles(GUARD)
    payload = {"category": "정정공시", "reason": "계약금액 기재오류로 정정했다. 状态 변경 없음",
               "summary": "에코프로비엠이 공급계약 금액을 1,250억원에서 1,520억원으로 정정했다."}
    dirty = json.dumps(payload, ensure_ascii=False)
    broken = dirty.replace("{", "", 1)  # 교정이 JSON 을 깨뜨린 경우
    fake = ScriptedOllama([dirty, broken, broken])
    job = await _run_one(store, roles, fake)
    parsed = json.loads(job["response"])
    assert parsed["category"] == "정정공시" and guards.foreign_chars(job["response"]) == ""


@pytest.mark.asyncio
async def test_english_answer_and_unguarded_model_untouched(store):
    roles = _roles(GUARD)
    eng = "Pacing faded from 4:35 to 5:21 (前半 fast)."
    fake = ScriptedOllama([eng])
    job = await _run_one(store, roles, fake)
    assert job["response"] == eng  # 한국어 답이 아니면 문자 가드는 걸지 않는다
    fake2 = ScriptedOllama([KO + " 体能"])
    job2 = await _run_one(store, roles, fake2, model="big", role="heavy")
    assert "体能" in job2["response"] and fake2.systems[0] == "너는 코치다."


@pytest.mark.asyncio
async def test_compare_jobs_measure_raw_model(store):
    roles = _roles(GUARD)
    fake = ScriptedOllama([KO + " 体能 (46 ÷ 275) × 100 = 10%"])
    job = await _run_one(store, roles, fake, role="_compare")
    assert "体能" in job["response"] and "= 10%" in job["response"]
    assert len(fake.calls) == 1 and fake.systems[0] == "너는 코치다."


def test_paren_after_time_expression_is_not_its_result():
    t = "4:58 − 4:35(275초) 로 23초 느려짐"
    assert guards.fix_math(t) == (t, [])


@pytest.mark.parametrize("text", [
    "분:초 변환: 295 ÷ 60 = 4분 55초/km",   # ⚠️ 회귀(2026-12-04 평가): 5분 55초로 망가뜨렸다
    "308 ÷ 60 = 5 나머지 8",
    "295 ÷ 60 = 4 …55",
])
def test_division_quotient_is_left_alone(text):
    assert guards.fix_math(text) == (text, [])


@pytest.mark.asyncio
async def test_json_repair_keeps_enum_values(store):
    """⚠️ 회귀(2026-12-04 TNM 1시간 점검): 교정 패스가 한자 단어와 함께 영어 열거값까지
    번역해 "neutral" → "중립" 이 됐고(20건 전부), 분류 스키마 위반이 늘었다."""
    roles = _roles(GUARD)
    orig = {"category": "기타", "impact_direction": "neutral", "impact_horizon": "short",
            "confidence": 0.7, "reason": "英 정부 발표를 인용한 해설 기사로 직접 영향은 작다.",
            "summary": "정부 정책 해설 기사로 회사 실적과 직접 관련이 없는 내용이다."}
    repaired = {**orig, "impact_direction": "중립", "impact_horizon": "단기",
                "reason": "영국 정부 발표를 인용한 해설 기사로 직접 영향은 작다."}
    fake = ScriptedOllama([json.dumps(orig, ensure_ascii=False),
                           json.dumps(repaired, ensure_ascii=False)])
    job = await _run_one(store, roles, fake)
    out = json.loads(job["response"])
    assert out["impact_direction"] == "neutral" and out["impact_horizon"] == "short"
    assert out["reason"].startswith("영국 정부")      # 외국 문자가 있던 값만 교정본으로


def test_merge_json_repair_rejects_structure_change():
    a = '{"a": "英 x", "b": "neutral"}'
    assert guards.merge_json_repair(a, '{"a": "영국 x"}') is None
    assert json.loads(guards.merge_json_repair(a, '{"a": "영국 x", "b": "중립"}')) == \
        {"a": "영국 x", "b": "neutral"}
