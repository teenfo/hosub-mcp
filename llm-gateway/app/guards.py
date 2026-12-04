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
    검증(18건)에서 4분 5초를 265초로 잘못 바꿔 45초·20.5% 로 번진 사례가 나왔다
    → 시간→초 변환("4분 5초 = 245초", "5:21(321초)")과 시간끼리의 합·차("4:35 + 4:58 + 5:21 = 894초"),
      나눗셈("894 ÷ 3 = 298")도 검사하고, 고친 값을 쓴 뒤 식까지 함께 맞춘다.
    ⚠️ 시간 식은 반드시 식 전체로 계산한다 — 뒷부분만 떼어 "4분 35초 = 23초" 로 읽으면
      맞는 뺄셈을 망가뜨린다(평가 중 실제로 나온 오탐).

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
    # 모델에 **고정**하는 Ollama 옵션(예: num_ctx). 역할 options 보다 우선한다.
    # num_ctx 가 요청마다 다르면 Ollama 가 모델을 다시 올린다 — 같은 모델을 쓰는
    # 모든 역할·A/B 비교·OpenAI 호환 호출이 같은 값을 써야 한다(그래서 역할이 아니라 모델에 건다).
    options: dict | None = None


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


def _json_obj(text: str):
    s = (text or "").strip()
    if s.startswith("```"):
        s = re.sub(r"^```[a-zA-Z]*\s*|\s*```$", "", s)
    a, b = s.find("{"), s.rfind("}")
    if a < 0 or b <= a:
        return None
    try:
        return json.loads(s[a:b + 1])
    except ValueError:
        return None


def merge_json_repair(original: str, repaired: str) -> str | None:
    """JSON 답의 교정본에서 **외국 문자가 있던 문자열 값만** 가져온다.

    ⚠️ 실측(2026-12-04 TNM 분류 1시간): 교정 패스가 한자 단어만 고치는 게 아니라
    영어 열거값까지 번역했다("neutral" → "중립") — 20건 전부 교정을 거친 답이었고
    스키마 위반으로 재시도·실패가 늘었다. 그래서 키·구조와 외국 문자가 없던 값은
    원문 그대로 두고, 외국 문자가 있던 값만 교정본 것으로 바꾼다.
    구조가 달라졌으면 None(호출부가 글자 지우기로 넘어간다).
    """
    a, b = _json_obj(original), _json_obj(repaired)
    if a is None or b is None:
        return None

    def merge(x, y):
        if isinstance(x, dict):
            if not isinstance(y, dict) or set(x) != set(y):
                raise ValueError("keys")
            return {k: merge(x[k], y[k]) for k in x}
        if isinstance(x, list):
            if not isinstance(y, list) or len(x) != len(y):
                raise ValueError("list")
            return [merge(i, j) for i, j in zip(x, y)]
        if isinstance(x, str) and FOREIGN_RE.search(x):
            return y if isinstance(y, str) else x
        return x

    try:
        return json.dumps(merge(a, b), ensure_ascii=False)
    except ValueError:
        return None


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
# A ÷ B = C   (비율이 아닌 나눗셈: 평균 등. "894초 ÷ 3 = 298초")
# ⚠️ "295 ÷ 60 = 4분 55초" 같은 몫 표기는 고치지 않는다(평가 중 5분 55초로 망가뜨린 오탐).
_DIV = re.compile(rf"(?<![\d.,:])({_NUM})\s*초?\s*[÷]\s*({_NUM})\s*=\s*\**\s*(?:약\s*)?({_NUM})(?![\d.,:]|\s*(?:%|분|시간|나머지|…|\.\.\.))")
# m:ss − m:ss = m:ss  (분:초 뺄셈)
_SUB_TIME = re.compile(r"(\d{1,2}):(\d{2})\s*[-−]\s*(\d{1,2}):(\d{2})\s*=\s*(\d{1,2}):(\d{2})")


# 시간 → 초: 변환("4:05 = 245초", "3분 40초(220초)", "5:12/km ≈ 312초")과
# 시간끼리 더하고 뺀 식("4분 58초 − 4분 35초 = 23초", "4:35 + 4:58 + 5:21 = 894초")을 식 전체로 계산한다.
# 화살표 "→" 는 기록 변화 표기라 제외. 앞에 연산자나 "시간" 이 붙으면(더 큰 식의 일부) 건너뛴다.
_T = r"(?:\d{1,2}:\d{2}|\d{1,3}\s*분(?:\s*\d{1,2}\s*초)?)"
_T_PARTS = re.compile(r"([+\-−]?)\s*(?:(\d{1,2}):(\d{2})|(\d{1,3})\s*분(?:\s*(\d{1,2})\s*초)?)")
_TIME_CONV = re.compile(
    rf"(?<![\d:.])({_T}(?:\s*/\s*km)?(?:\s*[+\-−]\s*{_T})*)"
    r"\s*(?:[=≈]\s*(?:약\s*)?(\d{1,5})\s*초|\(\s*(?:약\s*)?(\d{1,5})\s*초\s*\))"
)
_OPERAND_AFTER = r"(?=\s*[-−÷/×*xX]\s*\d)"   # 숫자 뒤에 연산자가 오는 자리
_OPERAND_BEFORE = r"([-−÷/×*]\s*)"           # 연산자 뒤의 숫자 자리


def _propagate(text: str, wrong: str, right: str, start: int = 0) -> str:
    """틀린 값이 뒤의 계산식에 피연산자로 다시 쓰였으면 맞는 값으로 바꾼다(식 안에서만)."""
    head, tail = text[:start], text[start:]
    w = re.escape(wrong)
    tail = re.sub(rf"(?<![\d.,:]){w}(?![\d.,:]){_OPERAND_AFTER}", right, tail)
    tail = re.sub(rf"{_OPERAND_BEFORE}{w}(?![\d.,:%])", lambda m: m.group(1) + right, tail)
    return head + tail


def fix_time_conversions(text: str) -> tuple[str, list[dict]]:
    """시간을 초로 바꾼 값이 틀렸으면 고치고, 그 틀린 초 값을 쓴 뒤의 계산식도 맞춘다."""
    fixes: list[dict] = []

    def conv(m: re.Match) -> str:
        before = m.string[max(0, m.start() - 4):m.start()]
        if "시간" in before or before.rstrip()[-1:] in tuple("+-−×÷/*"):
            return m.group(0)
        total, n = 0, 0
        for sign, mm, ss, mi, se in _T_PARTS.findall(m.group(1)):
            v = int(mm) * 60 + int(ss) if mm else int(mi) * 60 + int(se or 0)
            total += -v if sign in ("-", "−") else v
            n += 1
        idx = 2 if m.group(2) is not None else 3
        if idx == 3 and n > 1:
            return m.group(0)  # "4:58 − 4:35(275초)" — 괄호는 마지막 항의 변환이지 식 결과가 아니다
        stated = m.group(idx)
        if int(stated) == total or (total < 0 and int(stated) == -total):
            return m.group(0)  # 맞음(차이를 절댓값으로 쓴 경우 포함)
        if total < 0:
            return m.group(0)
        secs = total
        fixes.append({"expr": m.group(0).strip(), "stated": stated, "correct": str(secs),
                      "kind": "time" if n == 1 else "time_sum"})
        s, e = m.span(idx)
        o = m.start(0)
        return m.group(0)[: s - o] + str(secs) + m.group(0)[e - o:]

    text = _TIME_CONV.sub(conv, text)
    for f in fixes:
        text = _propagate(text, f["stated"], f["correct"])
    return text, fixes


def fix_math(text: str) -> tuple[str, list[dict]]:
    """적힌 계산식을 다시 계산해 틀린 결과만 바꾼다. 식이 없는 숫자는 건드리지 않는다.

    순서: 시간→초 변환 → 뺄셈(분:초·숫자) → 비율. 앞 단계에서 고친 값이 뒤 식의
    피연산자로 쓰였으면 함께 바꿔, 틀린 중간값이 비율까지 번지지 않게 한다.
    """
    text, fixes = fix_time_conversions(text)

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
        s, e = m.span(3)
        o = m.start(0)
        out = m.group(0)[: s - o] + new + m.group(0)[e - o:]
        fixes.append({"expr": m.group(0).strip(), "stated": c, "correct": new, "_after": out})
        return out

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

    def div(m: re.Match) -> str:
        a, b, c = m.group(1), m.group(2), m.group(3)
        if _f(b) == 0:
            return m.group(0)
        exp = _f(a) / _f(b)
        if _close(exp, c) or ("." not in c and _f(c) == int(exp)):
            return m.group(0)  # 반올림·몫("295 ÷ 60 = 4 …")은 맞는 것으로 본다
        new = _fmt_like(exp, c)
        s, e = m.span(3)
        o = m.start(0)
        out = m.group(0)[: s - o] + new + m.group(0)[e - o:]
        fixes.append({"expr": m.group(0).strip(), "stated": c, "correct": new, "_after": out})
        return out

    text = _SUB_TIME.sub(sub_time, text)
    text = _SUB.sub(sub, text)
    text = _DIV.sub(div, text)
    for f in fixes:
        after = f.pop("_after", None)
        if after and after in text:  # 고친 뺄셈 결과가 뒤 식(예: "(45 ÷ 220)")에 쓰였으면 맞춘다
            text = _propagate(text, f["stated"], f["correct"], text.index(after) + len(after))
    text = _PCT_DIFF.sub(pct_diff, text)
    text = _PCT_X100.sub(pct, text)
    text = _PCT_DIRECT.sub(pct, text)
    return text, fixes


def fix_math_outside_code(text: str) -> tuple[str, list[dict]]:
    """코드 블록(```)은 건드리지 않고 나머지 글에만 fix_math 를 건다.

    OpenAI 호환 입구로 코딩 도구가 붙으면 답에 코드가 섞인다 — "a - b = c" 같은
    코드 줄을 계산식으로 보고 고치면 안 된다.
    """
    parts = re.split(r"(```.*?```)", text, flags=re.S)
    fixes: list[dict] = []
    for i in range(0, len(parts), 2):
        parts[i], f = fix_math(parts[i])
        fixes.extend(f)
    return "".join(parts), fixes


def merge_system_messages(messages: list[dict], guard: ModelGuard | None) -> list[dict]:
    """대화(messages)에 모델 지시문을 붙인다 — 첫 system 메시지 뒤에, 없으면 맨 앞에."""
    if not guard or not guard.system_suffix:
        return messages
    out = [dict(m) for m in messages]
    for m in out:
        if m.get("role") == "system":
            m["content"] = merge_system(m.get("content") or "", guard)
            return out
    return [{"role": "system", "content": guard.system_suffix.strip()}] + out


def merge_system(system: str | None, guard: ModelGuard | None) -> str | None:
    if not guard or not guard.system_suffix:
        return system
    return (system.rstrip() + "\n\n" if system else "") + guard.system_suffix.strip()
