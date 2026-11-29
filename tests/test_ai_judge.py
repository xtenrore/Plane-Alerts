"""Tests for the optional AI verification cascade."""

from unittest.mock import AsyncMock

import pytest

from app.aircraft.ai_judge import AIJudge
from app.config import settings


def _clear_extra_ai_keys(monkeypatch):
    monkeypatch.setattr(settings, "gemini_api_key_2", "")
    monkeypatch.setattr(settings, "groq_key", "")
    monkeypatch.setattr(settings, "groq_key_2", "")


def test_ai_judge_uses_configured_gemini_models(monkeypatch):
    monkeypatch.setattr(settings, "gemini_api_key", "test-key")
    monkeypatch.setattr(settings, "gemini_model_primary", "gemini-primary")
    monkeypatch.setattr(settings, "gemini_model_secondary", "gemini-secondary")
    monkeypatch.setattr(settings, "groq_api_key", "")
    _clear_extra_ai_keys(monkeypatch)

    judge = AIJudge()
    judge.initialize()

    assert [model.model_id for model in judge._models] == [
        "gemini-primary",
        "gemini-secondary",
    ]
    assert judge.can_call() is True


def test_ai_judge_loads_two_gemini_and_two_groq_keys(monkeypatch):
    monkeypatch.setattr(settings, "gemini_api_key", "gemini-one")
    monkeypatch.setattr(settings, "gemini_api_key_2", "gemini-two")
    monkeypatch.setattr(settings, "gemini_model_primary", "gemini-primary")
    monkeypatch.setattr(settings, "gemini_model_secondary", "")
    monkeypatch.setattr(settings, "groq_key", "groq-one")
    monkeypatch.setattr(settings, "groq_key_2", "groq-two")
    monkeypatch.setattr(settings, "groq_api_key", "")
    monkeypatch.setattr(settings, "groq_model", "groq-model")

    judge = AIJudge()
    judge.initialize()

    report = judge.get_usage_report()
    assert [item["label"] for item in report["keys"]["gemini"]] == [
        "GEMINI_API_KEY",
        "GEMINI_API_KEY_2",
    ]
    assert [item["label"] for item in report["keys"]["groq"]] == [
        "GROQ_KEY",
        "GROQ_KEY_2",
    ]
    assert [model.provider for model in judge._models] == ["gemini", "groq"]


@pytest.mark.asyncio
async def test_conflict_result_is_strictly_normalized(monkeypatch):
    monkeypatch.setattr(settings, "gemini_api_key", "test-key")
    monkeypatch.setattr(settings, "gemini_model_primary", "gemini-primary")
    monkeypatch.setattr(settings, "gemini_model_secondary", "")
    monkeypatch.setattr(settings, "groq_api_key", "")
    _clear_extra_ai_keys(monkeypatch)

    judge = AIJudge()
    judge.initialize()
    judge._call_ai = AsyncMock(return_value="REAL\nextra text")

    result = await judge.judge_conflict(
        icao24="abc123",
        aircraft_type="B738",
        lat=41.0,
        lon=29.0,
        providers_reporting=["adsb.lol", "adsb.fi"],
        providers_missing=[],
        user_lat=41.01,
        user_lon=29.01,
        radius_km=15.0,
    )

    assert result == "REAL"


def test_default_ai_models_prefer_gemini4_neon_hydrogen_and_groq_gpt_oss_120b() -> None:
    from app.config import Settings

    fresh = Settings(_env_file=None)
    assert fresh.gemini_model_primary == "gemini-4-neon"
    assert fresh.gemini_model_secondary == "gemini-4-hydrogen"
    assert fresh.gemini_photo_model == "gemini-4-neon"
    assert fresh.gemini_photo_fallback_model == "gemini-4-hydrogen"
    assert fresh.groq_model == "openai/gpt-oss-120b"


def test_is_model_tier_unavailable_distinguishes_tier_blocks_from_normal_429() -> None:
    from app.ai_keys import is_model_tier_unavailable

    assert is_model_tier_unavailable(404, "model not found") is True
    assert is_model_tier_unavailable(429, "Quota exceeded for metric free_tier_requests, limit: 0") is True
    assert is_model_tier_unavailable(403, "Model requires a paid tier billing account") is True
    assert is_model_tier_unavailable(429, "Resource has been exhausted (try again in 10s)") is False
    assert is_model_tier_unavailable(401, "API key not valid") is False


@pytest.mark.asyncio
async def test_ai_judge_falls_back_from_neon_to_hydrogen_without_poisoning_key(monkeypatch) -> None:
    import httpx

    monkeypatch.setattr(settings, "gemini_api_key", "free-tier-key")
    monkeypatch.setattr(settings, "gemini_model_primary", "gemini-4-neon")
    monkeypatch.setattr(settings, "gemini_model_secondary", "gemini-4-hydrogen")
    monkeypatch.setattr(settings, "groq_api_key", "")
    _clear_extra_ai_keys(monkeypatch)

    seen_urls: list[str] = []

    async def fake_post(self: httpx.AsyncClient, url: str, headers=None, json=None, **kwargs):
        seen_urls.append(url)
        req = httpx.Request("POST", url)
        if "gemini-4-neon" in url:
            return httpx.Response(
                429,
                text='{"error":{"message":"Quota exceeded for free_tier, limit: 0"}}',
                request=req,
            )
        if "gemini-4-hydrogen" in url:
            assert json["generationConfig"]["thinkingConfig"]["thinkingLevel"] == "LOW"
            assert json["generationConfig"]["maxOutputTokens"] >= 512
            return httpx.Response(
                200,
                json={"candidates": [{"content": {"parts": [{"text": "REAL"}]}}]},
                request=req,
            )
        raise AssertionError(f"Unexpected URL: {url}")

    monkeypatch.setattr(httpx.AsyncClient, "post", fake_post)

    judge = AIJudge()
    judge.initialize()
    verdict = await judge._call_ai("Is this real?")

    assert verdict == "REAL"
    assert any("gemini-4-neon" in u for u in seen_urls)
    assert any("gemini-4-hydrogen" in u for u in seen_urls)
    # The key itself must remain available (not cooled down) after neon's tier-unavailable 429
    assert judge._gemini_keys.candidates()

