"""모델별 출력 가드 — 지시문만으로는 못 막는 버릇을 게이트웨이에서 결정적으로 막는다.

Qwen4(2026-12) 실측(2026-12-04, 같은 질문 5회 × 4가지 방법):
  - 한국어 답에 **중국어·일본어·러시아어가 섞인다**("状态下", "体能", "力が", "деград…").
    "한국어로만" 지시를 넣어도 5회 중 3회 남았고, 생각 모드는 시간만 2배였다.
    규칙에 한자 예시를 적으면 그 예시를 그대로 따라 쓴다 — 지시문에 한자를 넣지 않는다.
    → 출력을 검사해 섞였으면 **같은 모델로 그 부분만 한국어로 고치는 교정 패스**를 돌린다
      (16건 중 14건이 한 번에 깨끗해졌고 숫자·길이는 모두 보존). 남으면 한 번 더,
      그래도 남으면 그 글자만 지운다.
  - 수치는 대부분 맞았지만 **분:초 기록으로 비율을 낼 때** 반복해서 틀렸다
    (4:35 → 5:21 을 "10% 느림" — 실제 16.7%). 계산식을 적게 하면 대체로 맞았다.
    → 지시문으로 계산식을 적게 하고, 적힌 식(÷·/·−·분:초 뺄셈)을 **다시 계산해 결과를 바로잡는다.**

설정은 roles.yaml 의 model_guards (모델 이름 접두사별). 적용 위치는 scheduler._run.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass

# 한국어 답에 섞이면 안 되는 문자: 한자(CJK 통합·확장 A·호환), 가나, 키릴
FOREIGN_RE = re.compile(
    r"[㐀-䶿一-鿿豈-﫿぀-ヿㇰ-ㇿЀ-ӿ]+"
)
HANGUL_RE = re.compile(r"[가-힣]")

REPAIR_SYSTEM = (
    "너는 한국어 교정기다. 입력 글에서 한국어가 아닌 문자(한자·중국어·일본어·러시아어 등)로 "
    "쓰인 단어만 같은 뜻의 자연스러운 한국어로 바꾼다. 그 밖의 내용·숫자·순서·마크다운 서식·"
    "JSON 구조와 키·영어 용어는 한 글자도 바꾸지 않는다. 설명 없이 교정된 글 전체만 출력한다."
)


@dataclass(frozen=True)
class ModelGuard:
    system_suffix: str | None = None
    korean_script: bool = False
    verify_math: bool = False
    repair_passes: int = 2


def is_korean(text: str) -> bool:
    """한국어 답인가 — 한글이 충분히 있을 때만 문자 가드를 건다(영어 답은 건드리지 않음)."""
    return len(HANGUL_RE.findall(text or "")) >= 10


def foreign_chars(text: str) -> str:
    return "".join(FOREIGN_RE.findall(text or ""))


def strip_foreign(text: str) -> str:
    """마지막 수단 — 섞인 외국 문자열만 지우고 공백을 정리한다."""
    out = FOREIGN_RE.sub("", text)
    out = re.sub(r"[ \t]{2,}", " ", out)
    return re.sub(r" +([,.)\]])", r"\1", out)


def _json_ok(text: str) -> bool:
    s = (text or "").strip()
    if s.startswith("```"):
        s = re.sub(r"^```[a-zA-Z]*\s*|\s*```$", "", s)
    a, b = s.find("{"), s.rfind("}")
    if a < 0 or b <= a:
        return False
    try:
        json.loads(s[a:b + 1])
        return True
    except ValueError:
        return False


# --- 계산식 다시 계산 -------------------------------------------------------------

_NUM = r"\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?"


def _f(s: str) -> float:
    return float(s.replace(",", ""))


def _fmt_like(value: float, stated: str) -> str:
    """원래 적힌 자릿수(소수점·천 단위 쉼표)에 맞춰 쓴다."""
    decimals = len(stated.split(".")[1]) if "." in stated else 0
    s = f"{value:,.{decimals}f}" if "," in stated else f"{value:.{decimals}f}"
    return s


def _close(expected: float, stated: str) -> bool:
    decimals = len(stated.split(".")[1]) if "." in stated else 0
    tol = 0.5 * 10 ** -decimals + 1e-9
    # 반올림 표기("약 11%" ← 11.36%)는 맞는 것으로 본다
    return abs(expected - _f(stated)) <= max(tol, 0.5)


# (A ÷ B) × 100 = V%   /   A/B×100≈약 V%
_PCT_X100 = re.compile(
    rf"\(?\s*({_NUM})\s*[÷/]\s*({_NUM})\s*\)?\s*[×xX*]\s*100\s*(?:%\s*)?[=≈]\s*(?:약\s*)?\**\s*[+\-−]?\s*({_NUM})\s*%"
)
# (A − B) ÷ C × 100 = V%   (괄호 안에서 빼고 나누는 식)
_PCT_DIFF = re.compile(
    rf"\(\s*({_NUM})\s*[-−]\s*({_NUM})\s*\)\s*[÷/]\s*({_NUM})\s*\)?\s*[×xX*]\s*100\s*[=≈]\s*(?:약\s*)?\**\s*[+\-−]?\s*({_NUM})\s*%"
)
# A ÷ B ≈ V%   (×100 없이 바로 %)
_PCT_DIRECT = re.compile(
    rf"(?<![\d.,])({_NUM})\s*[÷/]\s*({_NUM})\s*[=≈]\s*(?:약\s*)?\**\s*({_NUM})\s*%"
)
# A − B = C (정수·소수)
_SUB = re.compile(rf"(?<![\d.,:])({_NUM})\s*[-−]\s*({_NUM})\s*=\s*({_NUM})(?![\d:])")
# m:ss − m:ss = m:ss  (분:초 뺄셈)
_SUB_TIME = re.compile(r"(\d{1,2}):(\d{2})\s*[-−]\s*(\d{1,2}):(\d{2})\s*=\s*(\d{1,2}):(\d{2})")


def fix_math(text: str) -> tuple[str, list[dict]]:
    """적힌 계산식을 다시 계산해 틀린 결과만 바꾼다. 식이 없는 숫자는 건드리지 않는다."""
    fixes: list[dict] = []

    def pct(m: re.Match) -> str:
        a, b, v = m.group(1), m.group(2), m.group(3)
        if _f(b) == 0:
            return m.group(0)
        exp = _f(a) / _f(b) * 100
        if _close(exp, v):
            return m.group(0)
        new = _fmt_like(exp, v)
        fixes.append({"expr": m.group(0).strip(), "stated": v, "correct": new})
        s, e = m.span(3)
        o = m.start(0)
        return m.group(0)[: s - o] + new + m.group(0)[e - o:]

    def sub(m: re.Match) -> str:
        a, b, c = m.group(1), m.group(2), m.group(3)
        exp = _f(a) - _f(b)
        if abs(exp - _f(c)) < 1e-6:
            return m.group(0)
        new = _fmt_like(exp, c)
        fixes.append({"expr": m.group(0).strip(), "stated": c, "correct": new})
        s, e = m.span(3)
        o = m.start(0)
        return m.group(0)[: s - o] + new + m.group(0)[e - o:]

    def sub_time(m: re.Match) -> str:
        g = [int(x) for x in m.groups()]
        diff = (g[0] * 60 + g[1]) - (g[2] * 60 + g[3])
        if diff < 0 or diff == g[4] * 60 + g[5]:
            return m.group(0)
        new = f"{diff // 60}:{diff % 60:02d}"
        fixes.append({"expr": m.group(0).strip(), "stated": f"{g[4]}:{g[5]:02d}", "correct": new})
        o = m.start(0)
        s = m.start(5)
        return m.group(0)[: s - o] + new

    def pct_diff(m: re.Match) -> str:
        a, b, c, v = m.group(1), m.group(2), m.group(3), m.group(4)
        if _f(c) == 0:
            return m.group(0)
        exp = abs(_f(a) - _f(b)) / _f(c) * 100
        if _close(exp, v):
            return m.group(0)
        new = _fmt_like(exp, v)
        fixes.append({"expr": m.group(0).strip(), "stated": v, "correct": new})
        s, e = m.span(4)
        o = m.start(0)
        return m.group(0)[: s - o] + new + m.group(0)[e - o:]

    text = _PCT_DIFF.sub(pct_diff, text)
    text = _PCT_X100.sub(pct, text)
    text = _PCT_DIRECT.sub(pct, text)
    text = _SUB_TIME.sub(sub_time, text)
    text = _SUB.sub(sub, text)
    return text, fixes


def merge_system(system: str | None, guard: ModelGuard | None) -> str | None:
    if not guard or not guard.system_suffix:
        return system
    return (system.rstrip() + "\n\n" if system else "") + guard.system_suffix.strip()
