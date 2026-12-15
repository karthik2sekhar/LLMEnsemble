"""
Contract tests: every mode, through the real OpenAI SDK, against a fake HTTP API
that enforces the parameter rules measured on the live API (2026-12-15).
"""

import ast
import json
from pathlib import Path

import httpx
import pytest
from openai import AsyncOpenAI

from app.config import ModelConfig
from app.main import app
from app.services.llm_service import llm_service
from app.services.perplexity_service import perplexity_service
from app.services.router_service import router_service
from app.services.search_service import search_service
from app.services.streaming_time_travel import streaming_time_travel_service
from app.services.synthesis_service import synthesis_service
from app.services.time_travel_service import time_travel_service
from app.services.time_travel_service_optimized import (
    CircuitBreaker,
    optimized_time_travel_service,
)
from app.utils.cache import cache_manager, rate_limiter
from app.utils.completions import AllModelsFailedError

NEEDS_EFFORT_NONE = {"gpt-6-luna", "gpt-5.6-sol"}
TEMPORAL_QUESTION = "What are the latest AI models?"


class FakeOpenAI:
    def __init__(self):
        self.requests = []
        self.complexity = "simple"
        self.empty = lambda body: False
        self.reject_all = False

    def __call__(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        self.requests.append(body)
        model, effort = body["model"], body.get("reasoning_effort")
        bad_temperature = (
            model in NEEDS_EFFORT_NONE and body.get("temperature", 1) != 1 and effort != "none"
        )
        if self.reject_all or bad_temperature:
            return httpx.Response(400, json={"error": {
                "message": "Unsupported value", "type": "invalid_request_error",
                "code": "unsupported_value", "param": "temperature",
            }})

        system = body["messages"][0]["content"]
        if "query classifier" in system:
            text = json.dumps({"complexity": self.complexity})
        elif "Format as JSON with keys" in system:
            text = json.dumps({"narrative": "It changed.", "insights": ["Growth"]})
        elif "NARRATIVE:" in system:
            text = "NARRATIVE: It changed.\n\nVELOCITY: fast"
        else:
            # Distinct per request, so time-travel doesn't see identical answers
            text = " ".join(f"word{len(self.requests)}x{i}" for i in range(20))
        empty = self.empty(body)
        return httpx.Response(200, json={
            "id": "x", "object": "chat.completion", "created": 0, "model": model,
            "choices": [{
                "index": 0,
                "finish_reason": "length" if empty else "stop",
                "message": {"role": "assistant", "content": "" if empty else text},
            }],
            "usage": {"prompt_tokens": 10, "completion_tokens": 10, "total_tokens": 20},
        })


@pytest.fixture
def fake(monkeypatch):
    api = FakeOpenAI()
    client = AsyncOpenAI(
        api_key="sk-test-not-real",
        max_retries=0,
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(api)),
    )
    for service in (llm_service, synthesis_service, router_service,
                    streaming_time_travel_service, time_travel_service):
        monkeypatch.setattr(service, "client", client)
    optimized = optimized_time_travel_service.optimized_client
    monkeypatch.setattr(optimized, "client", client)
    monkeypatch.setattr(optimized, "circuit_breaker", CircuitBreaker(name="test"))
    monkeypatch.setattr(llm_service.settings, "max_retries", 1)
    for search in (perplexity_service, search_service):
        monkeypatch.setattr(search, "is_configured", lambda: False)
    for service in (time_travel_service, optimized_time_travel_service):
        monkeypatch.setattr(service, "_cache", {})
    cache_manager.clear()
    rate_limiter.clear()
    router_service.clear_classification_cache()
    return api


async def post(path: str, **body) -> httpx.Response:
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        return await client.post(f"/api/{path}", json=body)


async def stream_events() -> list:
    response = await post("time-travel-stream", question="How has tourism in France changed?")
    return [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")]


class TestRequestParameters:
    def test_every_model_has_a_reasoning_effort(self):
        assert set(ModelConfig.REASONING_EFFORT) == set(ModelConfig.COSTS)

    def test_unknown_model_gets_no_reasoning_effort(self):
        assert ModelConfig.request_options("some-older-model") == {}

    def test_every_call_site_uses_the_helpers(self):
        """A new create() call must not forget request_options or extract_text."""
        for path in (Path(__file__).parent.parent / "app").rglob("*.py"):
            source = path.read_text(encoding="utf-8")
            if path.name != "completions.py":
                assert ".message.content" not in source, f"{path.name}: use extract_text()"
            for node in ast.walk(ast.parse(source)):
                if not isinstance(node, ast.Call):
                    continue
                if not (ast.get_source_segment(source, node.func) or "").endswith("completions.create"):
                    continue
                call = ast.get_source_segment(source, node)
                # Either inline, or via a completion_params dict built in the same file
                built = "**completion_params" in call and "**ModelConfig.request_options(" in source
                assert built or "request_options(" in call, f"{path.name}:{node.lineno}"


class TestAllModesWork:
    @pytest.mark.parametrize("complexity,models", [
        ("simple", {"gpt-6-luna"}),
        ("moderate", {"gpt-6-luna"}),
        ("complex", {"gpt-5.6-sol", "gpt-6-luna"}),
    ])
    async def test_smart_route(self, fake, complexity, models):
        fake.complexity = complexity
        response = await post("route-and-answer", question="How do magnets work?")

        assert response.status_code == 200
        data = response.json()
        assert data["classification"]["complexity"] == complexity
        assert set(data["models_used"]) == models
        assert all(r["success"] for r in data["individual_responses"])
        assert all(r["reasoning_effort"] == "none" for r in fake.requests)

    async def test_full_ensemble(self, fake):
        response = await post("ensemble", question="How do magnets work?")

        data = response.json()
        assert len(data["model_responses"]) == 3
        assert all(r["success"] for r in data["model_responses"])
        assert not data["synthesis"]["synthesized_answer"].startswith("*Note")

    async def test_time_travel_stream(self, fake):
        done = (await stream_events())[-1]

        assert done["success"] is True
        assert all(s["success"] for s in done["snapshots"])
        assert done["narrative"] == "It changed."

    async def test_time_travel_batch(self, fake):
        response = await post("time-travel", question=TEMPORAL_QUESTION)

        assert response.status_code == 200
        assert response.json()["evolution_narrative"] == "It changed."

    async def test_time_travel_original_service(self, fake):
        result = await time_travel_service.generate_time_travel_answer(TEMPORAL_QUESTION)

        assert all(s.success for s in result.snapshots)
        assert result.evolution_narrative == "It changed."


class TestEmptyAnswers:
    async def test_empty_answer_fails_without_retry_or_caching(self, fake, monkeypatch):
        monkeypatch.setattr(llm_service.settings, "max_retries", 3)
        fake.empty = lambda body: True
        first = await llm_service.call_model("gpt-6-luna", "Q")
        assert first.success is False
        assert "no text" in first.error
        assert len(fake.requests) == 1

        fake.empty = lambda body: False
        second = await llm_service.call_model("gpt-6-luna", "Q")
        assert second.success is True
        assert second.cache_status.value == "miss"

    async def test_empty_classification_is_not_cached(self, fake):
        fake.empty = lambda body: True
        await router_service.classify_query("Q")
        fake.empty = lambda body: False

        classification, _, _ = await router_service.classify_query("Q")
        assert classification.complexity.value == "simple"

    @pytest.mark.parametrize("path", ["route-and-answer", "ensemble"])
    async def test_failed_synthesis_shows_a_real_answer(self, fake, path):
        fake.complexity = "complex"
        fake.empty = lambda body: "synthesizing" in body["messages"][0]["content"]
        data = (await post(path, question="How do magnets work?")).json()

        answer = data["synthesis"]["synthesized_answer"]
        assert answer.startswith("*Note: Synthesis was unavailable")
        assert "gpt-5.6-sol" in answer
        assert "word" in answer
        assert data["synthesis"]["cost_estimate"] == 0


class TestTotalFailure:
    @pytest.mark.parametrize("path", ["route-and-answer", "ensemble", "time-travel"])
    async def test_returns_503(self, fake, path):
        fake.reject_all = True
        response = await post(path, question=TEMPORAL_QUESTION)

        assert response.status_code == 503
        assert "failed" in response.json()["detail"]

    async def test_stream_reports_failure_and_skips_narrative(self, fake):
        fake.empty = lambda body: True
        events = await stream_events()

        assert events[-1]["success"] is False
        assert events[-2]["type"] == "error" and events[-2]["recoverable"] is False
        assert len(fake.requests) == 4  # snapshots only

    async def test_original_service_raises(self, fake):
        fake.reject_all = True
        with pytest.raises(AllModelsFailedError):
            await time_travel_service.generate_time_travel_answer(TEMPORAL_QUESTION)

    @pytest.mark.parametrize("service", [time_travel_service, optimized_time_travel_service])
    async def test_partial_time_travel_is_shown_but_not_cached(self, fake, service):
        fake.empty = lambda body: len(fake.requests) == 1
        result = await service.generate_time_travel_answer(TEMPORAL_QUESTION)

        assert result.is_eligible
        assert [s.success for s in result.snapshots].count(False) == 1
        assert service._cache == {}
