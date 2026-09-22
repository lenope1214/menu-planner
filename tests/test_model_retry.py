# -*- coding: utf-8 -*-
"""
모델 오류 대응(menu_planner)
=============================
Gemini 호출은 세 가지 실패가 섞여 들어오고, 대응이 서로 다르다.

- 503 UNAVAILABLE(혼잡)  → 같은 모델로 잠깐 기다렸다 재시도, 그래도 안 되면 대체
- 404 / 429(지원 종료·한도) → 기다려도 소용없으니 바로 다음 모델로
- 그 밖(키 오류·네트워크)  → 모델을 바꿔도 소용없으니 그대로 올린다

이걸 섞으면 '잠깐 붐빈 것'뿐인데 창에 오류가 뜨거나, 반대로 죽은 모델을
붙잡고 계속 기다리게 된다.
"""

from __future__ import annotations

import pytest

import menu_planner as mp

OVERLOAD_MSG = ("503 UNAVAILABLE. {'error': {'code': 503, 'message': 'This model is "
                "currently experiencing high demand. Spikes in demand are usually "
                "temporary. Please try again later.', 'status': 'UNAVAILABLE'}}")
QUOTA_MSG = "429 RESOURCE_EXHAUSTED. quota exceeded"
GONE_MSG = "404 NOT_FOUND. model is no longer available to new users"
KEY_MSG = "400 INVALID_ARGUMENT. API key not valid"


# ---- 오류 분류 ----

def test_혼잡은_혼잡으로_본다():
    assert mp._is_overloaded(Exception(OVERLOAD_MSG))


def test_한도초과나_지원종료는_혼잡이_아니다():
    """혼잡으로 잘못 보면 기다려도 안 풀릴 오류를 붙잡고 지연시킨다."""
    assert not mp._is_overloaded(Exception(QUOTA_MSG))
    assert not mp._is_overloaded(Exception(GONE_MSG))


def test_혼잡은_모델이_막힌_것과_구분한다():
    assert not mp._is_model_unavailable(Exception(OVERLOAD_MSG))
    assert mp._is_model_unavailable(Exception(QUOTA_MSG))
    assert mp._is_model_unavailable(Exception(GONE_MSG))


def test_키_오류는_어느_쪽도_아니다():
    assert not mp._is_overloaded(Exception(KEY_MSG))
    assert not mp._is_model_unavailable(Exception(KEY_MSG))


# ---- 실제 호출 흐름 ----

class _FakeModels:
    """generate_content 호출을 기록하고, 미리 정한 결과를 돌려준다."""

    def __init__(self, outcomes):
        self.outcomes = list(outcomes)   # 예외 또는 응답 텍스트
        self.calls = []                  # 호출된 모델 이름 순서

    def generate_content(self, *, model, contents, config):
        self.calls.append(model)
        out = self.outcomes.pop(0) if self.outcomes else "끝"
        if isinstance(out, Exception):
            raise out
        return type("R", (), {"text": out})()


@pytest.fixture
def fake_api(monkeypatch):
    """genai.Client 와 sleep 을 갈아끼운다(네트워크·대기 없이 흐름만 본다)."""
    from google import genai

    slept = []
    monkeypatch.setattr(mp.time, "sleep", lambda s: slept.append(s))

    def install(outcomes):
        models = _FakeModels(outcomes)
        monkeypatch.setattr(
            genai, "Client",
            lambda api_key=None: type("C", (), {"models": models})())
        return models

    install.slept = slept
    return install


def _generate(**kw):
    return mp.generate_menu(2026, 10, api_key="test-key", **kw)


def test_혼잡하면_같은_모델로_다시_부른다(fake_api):
    models = fake_api([Exception(OVERLOAD_MSG), "식단표 본문"])
    assert _generate(model="gemini-3.6-flash") == "식단표 본문"
    assert models.calls == ["gemini-3.6-flash"] * 2     # 모델을 바꾸지 않았다
    assert fake_api.slept == [mp.OVERLOAD_WAIT_SEC]     # 한 번 기다렸다


def test_대기는_시도마다_길어진다(fake_api):
    fake_api([Exception(OVERLOAD_MSG)] * mp.OVERLOAD_RETRIES + ["본문"])
    assert _generate(model="gemini-3.6-flash") == "본문"
    assert fake_api.slept == [mp.OVERLOAD_WAIT_SEC, mp.OVERLOAD_WAIT_SEC * 2]


def test_계속_혼잡하면_다음_모델로_넘어간다(fake_api):
    fails = [Exception(OVERLOAD_MSG)] * (mp.OVERLOAD_RETRIES + 1)
    models = fake_api(fails + ["대체 모델 본문"])
    assert _generate(model="gemini-3.6-flash") == "대체 모델 본문"
    assert models.calls[-1] != "gemini-3.6-flash"
    assert models.calls[-1] in mp.MODEL_FALLBACKS


def test_한도초과는_기다리지_않고_바로_다음_모델(fake_api):
    models = fake_api([Exception(QUOTA_MSG), "대체 모델 본문"])
    assert _generate(model="gemini-3.6-flash") == "대체 모델 본문"
    assert len(models.calls) == 2
    assert fake_api.slept == []          # 기다려도 소용없는 오류라 대기 없음


def test_키_오류는_그대로_올린다(fake_api):
    models = fake_api([Exception(KEY_MSG), "여기까진 안 온다"])
    with pytest.raises(Exception, match="API key not valid"):
        _generate(model="gemini-3.6-flash")
    assert len(models.calls) == 1        # 다른 모델로 헛돌지 않는다


def test_모두_실패하면_안내_메시지를_준다(fake_api):
    n = len(mp._model_chain("gemini-3.6-flash")) * (mp.OVERLOAD_RETRIES + 1)
    fake_api([Exception(OVERLOAD_MSG)] * n)
    with pytest.raises(RuntimeError, match="잠시 뒤 다시 시도"):
        _generate(model="gemini-3.6-flash")


def test_진행상황을_알려준다(fake_api):
    fake_api([Exception(OVERLOAD_MSG), "본문"])
    msgs = []
    _generate(model="gemini-3.6-flash", progress=msgs.append)
    assert any("붐벼" in m for m in msgs)
