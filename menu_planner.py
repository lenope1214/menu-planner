#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
한식 뷔페 식단표 자동 생성기 (Korean Buffet Menu Planner)
=========================================================
- 입력: 연도/월 (예: 2026, 7)
- 처리: 해당 월의 일수/요일/공휴일을 계산해 [중식]/[석식] 템플릿 구조 생성
        -> System Instruction + Few-shot 으로 비즈니스 규칙을 Gemini 에 주입
        -> 생성 결과를 코드 레벨 Validation 으로 검증
- 출력: 규칙에 맞는 식단표 텍스트

실행:
    pip install -r requirements.txt
    export GEMINI_API_KEY="..."
    python menu_planner.py 2026 7
    python menu_planner.py 2026 7 --model gemini-3.6-flash --dry-run
"""

from __future__ import annotations

import argparse
import calendar
import os
import random
import re
import sys
import time
from dataclasses import dataclass, field
from datetime import date
from typing import Iterable

from menu_data import MenuPool, default_pool, render_pool_for_prompt
import conditions as cond_mod

# ----------------------------------------------------------------------------
# 0. 모델 상수
# ----------------------------------------------------------------------------
# Gemini 2.5 계열은 신규 사용자에게 지원 종료(404 "no longer available to new
# users")되었다. 모델은 앞으로도 주기적으로 은퇴하므로, 기본 모델이 막히면
# MODEL_FALLBACKS 를 순서대로 자동 재시도해 프로그램이 멈추지 않게 한다.
DEFAULT_MODEL = "gemini-3.6-flash"

# CLI/설정에서 고를 수 있는 모델. Pro 계열은 무료 API 키에 할당량이 없어
# (429 RESOURCE_EXHAUSTED) 기본 목록에서 제외했다.
MODEL_CHOICES = [
    "gemini-3.6-flash",       # 기본 - 최신 Flash
    "gemini-3.5-flash",
    "gemini-flash-latest",    # 항상 최신 Flash 를 가리키는 별칭
    "gemini-3.1-flash-lite",  # 가장 빠름/저렴, 품질은 낮음
    "gemini-pro-latest",      # 유료 키에서만 동작
]

# 지원 종료(404)/할당량 초과(429) 시 순서대로 대체 시도할 모델
MODEL_FALLBACKS = [
    "gemini-3.6-flash",
    "gemini-3.5-flash",
    "gemini-flash-latest",
    "gemini-3.1-flash-lite",
]


def _model_chain(model: str) -> list[str]:
    """지정 모델을 먼저, 그 뒤에 중복 없는 대체 모델을 잇는다."""
    return [model] + [m for m in MODEL_FALLBACKS if m != model]


def _is_model_unavailable(exc: Exception) -> bool:
    """해당 모델만의 문제(지원 종료/할당량)라서 다른 모델로 넘어갈 만한 오류인가."""
    msg = str(exc)
    return ("NOT_FOUND" in msg or "RESOURCE_EXHAUSTED" in msg
            or "no longer available" in msg or "404" in msg or "429" in msg)


def _is_overloaded(exc: Exception) -> bool:
    """모델이 막힌 게 아니라 '지금 붐빈다'(503)라서 기다리면 풀릴 오류인가.

    503 UNAVAILABLE("This model is currently experiencing high demand")은
    구글 쪽 일시 혼잡이다. 모델을 바꾸는 것보다 잠깐 기다렸다 같은 모델로
    다시 부르는 쪽이 맞아서, _is_model_unavailable 과 따로 판정한다.
    """
    msg = str(exc)
    low = msg.lower()
    return ("UNAVAILABLE" in msg or "503" in msg
            or "overloaded" in low or "high demand" in low)


# 503(혼잡) 때 같은 모델로 더 시도할 횟수와 첫 대기 시간(초). 대기는 시도마다 2배.
OVERLOAD_RETRIES = 2
OVERLOAD_WAIT_SEC = 5


# ----------------------------------------------------------------------------
# 0-1. 도메인 상수 (규칙 검증 및 프롬프트 주입에 공통 사용)
# ----------------------------------------------------------------------------

WEEKDAY_KR = ["월", "화", "수", "목", "금", "토", "일"]  # date.weekday() 0=월 ... 6=일

# 단가/조리 특성상 월 4회 이하로 제한되는 생선류
FISH_KEYWORDS: tuple[str, ...] = ("고등어", "조기", "굴비", "가자미", "가재미", "열기", "임연수", "갈치", "삼치")

# 평일 중식 전용 + 월 2회 제한
FRIED_CHICKEN = "후라이드치킨"
# 평일/주말 중식 전용
SUYUK = "수육"
# 월 1~2회, 최소 1주 간격
JJUKKUMI = "쭈꾸미"

# 출력에서 김치 종류는 항상 이 텍스트로 통일
KIMCHI_LABEL = "김치류"

# 한 줄(한 끼)에 반드시 6개 메뉴: 메인1 + 반찬3 + 김치류1 + 국1
MENU_COUNT_PER_MEAL = 6

# 2026년 대한민국 공휴일 (필요 시 외부 캘린더 API 로 대체 가능)
KR_HOLIDAYS_2026: dict[tuple[int, int], str] = {
    (1, 1): "신정",
    (2, 16): "설날연휴", (2, 17): "설날", (2, 18): "설날연휴",
    (3, 1): "삼일절", (3, 2): "삼일절대체",
    (5, 5): "어린이날/석가탄신일",
    (6, 6): "현충일",
    (8, 15): "광복절", (8, 17): "광복절대체",
    (9, 24): "추석연휴", (9, 25): "추석", (9, 26): "추석연휴",
    (10, 3): "개천절", (10, 5): "개천절대체",
    (10, 9): "한글날",
    (12, 25): "성탄절",
}


# ----------------------------------------------------------------------------
# 1. 달력 / 템플릿 구조 생성
# ----------------------------------------------------------------------------

@dataclass
class DaySlot:
    """식단표의 하루 단위 슬롯."""
    d: date
    is_weekend: bool
    is_holiday: bool
    holiday_name: str | None = None
    # 소방서 배달 특성상 기본적으로 매일 운영(휴무 없음).
    # 설날·추석 등 예외 휴무는 추후 이 플래그를 False 로 세팅해 제외 처리.
    is_operating: bool = True

    @property
    def weekday_kr(self) -> str:
        return WEEKDAY_KR[self.d.weekday()]

    @property
    def label(self) -> str:
        # 예: 7/1(수)
        return f"{self.d.month}/{self.d.day}({self.weekday_kr})"

    @property
    def cook_easy(self) -> bool:
        # 주말/공휴일은 조리 용이 메뉴 위주
        return self.is_weekend or self.is_holiday


@dataclass
class MonthPlan:
    """한 달치 식단 템플릿 구조."""
    year: int
    month: int
    days: list[DaySlot] = field(default_factory=list)

    @property
    def title(self) -> str:
        return f"{self.year}년 {self.month}월"


def build_month_plan(
    year: int, month: int, closed_days: set[int] | None = None
) -> MonthPlan:
    """연/월을 받아 해당 월의 모든 날짜에 대한 템플릿 구조를 생성한다.

    소방서 배달 특성상 기본적으로 매일(평일/주말/공휴일) 운영한다.
    설날·추석 등 예외 휴무가 필요하면 closed_days 에 '일(day)' 집합을 넘긴다.
    (예: closed_days={17, 18} -> 17·18일 식단 제외)
    """
    if not (1 <= month <= 12):
        raise ValueError(f"잘못된 월: {month}")

    closed_days = closed_days or set()
    _, last_day = calendar.monthrange(year, month)
    plan = MonthPlan(year=year, month=month)

    for day in range(1, last_day + 1):
        d = date(year, month, day)
        is_weekend = d.weekday() >= 5  # 토(5), 일(6)
        holiday_name = KR_HOLIDAYS_2026.get((month, day)) if year == 2026 else None
        plan.days.append(
            DaySlot(
                d=d,
                is_weekend=is_weekend,
                is_holiday=holiday_name is not None,
                holiday_name=holiday_name,
                is_operating=day not in closed_days,
            )
        )
    return plan


def render_template_hint(plan: MonthPlan) -> str:
    """모델에게 '채워야 할 날짜 골격'과 날짜별 속성(주말/공휴일/조리편의)을 전달."""
    lines: list[str] = []
    for s in plan.days:
        if not s.is_operating:
            continue  # 예외 휴무일은 골격에서 제외
        tags = []
        if s.is_holiday:
            tags.append(f"공휴일:{s.holiday_name}")
        elif s.is_weekend:
            tags.append("주말")
        else:
            tags.append("평일")
        if s.cook_easy:
            tags.append("조리용이메뉴")
        lines.append(f"- {s.label} [{', '.join(tags)}]")
    return "\n".join(lines)


# ----------------------------------------------------------------------------
# 2. 프롬프트 (System Instruction + Few-shot)
# ----------------------------------------------------------------------------

SYSTEM_INSTRUCTION = f"""\
당신은 한식 뷔페의 영양사 겸 식단 기획 전문가입니다.
주어진 달력 골격을 바탕으로 매일 [중식]과 [석식] 식단을 편성합니다.
아래 비즈니스 규칙을 단 하나도 어기지 말고 정확히 지켜서 식단표 '텍스트만' 출력하세요.

[식단 구성 규칙]
1. 매일 중식/석식 각각 정확히 {MENU_COUNT_PER_MEAL}개 메뉴를 한 줄에 표기한다.
   순서: 메인요리1, 반찬3, {KIMCHI_LABEL}, 국1  (쉼표+공백으로 구분)
2. 김치 종류(배추김치, 깍두기, 총각김치 등)는 무조건 "{KIMCHI_LABEL}" 한 단어로만 적는다.
3. 다음은 절대 메뉴명에 포함하지 않는다(간략하게 메뉴명만):
   - 쌈류(상추쌈, 양배추쌈 등)
   - 소스류(새우젓, 쌈장, 초장 등)
   - 국 이름 앞 수식 조사(맑은, 얼큰한, 시원한 등) → 예) '맑은콩나물국' → '콩나물국'

[중복/밸런스 규칙]
4. 같은 메인 메뉴는 최소 4일 이내 재등장 금지(같은 메인은 4일 간격 이상).
5. 모든 메인 요리가 한 달에 최소 1회 이상 골고루 나오도록 밸런스를 맞춘다.
6. A/B/C 팀 구분 기준으로 메인 요리가 자주 겹치지 않게 분산 설계한다.

[특정 메뉴 제한]
7. '{SUYUK}': 평일/주말 '중식'에만 편성(석식 금지).
8. '{FRIED_CHICKEN}': '평일 중식'에만 편성, 한 달에 정확히 2회.
9. '{JJUKKUMI}': 한 달 최소 1회~최대 2회, 연속 등장 금지(최소 1주 건너뜀).
10. 생선류(고등어/조기/굴비/가자미/열기 등): 단가·조리 특성상 한 달 총합 4회 이하로 엄격 제한.
※ 7~10번은 기본값이다. 사용자 메시지의 '[반드시 지켜야 할 추가 조건]'에 같은 메뉴·같은 항목에
   대한 조건이 있으면 그 조건이 이 기본값보다 우선한다(횟수·끼니·요일이 다르면 조건 쪽을 따른다).

[맛/조리 편의]
11. 점심(중식)은 자극적이고 든든한 맛, 저녁(석식)은 깔끔하고 담백한 맛으로 배치.
12. 저녁/주말/공휴일은 조리가 용이한 메뉴(난이도 낮음) 위주로 배치.

[운영일]
13. 소방서 배달 특성상 평일/주말/공휴일 '모든 운영일'에 중식·석식을 빠짐없이 편성한다.
    (휴무일은 입력 골격에서 이미 제외되어 전달되므로, 전달된 날짜는 전부 채운다.)

[메뉴 선택]
14. 아래 '허용 메뉴 풀' 위주로 선택하고 각 메뉴의 속성/제한(끼니, 평일만, 월최대 등)을 지킨다.
    풀로 다양성이 부족할 때만 동일 스타일의 한식 메뉴로 보충한다.
15. '사용 금지 메뉴' 목록이 주어지면, 그 메뉴는 물론 이름이 겹치는 변형까지
    (예: '쭈꾸미' 금지 → '쭈꾸미볶음'·'매운쭈꾸미'도 금지) 메인·반찬·국 어디에도 쓰지 않는다.

[과거 식단 기록]
16. '과거 실제 식단 기록'이 주어지면 그 구성·이름 표기 방식을 그대로 따른다.
    지난달 말에 나온 메인은 이번 달 초에 다시 넣지 않는다(달이 바뀌어도 4일 간격 유지).
    '과거에 냈던 메뉴만 사용' 지시가 붙으면 목록 밖의 이름은 한 개도 만들지 않는다.

[조건 우선순위]
17. '[반드시 지켜야 할 추가 조건]'은 위 모든 규칙·참고 예시·과거 식단 기록보다 우선한다.
    예시나 과거 기록에 조건과 어긋나는 편성이 있어도 따라 하지 않는다.
18. 날짜와 요일은 전달된 골격의 표기(M/D(요일))를 한 글자도 바꾸지 않고 그대로 쓴다.
    골격의 모든 날짜를 [중식]·[석식] 양쪽에 한 번씩, 빠뜨리거나 중복 없이 적는다.

[출력 포맷] (조사/불필요한 줄바꿈 없이, 날짜 사이 빈 줄 없음)
[중식]
M/D(요일): 메인, 반찬, 반찬, 반찬, {KIMCHI_LABEL}, 국
... (전달된 모든 운영일)
[석식]
M/D(요일): 메인, 반찬, 반찬, 반찬, {KIMCHI_LABEL}, 국
... (전달된 모든 운영일)

설명/머리말/코드블록 표시(```) 없이 식단표 텍스트만 출력하세요.
"""

# Few-shot: 포맷과 규칙 적용 예시 (모델이 형식을 모방하도록)
FEWSHOT_EXAMPLE = """\
[예시 출력 형식]
[중식]
7/1(수): 고추장불고기, 어묵볶음, 감자조림, 마늘쫑무침, 김치류, 콩나물국
7/2(목): 닭볶음탕, 계란찜, 콩나물무침, 브로콜리숙회, 김치류, 배추된장국
[석식]
7/1(수): 가자미구이, 연근조림, 시래기나물무침, 오이무침, 김치류, 미역국
7/2(목): 제육볶음, 도라지무침, 호박나물, 멸치볶음, 김치류, 무국
"""


EXAMPLES_MAX_CHARS = 12000  # 예시 전체 주입 상한(토큰 절약)


def render_examples_prompt(examples: list | None) -> str:
    """등록된 예시 식단표를 few-shot 스타일 참고 블록으로 직렬화."""
    if not examples:
        return ""
    parts: list[str] = [
        "[참고 식단표 예시]",
        "아래는 실제로 쓰던 식단표입니다. 메뉴 이름 표기 방식, 반찬·국 조합, "
        "전반적인 구성 스타일을 최대한 이 예시들과 비슷하게 맞추세요. "
        "단, 날짜/요일은 요청한 달에 맞추고 아래 규칙은 반드시 지킵니다.",
    ]
    used = 0
    for i, ex in enumerate(examples, start=1):
        body = (ex.get("body") or "").strip() if isinstance(ex, dict) else str(ex).strip()
        if not body:
            continue
        title = ex.get("title", f"예시 {i}") if isinstance(ex, dict) else f"예시 {i}"
        chunk = f"--- 예시 {i}: {title} ---\n{body}"
        if used + len(chunk) > EXAMPLES_MAX_CHARS:
            chunk = chunk[: max(0, EXAMPLES_MAX_CHARS - used)]
        parts.append(chunk)
        used += len(chunk)
        if used >= EXAMPLES_MAX_CHARS:
            break
    return "\n".join(parts)


def build_user_prompt(plan: MonthPlan, pool: MenuPool | None = None, correction: str = "",
                      conditions: list | None = None, pool_only: bool = False,
                      examples: list | None = None,
                      paused: list[str] | None = None, history_block: str = "",
                      previous: str = "", avoid_first: dict | None = None) -> str:
    """달력 골격 + 허용 메뉴 풀 + 규칙/조건 + 예시(few-shot)를 담은 사용자 프롬프트.

    correction: 직전 결과의 위반 목록(있으면 재생성 보정 지시로 덧붙임).
    conditions: 사용자 조건 리스트. pool_only: 풀의 메뉴만 사용.
    examples: 참고 식단표 예시(스타일 모방용).
    paused: 일시정지(당분간 사용 불가) 메뉴 이름 목록.
    history_block: 과거 실제 식단 기록 블록(history.prompt_block()).
    previous: 직전에 만든 식단표. 주면 '처음부터 새로'가 아니라 '위반만 고치기'로 지시한다
        (통째로 다시 만들면 고친 자리 대신 다른 자리에서 새 위반이 생기기 쉽다).
    """
    pool = pool or default_pool()
    fix_block = ""
    if correction and previous:
        fix_block = (
            "\n\n[다시 만들기 — 직전 식단표의 위반만 고치기]\n"
            "아래 ‘직전 식단표’는 대부분 괜찮지만 ‘위반 목록’의 문제가 있습니다.\n"
            "· 위반 목록에 적힌 날짜·메뉴만 바꾸고, 나머지 날짜는 직전 식단표 그대로 두세요.\n"
            "· 고치면서 다른 규칙(6개 메뉴, 김치류 1개, 같은 메인 4일 간격, 추가 조건)을 "
            "새로 어기지 않는지 바꾼 날짜 앞뒤를 확인하세요.\n"
            "· 빠진 날짜가 있으면 채우고, 식단표 전체를 처음부터 끝까지 다시 출력하세요.\n"
            f"\n[위반 목록]\n{correction}\n"
            f"\n[직전 식단표]\n{previous}\n"
        )
    elif correction:
        fix_block = (
            "\n\n[직전 결과에서 아래 위반이 발견되었습니다. 반드시 모두 고쳐 다시 생성하세요]\n"
            f"{correction}\n"
        )
    cond_block = cond_mod.conditions_prompt(conditions or [])
    cond_block = ("\n\n" + cond_block) if cond_block else ""
    pool_block = ("\n\n[메뉴 제한] 위 ‘허용 메뉴 풀’에 있는 메뉴만 사용하세요. "
                  "풀에 없는 메인/반찬/국은 절대 만들지 마세요.") if pool_only else ""
    ex_block = render_examples_prompt(examples)
    ex_block = (ex_block + "\n\n") if ex_block else ""
    paused_block = ""
    if paused:
        paused_block = (
            "\n\n[⛔ 사용 금지 메뉴] 아래 메뉴는 당분간 낼 수 없습니다. "
            "메인·반찬·국 어느 자리에도, 이름이 겹치는 변형까지 절대 쓰지 마세요.\n"
            + ", ".join(paused)
        )
    hist_block = ("\n\n" + history_block) if history_block else ""
    first_block = ""
    first_names = _first_day_names(avoid_first)
    if first_names:
        first_block = (
            "\n\n[달 첫날 메인 — 지난달들과 다르게 시작]\n"
            "최근 식단이 아래 메인으로 달을 시작했습니다. 이번 달 첫날에는 중식·석식 모두 "
            "이 메인들을 쓰지 말고 다른 메인으로 시작하세요(매달 같은 메뉴로 시작하지 않게).\n"
            "· 첫날 메인으로 쓰지 말 것: " + ", ".join(first_names)
        )
    return (
        f"{FEWSHOT_EXAMPLE}\n"
        f"위 형식을 그대로 따라 '{plan.title}' 식단표를 생성하세요.\n\n"
        f"{ex_block}"
        f"{render_pool_for_prompt(pool)}{pool_block}{paused_block}{hist_block}\n\n"
        f"아래는 채워야 할 운영일 골격입니다(각 날짜 속성 포함). "
        f"전달된 날짜는 전부 중식·석식을 채우고, '조리용이메뉴' 태그가 붙은 날은 "
        f"난이도 낮은 메뉴로 배치하세요.\n\n"
        f"{render_template_hint(plan)}\n\n"
        f"기본 규칙(6개 메뉴/김치류 1개/같은 메인 4일 이내 금지)을 반드시 지키세요."
        f"{first_block}{cond_block}{fix_block}"
    )


# ----------------------------------------------------------------------------
# 3. Gemini API 호출
# ----------------------------------------------------------------------------

# 모델 상수(DEFAULT_MODEL / MODEL_CHOICES / MODEL_FALLBACKS)는 이 파일 상단에서만
# 정의한다. 아래 list_available_models() 가 실제 선택지를 API 에서 받아오고,
# 조회에 실패했을 때만 MODEL_FALLBACKS 로 되돌아간다.


def list_available_models(api_key: str | None = None) -> list[str]:
    """generateContent 를 지원하는 Gemini 모델 ID 목록을 API 에서 가져온다.

    키가 없거나 조회 실패 시 MODEL_FALLBACKS 를 반환한다(생성 중단 방지).
    """
    api_key = api_key or os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")
    if not api_key:
        return list(MODEL_FALLBACKS)
    try:
        from google import genai

        client = genai.Client(api_key=api_key)
        out: list[str] = []
        for m in client.models.list():
            name = (getattr(m, "name", "") or "")
            short = name.split("/")[-1]
            if not short.startswith("gemini") or "embedding" in short:
                continue
            actions = (getattr(m, "supported_actions", None)
                       or getattr(m, "supported_generation_methods", None) or [])
            # 액션 정보를 못 읽으면(빈 목록) 일단 포함(방어적)
            if actions and "generateContent" not in actions:
                continue
            out.append(short)
        out = sorted(set(out))
        return out or list(MODEL_FALLBACKS)
    except Exception:
        return list(MODEL_FALLBACKS)


def _first_day_names(avoid_first: dict | None) -> list[str]:
    """avoid_first({"중식": […], "석식": […]})의 이름을 한 목록으로(중복 제거, 순서 유지).

    끼니별로 따로 보면 점심에서 밀려난 메인이 그대로 저녁 첫날로 옮겨 가므로,
    첫날은 중식·석식 모두 같은 목록을 피한다.
    """
    out: list[str] = []
    for names in (avoid_first or {}).values():
        for n in names or []:
            if n and n not in out:
                out.append(n)
    return out


def shuffled_pool(pool: MenuPool, rng: random.Random | None = None) -> MenuPool:
    """메인·반찬·국 순서를 섞은 사본(원본은 그대로)."""
    r = rng or random
    return MenuPool(mains=r.sample(list(pool.mains), len(pool.mains)),
                    sides=r.sample(list(pool.sides), len(pool.sides)),
                    soups=r.sample(list(pool.soups), len(pool.soups)))


def generate_menu(
    year: int,
    month: int,
    model: str = DEFAULT_MODEL,
    api_key: str | None = None,
    temperature: float = 0.8,
    closed_days: set[int] | None = None,
    pool: MenuPool | None = None,
    correction: str = "",
    conditions: list | None = None,
    pool_only: bool = False,
    examples: list | None = None,
    paused: list[str] | None = None,
    history_block: str = "",
    progress=None,
    previous: str = "",
    avoid_first: dict | None = None,
) -> str:
    """연/월을 받아 Gemini 를 호출하고 식단표 텍스트를 반환한다.

    closed_days: 예외 휴무일(일자 집합). pool: 허용 메뉴 풀(미지정 시 시드 사용).
    correction: 재생성 보정 지시(규칙 위반 목록). examples: 스타일 참고 예시.
    paused: 일시정지 메뉴(프롬프트에 사용 금지로 명시).
    history_block: 과거 실제 식단 기록(history.prompt_block()).
    지정 모델이 지원 종료/할당량 초과면 MODEL_FALLBACKS 로 자동 대체한다.
    서버 혼잡(503)이면 먼저 같은 모델로 대기 후 재시도하고, 그래도 안 되면 대체한다.
    """
    # 신규 google-genai SDK 사용 (from google import genai)
    from google import genai
    from google.genai import types

    api_key = api_key or os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")
    if not api_key:
        raise RuntimeError("Gemini API 키가 필요합니다. (환경변수 GEMINI_API_KEY 또는 설정에서 입력)")

    plan = build_month_plan(year, month, closed_days=closed_days)
    client = genai.Client(api_key=api_key)

    # 풀 목록 순서를 매번 섞는다 — 모델은 목록 앞쪽 메뉴부터 집는 버릇이 있어,
    # 순서가 늘 같으면 매달 같은 메뉴로 시작하고 같은 조합이 되풀이된다.
    pool = shuffled_pool(pool or default_pool())

    contents = build_user_prompt(plan, pool=pool, correction=correction,
                                 conditions=conditions, pool_only=pool_only,
                                 examples=examples,
                                 paused=paused, history_block=history_block,
                                 previous=previous, avoid_first=avoid_first)
    config = types.GenerateContentConfig(
        # 데이터 정형성을 위한 System Instruction 설정 부분
        system_instruction=SYSTEM_INSTRUCTION,
        temperature=temperature,
        top_p=0.9,
    )

    chain = _model_chain(model)
    last_exc: Exception | None = None
    for i, name in enumerate(chain):
        # 혼잡(503)이면 같은 모델로 잠깐 기다렸다 다시 — 그래도 안 되면 다음 모델로
        for attempt in range(OVERLOAD_RETRIES + 1):
            try:
                response = client.models.generate_content(
                    model=name, contents=contents, config=config,
                )
                return (response.text or "").strip()
            except Exception as exc:  # noqa: BLE001
                last_exc = exc
                if _is_overloaded(exc) and attempt < OVERLOAD_RETRIES:
                    wait = OVERLOAD_WAIT_SEC * (2 ** attempt)
                    if progress:
                        progress(f"{name} 서버가 붐벼요. {wait}초 뒤 다시 시도할게요 "
                                 f"({attempt + 1}/{OVERLOAD_RETRIES})")
                    time.sleep(wait)
                    continue
                if _is_overloaded(exc) or _is_model_unavailable(exc):
                    break          # 이 모델은 접고 다음 모델로
                raise              # 네트워크/키 오류 등은 모델을 바꿔도 소용없다
        if i + 1 < len(chain) and progress:
            progress(f"{name} 로는 안 되네요 → {chain[i + 1]} 모델로 바꿔 시도합니다")

    raise RuntimeError(
        "식단표를 만들지 못했어요.\n"
        f"시도한 모델: {', '.join(chain)}\n"
        "모든 모델이 붐비거나(503), 사용량 한도를 넘었거나(429), 지원이 끝난 "
        "모델일 수 있어요. 잠시 뒤 다시 시도해 보세요.\n"
        f"(마지막 오류: {last_exc})"
    )


def generate_validated_menu(
    year: int,
    month: int,
    model: str = DEFAULT_MODEL,
    api_key: str | None = None,
    temperature: float = 0.8,
    closed_days: set[int] | None = None,
    pool: MenuPool | None = None,
    max_retries: int = 3,
    progress=None,
    conditions: list | None = None,
    pool_only: bool = False,
    examples: list | None = None,
    paused: list[str] | None = None,
    history_block: str = "",
    history_recent: list | None = None,
    history_names: set[str] | None = None,
    avoid_first: dict | None = None,
) -> tuple[str, list[str]]:
    """검증을 통과할 때까지(최대 max_retries회) 고쳐 만든다.

    반환: (식단표 텍스트, 남은 위반 목록).  위반이 비어 있으면 완전 통과.
    progress: 진행 상황을 받을 콜백 (예: GUI 상태표시). progress(str) 형태.
    history_block/recent/names: 과거 식단 기록 — 프롬프트용 텍스트,
    달 경계 검증용 직전 기록, ‘과거 메뉴만’ 검증용 이름 집합.

    조건이 새지 않게 하는 장치:
    - 재시도는 '처음부터 새로'가 아니라 지금까지 가장 나은 결과를 주고 위반만 고치게 한다.
    - 재시도마다 temperature 를 낮춰 지시를 더 그대로 따르게 한다.
    - 모델이 못 맞춘 칸은 repair_menu 가 풀의 다른 메뉴로 직접 바꿔 넣는다.
    - 끝내 다 못 맞추면 마지막 결과가 아니라 위반이 가장 적었던 결과를 돌려준다.
    """
    best_text, best_errors = "", None
    for attempt in range(1, max_retries + 2):  # 최초 1회 + 재시도 max_retries회
        if progress:
            progress(f"식단표 생성 중... (시도 {attempt})" if attempt == 1 else
                     f"조건에 어긋난 {len(best_errors)}건을 고치는 중... (시도 {attempt})")
        text = generate_menu(
            year, month, model=model, api_key=api_key,
            temperature=max(0.2, temperature - 0.25 * (attempt - 1)),
            closed_days=closed_days, pool=pool,
            correction="\n".join(f"- {e}" for e in best_errors or []),
            previous=best_text, avoid_first=avoid_first,
            conditions=conditions, pool_only=pool_only, examples=examples,
            paused=paused, history_block=history_block, progress=progress,
        )
        vkw = dict(conditions=conditions, pool_only=pool_only,
                   history_recent=history_recent, history_names=history_names,
                   year=year, month=month, closed_days=closed_days,
                   avoid_first=avoid_first)
        errors = validate_menu(text, pool=pool, paused=paused, **vkw)
        if errors:
            # 모델이 못 맞춘 칸은 프로그램이 풀의 다른 메뉴로 직접 바꿔 넣는다
            if progress:
                progress(f"조건에 어긋난 {len(errors)}건을 프로그램이 직접 고치는 중...")
            fixed_text, fixed_errors = repair_menu(text, pool=pool, paused=paused, **vkw)
            if len(fixed_errors) < len(errors):
                text, errors = fixed_text, fixed_errors
        if best_errors is None or len(errors) < len(best_errors):
            best_text, best_errors = text, errors
        if not best_errors:
            if progress:
                progress("완료: 모든 규칙 통과")
            return best_text, []
    if progress:
        progress(f"완료(일부 규칙 미충족 {len(best_errors)}건)")
    return best_text, best_errors


# ----------------------------------------------------------------------------
# 4. 코드 레벨 Validation (프롬프트가 어겼을 때를 대비한 2차 방어선)
# ----------------------------------------------------------------------------

@dataclass
class MealLine:
    section: str          # "중식" | "석식"
    date_label: str       # "7/1(수)"
    main: str
    items: list[str]      # 전체 6개 메뉴
    raw: str


# 날짜 뒤의 회전 번호 ' (1)' 은 있어도 되고 없어도 된다(표시용 텍스트를 다시 읽을 때 대비).
LINE_RE = re.compile(
    r"^(?P<date>\d{1,2}/\d{1,2}\([월화수목금토일]\))(?:\s*\(\d+\))?:\s*(?P<body>.+)$")


def parse_menu_text(text: str) -> list[MealLine]:
    """모델 출력 텍스트를 구조화한다."""
    meals: list[MealLine] = []
    section = ""
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith("[") and line.endswith("]"):
            section = line.strip("[]")
            continue
        m = LINE_RE.match(line)
        if not m:
            continue
        items = [x.strip() for x in m.group("body").split(",") if x.strip()]
        meals.append(
            MealLine(
                section=section,
                date_label=m.group("date"),
                main=items[0] if items else "",
                items=items,
                raw=line,
            )
        )
    return meals


def _contains_fish(name: str) -> bool:
    return any(k in name for k in FISH_KEYWORDS)


def _day_index(date_label: str) -> int:
    # "7/1(수)" -> 1
    return int(date_label.split("/")[1].split("(")[0])


def validate_menu(text: str, conditions: list | None = None,
                  pool: MenuPool | None = None, pool_only: bool = False,
                  paused: list[str] | None = None,
                  history_recent: list | None = None,
                  history_names: set[str] | None = None,
                  year: int | None = None, month: int | None = None,
                  closed_days: set[int] | None = None,
                  culprits: list | None = None,
                  avoid_first: dict | None = None) -> list[str]:
    """규칙(형식) + 사용자 조건 + ‘추가 메뉴만’ + 일시정지 + 과거 기록 위반 목록.

    history_recent: history.recent_tail() 결과 [(상대일, 끼니, 메인, 날짜표기)].
        상대일은 '이번 달 1일 = 1' 기준이라 생성 결과의 일(day) 과 바로 뺄 수 있다.
    history_names: 과거에 실제로 쓴 메뉴 이름 집합('과거 메뉴만' 모드일 때만).
    year/month(+closed_days): 주면 달력과 대조한다 — 빠진 날짜·중복·틀린 요일 표기.
        (출력이 중간에 끊기거나 요일을 틀리게 적으면 다른 검사가 전부 통과해 버린다.)
    avoid_first: {"중식": [메인…], "석식": […]} — 최근 달들이 시작한 메인. 이번 달 첫날
        메인이 여기에 있으면 위반(매달 같은 메뉴로 시작하는 것을 막는다).
    culprits: 리스트를 주면 ‘다른 메뉴로 바꾸면 풀리는 칸’을 (끼니, 날짜표기, 메뉴) 로
        채워 준다(repair_menu 용). 형식 오류·빠진 날짜처럼 바꿔치기로 못 푸는 위반은 안 넣는다.
    빈 리스트 = 통과.
    """
    def blame(m, item):
        if culprits is not None:
            culprits.append((m.section, m.date_label, item))

    errors: list[str] = []
    meals = parse_menu_text(text)
    if not meals:
        return ["파싱된 식단 라인이 없습니다(출력 포맷 오류)."]

    # (1) 끼니별 6개 메뉴 + 김치류 정확히 1개
    for m in meals:
        if len(m.items) != MENU_COUNT_PER_MEAL:
            errors.append(f"[{m.section} {m.date_label}] 메뉴 {len(m.items)}개 (6개 아님): {m.raw}")
        if m.items.count(KIMCHI_LABEL) != 1:
            errors.append(f"[{m.section} {m.date_label}] '{KIMCHI_LABEL}' 정확히 1개여야 함: {m.raw}")

    # (1-2) 달력 대조: 끼니 구역 / 중복 / 빠진 날짜 / 틀린 요일
    stray = [m for m in meals if m.section not in ("중식", "석식")]
    if stray:
        errors.append(f"[중식]/[석식] 구역 밖에 적힌 줄이 {len(stray)}개 있습니다: {stray[0].raw}")
    for section in ("중식", "석식"):
        days = [_day_index(m.date_label) for m in meals if m.section == section]
        dup = sorted({d for d in days if days.count(d) > 1})
        if dup:
            errors.append(f"[{section}] 같은 날짜가 두 번 적혔습니다: "
                          + ", ".join(f"{d}일" for d in dup[:8]))
    if year and month:
        plan = build_month_plan(year, month, closed_days=closed_days)
        want = {s_.d.day: s_.label for s_ in plan.days if s_.is_operating}
        wrong = sorted({m.date_label for m in meals
                        if _day_index(m.date_label) in want
                        and m.date_label != want[_day_index(m.date_label)]})
        if wrong:
            fix = ", ".join(f"{w} → {want[_day_index(w)]}" for w in wrong[:6])
            errors.append(f"날짜·요일 표기가 달력과 다른 줄이 {len(wrong)}개 있습니다({fix}). "
                          f"골격의 표기를 그대로 쓰세요.")
        for section in ("중식", "석식"):
            have = {_day_index(m.date_label) for m in meals if m.section == section}
            missing = [want[d] for d in sorted(want) if d not in have]
            extra = sorted(have - set(want))
            if missing:
                more = f" 외 {len(missing) - 8}일" if len(missing) > 8 else ""
                errors.append(f"[{section}] 빠진 날짜 {len(missing)}일: "
                              + ", ".join(missing[:8]) + more)
            if extra:
                errors.append(f"[{section}] 이 달에 없거나 휴무인 날짜: "
                              + ", ".join(f"{d}일" for d in extra[:8]))

    # (2) 동일 메인 4일 이내 재등장 금지(섹션별)
    for section in ("중식", "석식"):
        seen: dict[str, int] = {}
        for m in [x for x in meals if x.section == section]:
            di = _day_index(m.date_label)
            if m.main in seen and (di - seen[m.main]) < 4:
                errors.append(
                    f"[{section}] 메인 '{m.main}' 4일 이내 재등장 ({seen[m.main]}일→{di}일)"
                )
                blame(m, m.main)
            seen[m.main] = di

    # (3) 사용자 조건
    if conditions:
        errors.extend(cond_mod.validate(meals, conditions, year=year, month=month,
                                        culprits=culprits))

    # (4) ‘추가된 메뉴만 사용’(메인 기준)
    if pool_only and pool is not None:
        names = [d.name for d in pool.mains]
        for m in meals:
            main = m.main
            if main and not any(main == n or n in main or main in n for n in names):
                errors.append(f"[{m.section} {m.date_label}] 풀에 없는 메인 '{main}'")
                blame(m, main)

    # (5) 일시정지 메뉴(메인뿐 아니라 반찬/국 자리까지 전부 검사)
    if paused:
        hits: dict[str, list[str]] = {}
        for m in meals:
            for item in m.items:
                for p in paused:
                    if cond_mod.name_matches(p, item):
                        hits.setdefault(p, []).append(f"{m.section} {m.date_label}")
                        blame(m, item)
                        break
        for p, where in hits.items():
            errors.append(
                f"일시정지 메뉴 ‘{p}’ 를 {len(where)}번 썼습니다 "
                f"(예: {', '.join(where[:3])}). 다른 메뉴로 바꾸세요."
            )

    # (6) 달 경계 — 지난달 말에 낸 메인이 이번 달 초에 바로 또 나오는 경우.
    #     (2)번은 같은 달 안에서만 보므로, 과거 기록이 있을 때만 이어서 검사한다.
    if history_recent:
        for section in ("중식", "석식"):
            prev = [(rel, main, label) for rel, sec, main, label in history_recent
                    if sec == section and main]
            if not prev:
                continue
            flagged: set[str] = set()
            for m in [x for x in meals if x.section == section]:
                if not m.main or m.main in flagged:
                    continue
                di = _day_index(m.date_label)
                for rel, main, label in prev:
                    if cond_mod.name_matches(main, m.main) and di - rel < 4:
                        errors.append(
                            f"[{section}] 메인 '{m.main}' 은(는) 지난달 {label}에 냈는데 "
                            f"{m.date_label}에 또 나옵니다(4일 이내). 다른 메인으로 바꾸세요."
                        )
                        flagged.add(m.main)
                        blame(m, m.main)
                        break

    # (6-2) 달 첫날 메인 — 최근 달들과 같은 메인으로 시작하지 않는다
    names = _first_day_names(avoid_first)
    if names:
        for section in ("중식", "석식"):
            sec_meals = [m for m in meals if m.section == section and m.main]
            if not sec_meals:
                continue
            m = min(sec_meals, key=lambda x: _day_index(x.date_label))
            if any(cond_mod.name_matches(n, m.main) for n in names):
                errors.append(
                    f"[{section}] 첫날 {m.date_label} 메인 '{m.main}' 은(는) 최근 달들도 첫날에 낸 "
                    f"메인입니다({', '.join(names)}). 다른 메인으로 시작하세요."
                )
                blame(m, m.main)

    # (7) ‘과거에 냈던 메뉴만 사용’ — 기록에 없는 이름은 전부 모아 한 번에 알린다
    if history_names:
        unknown: set[str] = set()
        for m in meals:
            for item in m.items:
                if not item or item == KIMCHI_LABEL:
                    continue
                if not any(cond_mod.name_matches(n, item) for n in history_names):
                    unknown.add(item)
                    blame(m, item)
        if unknown:
            names = ", ".join(sorted(unknown)[:12])
            more = f" 외 {len(unknown) - 12}개" if len(unknown) > 12 else ""
            errors.append(
                f"과거 기록에 없는 메뉴를 {len(unknown)}개 썼습니다: {names}{more}. "
                f"과거에 냈던 메뉴로만 채우세요."
            )

    return errors


# ----------------------------------------------------------------------------
# 4-2. 코드로 직접 고치기 (모델이 끝내 못 맞춘 위반의 마지막 방어선)
# ----------------------------------------------------------------------------
# 모델에게 "이 메뉴는 쓰지 마라"를 여러 번 말해도 계속 쓰는 경우가 있다(과거 기록·예시에
# 자주 나온 메뉴일수록 그렇다). 그런 위반은 다시 부탁하는 것보다 그 칸만 풀의 다른 메뉴로
# 바꿔 넣는 편이 확실하다. validate_menu 가 알려주는 ‘바꿔야 할 칸’을 하나씩 바꿔 보고,
# 위반이 실제로 줄어드는 교체만 받아들인다(새 위반을 만드는 교체는 버린다).

REPAIR_MAX_STEPS = 120     # 교체 횟수 상한(무한 반복 방지)


def _render_meals(meals: list[MealLine]) -> str:
    """MealLine 목록 -> 표준 식단표 텍스트(끼니 구역은 처음 나온 순서대로)."""
    order: list[str] = []
    for m in meals:
        if m.section not in order:
            order.append(m.section)
    lines: list[str] = []
    for sec in order:
        lines.append(f"[{sec}]")
        lines.extend(f"{m.date_label}: " + ", ".join(m.items) for m in meals if m.section == sec)
    return "\n".join(lines)


def _slot_kind(meal: MealLine, idx: int) -> str | None:
    """그 칸이 메인/반찬/국 중 무엇인지. 김치류나 형식이 깨진 줄은 None(건드리지 않는다)."""
    if len(meal.items) != MENU_COUNT_PER_MEAL or meal.items[idx] == KIMCHI_LABEL:
        return None
    if idx == 0:
        return "mains"
    if idx == len(meal.items) - 1:
        return "soups"
    return "sides"


def repair_menu(text: str, pool: MenuPool | None = None,
                paused: list[str] | None = None, **validate_kwargs) -> tuple[str, list[str]]:
    """위반한 칸을 풀의 다른 메뉴로 직접 바꿔 넣는다. 반환: (고친 텍스트, 남은 위반).

    validate_kwargs 는 validate_menu 에 그대로 넘긴다(conditions, year, month, …).
    바꿔치기로 풀 수 없는 위반(메뉴 6개 아님, 빠진 날짜 등)은 그대로 남는다.
    """
    pool = pool or default_pool()
    paused = list(paused or [])
    meals = parse_menu_text(text)
    if not meals:
        return text, validate_menu(text, pool=pool, paused=paused, **validate_kwargs)

    names = {
        "mains": [d.name for d in pool.mains],
        "sides": list(pool.sides),
        "soups": list(pool.soups),
    }
    scope = {d.name: d.meal_scope for d in pool.mains}

    def check():
        cul: list = []
        errs = validate_menu(_render_meals(meals), pool=pool, paused=paused,
                             culprits=cul, **validate_kwargs)
        return (len(errs), len(cul)), errs, cul

    def candidates(kind: str, meal: MealLine) -> list[str]:
        used: dict[str, int] = {}
        for m in meals:
            for it in m.items:
                used[it] = used.get(it, 0) + 1
        out = []
        for n in names[kind]:
            if n in meal.items or any(cond_mod.name_matches(p, n) for p in paused):
                continue
            if kind == "mains" and scope.get(n, "both") not in (
                    "both", "lunch" if meal.section == "중식" else "dinner"):
                continue
            out.append(n)
        random.shuffle(out)       # 같은 횟수끼리는 무작위 — 늘 같은 메뉴로 바꿔 넣지 않게
        return sorted(out, key=lambda n: used.get(n, 0))     # 덜 나온 메뉴부터(다양성 유지)

    def try_slot(meal: MealLine, idx: int, options: list[str], cur):
        """그 칸에 options 를 넣어 보고, 점수가 가장 좋아지는 것을 적용한다."""
        old, best = meal.items[idx], None
        for cand in options:
            meal.items[idx] = cand
            if idx == 0:
                meal.main = cand
            sc, _, _ = check()
            if sc < cur and (best is None or sc < best[0]):
                best = (sc, cand)
        meal.items[idx] = best[1] if best else old
        if idx == 0:
            meal.main = meal.items[0]
        return best is not None

    score, errors, culprits = check()
    for _ in range(REPAIR_MAX_STEPS):
        if not errors or not culprits:
            break
        fixed = False
        for sec, label, item in culprits:
            if sec:   # 바꿔야 할 칸
                meal = next((m for m in meals if m.section == sec and m.date_label == label
                             and item in m.items), None)
                if meal is None:
                    continue
                idx = meal.items.index(item)
                kind = _slot_kind(meal, idx)
                if kind and try_slot(meal, idx, candidates(kind, meal), score):
                    fixed = True
            else:     # 모자란 메뉴: 어울리는 자리(메인/반찬/국) 어딘가에 넣어 본다
                kind = next((k for k in ("mains", "sides", "soups")
                             if any(cond_mod.name_matches(item, n) for n in names[k])), "mains")
                menu = next((n for n in names[kind] if cond_mod.name_matches(item, n)), item)
                best = None
                for meal in meals:
                    idxs = [i for i in range(len(meal.items)) if _slot_kind(meal, i) == kind]
                    if not idxs or menu in meal.items:
                        continue
                    idx, old = idxs[0], meal.items[idxs[0]]
                    meal.items[idx] = menu
                    if idx == 0:
                        meal.main = menu
                    sc, _, _ = check()
                    if sc < score and (best is None or sc < best[0]):
                        best = (sc, meal, idx)
                    meal.items[idx] = old
                    if idx == 0:
                        meal.main = old
                if best:
                    _, meal, idx = best
                    meal.items[idx] = menu
                    if idx == 0:
                        meal.main = menu
                    fixed = True
            if fixed:
                break
        if not fixed:
            break
        score, errors, culprits = check()
    return _render_meals(meals), errors


# ----------------------------------------------------------------------------
# 5. CLI
# ----------------------------------------------------------------------------

def main(argv: Iterable[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="한식 뷔페 식단표 생성기")
    parser.add_argument("year", type=int, nargs="?", help="연도 (예: 2026)")
    parser.add_argument("month", type=int, nargs="?", help="월 (예: 7)")
    parser.add_argument("--model", default=DEFAULT_MODEL,
                        help=f"사용할 Gemini 모델 ID (기본: {DEFAULT_MODEL}). "
                             "--list-models 로 사용 가능한 모델 확인")
    parser.add_argument("--list-models", action="store_true",
                        help="사용 가능한 모델 목록을 출력하고 종료")
    parser.add_argument("--temperature", type=float, default=0.8)
    parser.add_argument("--closed-days", default="",
                        help="예외 휴무일(쉼표구분 일자). 예: --closed-days 17,18 (설날 등)")
    parser.add_argument("--use-history", default="ref", choices=["off", "ref", "only"],
                        help="과거 식단 기록 활용: off=무시 / ref=참고(기본) / only=과거 메뉴만")
    parser.add_argument("--dry-run", action="store_true",
                        help="API 호출 없이 달력 골격/프롬프트만 출력")
    args = parser.parse_args(list(argv) if argv is not None else None)

    if args.list_models:
        print("사용 가능한 모델:")
        for m in list_available_models():
            print(f"  - {m}")
        return 0

    if args.year is None or args.month is None:
        parser.error("연도와 월을 입력하세요. (예: python menu_planner.py 2026 7)")

    # history 는 layouts→menu_planner 를 거쳐 이 모듈을 import 하므로 여기서 늦게 부른다
    import history

    closed_days = {int(x) for x in args.closed_days.split(",") if x.strip()}
    plan = build_month_plan(args.year, args.month, closed_days=closed_days)
    hist_block = history.prompt_block(args.year, args.month, args.use_history)
    hist_recent = (history.recent_tail(args.year, args.month)
                   if args.use_history != history.MODE_OFF else None)
    hist_names = (history.all_names() or None
                  if args.use_history == history.MODE_ONLY else None)

    if args.dry_run:
        print(f"=== {plan.title} 운영일 골격 ===")
        print(render_template_hint(plan))
        print("\n=== 허용 메뉴 풀 ===")
        print(render_pool_for_prompt(default_pool()))
        if hist_block:
            print("\n=== 과거 식단 기록 ===")
            print(hist_block)
        print("\n=== System Instruction ===")
        print(SYSTEM_INSTRUCTION)
        return 0

    # GUI 와 같은 조건·일시정지 목록을 쓴다(store 도 이 모듈을 거쳐 import 되므로 늦게 부른다)
    import store
    conds = store.get_conditions()
    paused = store.paused_names()

    text, errors = generate_validated_menu(
        args.year, args.month, model=args.model,
        temperature=args.temperature, closed_days=closed_days,
        conditions=conds, paused=paused,
        history_block=hist_block, history_recent=hist_recent, history_names=hist_names,
        avoid_first=(history.first_day_mains(args.year, args.month)
                     if args.use_history != history.MODE_OFF else None),
        progress=lambda msg: print(f"… {msg}", file=sys.stderr),
    )
    print(text)

    if errors:
        print("\n=== ⚠ 끝내 맞추지 못한 규칙/조건 ===", file=sys.stderr)
        for e in errors:
            print(f" - {e}", file=sys.stderr)
        return 1

    print("\n=== ✅ 모든 비즈니스 규칙 검증 통과 ===", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
