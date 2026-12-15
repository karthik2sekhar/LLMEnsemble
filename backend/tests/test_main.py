"""
Unit tests for the LLM Ensemble backend.
"""

import pytest
import asyncio
from datetime import datetime
from unittest.mock import Mock, patch, AsyncMock

from app.config import Settings, ModelConfig, get_settings, unique_models
from app.schemas import (
    EnsembleRequest,
    ModelResponse,
    TokenUsage,
    CacheStatus,
)
from app.utils.cache import CacheManager, RateLimiter
from app.utils.redis_cache import RedisCache
from app.services.llm_service import LLMService
from app.services.synthesis_service import SynthesisService


class TestModelConfig:
    """Tests for ModelConfig class."""
    
    def test_get_cost_known_model(self):
        """Test cost calculation for known models."""
        cost = ModelConfig.get_cost("gpt-6-luna", input_tokens=1000, output_tokens=500)
        expected = (1000 * 0.0001 / 1000) + (500 * 0.0005 / 1000)
        assert cost == pytest.approx(expected)
    
    def test_get_cost_unknown_model(self):
        """Test cost calculation for unknown models returns 0."""
        cost = ModelConfig.get_cost("unknown-model", input_tokens=1000, output_tokens=500)
        assert cost == 0.0
    
    def test_get_available_models(self):
        """Every configured model is listed exactly once, with its own pricing.

        Compares against ModelConfig.COSTS rather than a hard-coded count so
        adding a model doesn't break this test.
        """
        models = ModelConfig.get_available_models()
        model_ids = [m["id"] for m in models]

        assert sorted(model_ids) == sorted(ModelConfig.COSTS.keys())
        assert len(model_ids) == len(set(model_ids))
        # Every model the app is configured to use must be offered
        settings = Settings()
        for required in (*settings.tiered_ensemble_models, settings.synthesis_model):
            assert required in model_ids

        for m in models:
            assert m["cost_per_1k_input"] == ModelConfig.COSTS[m["id"]]["input"]
            assert m["cost_per_1k_output"] == ModelConfig.COSTS[m["id"]]["output"]

    def test_every_model_has_complete_metadata(self):
        """A model added to COSTS must also get a description and token limit.

        get_available_models() silently falls back to "" / 128000 when these
        are missing, so the omission would otherwise go unnoticed.
        """
        for model_id in ModelConfig.COSTS:
            assert ModelConfig.DESCRIPTIONS.get(model_id), f"{model_id} missing description"
            assert model_id in ModelConfig.TOKEN_LIMITS, f"{model_id} missing token limit"


class TestSettings:
    """Tests for Settings configuration."""
    
    def test_default_settings(self):
        """Test default settings values."""
        with patch.dict("os.environ", {}, clear=True):
            settings = Settings()
            assert settings.port == 8000
            assert settings.debug == False
            assert settings.cache_enabled == True
            assert settings.max_question_length == 5000
    
    def test_cors_origins_list(self):
        """Test CORS origins parsing."""
        with patch.dict("os.environ", {"CORS_ORIGINS": "http://a.com,http://b.com"}):
            settings = Settings()
            origins = settings.cors_origins_list
            assert len(origins) == 2
            assert "http://a.com" in origins
    
    def test_validate_api_key_empty(self):
        """Test API key validation with empty key."""
        with patch.dict("os.environ", {"OPENAI_API_KEY": ""}):
            settings = Settings()
            assert settings.validate_api_key() == False
    
    def test_validate_api_key_present(self):
        """Test API key validation with valid key."""
        with patch.dict("os.environ", {"OPENAI_API_KEY": "sk-test123"}):
            settings = Settings()
            assert settings.validate_api_key() == True


class TestEnsembleRequest:
    """Tests for EnsembleRequest validation."""
    
    def test_valid_request(self):
        """Test valid request creation."""
        request = EnsembleRequest(question="What is AI?")
        assert request.question == "What is AI?"
        assert request.models is None
        assert request.max_tokens == 2000
    
    def test_question_whitespace_stripped(self):
        """Test that question whitespace is stripped."""
        request = EnsembleRequest(question="  What is AI?  ")
        assert request.question == "What is AI?"
    
    def test_empty_question_rejected(self):
        """Test that empty questions are rejected."""
        with pytest.raises(ValueError):
            EnsembleRequest(question="")
    
    def test_whitespace_only_question_rejected(self):
        """Test that whitespace-only questions are rejected."""
        with pytest.raises(ValueError):
            EnsembleRequest(question="   ")
    
    def test_question_max_length(self):
        """Test question max length validation."""
        with pytest.raises(ValueError):
            EnsembleRequest(question="a" * 5001)


class TestCacheManager:
    """Tests for CacheManager."""
    
    def test_set_and_get(self):
        """Test basic set and get operations."""
        cache = CacheManager(default_ttl=60)
        cache.set("key1", "value1")
        assert cache.get("key1") == "value1"
    
    def test_get_missing_key(self):
        """Test getting a missing key returns None."""
        cache = CacheManager()
        assert cache.get("nonexistent") is None
    
    def test_expired_entry(self):
        """Test that expired entries return None."""
        cache = CacheManager(default_ttl=0)  # Immediate expiry
        cache.set("key1", "value1")
        # Entry expires immediately
        import time
        time.sleep(0.01)
        assert cache.get("key1") is None
    
    def test_explicit_zero_ttl_is_respected(self):
        """An explicit ttl=0 must expire immediately, not fall back to the default.

        Regression: `ttl or default_ttl` treated 0 as "not provided", so the
        entry silently lived for the full default TTL (24h).
        """
        cache = CacheManager(default_ttl=86400)
        cache.set("key1", "value1", ttl=0)
        import time
        time.sleep(0.01)
        assert cache.get("key1") is None

    def test_omitted_ttl_uses_default(self):
        """When ttl is not passed, the default TTL applies."""
        cache = CacheManager(default_ttl=86400)
        cache.set("key1", "value1")
        assert cache.get("key1") == "value1"

    def test_generate_key(self):
        """Test cache key generation."""
        cache = CacheManager()
        key1 = cache.generate_key("model1", "question1", 100)
        key2 = cache.generate_key("model1", "question1", 100)
        key3 = cache.generate_key("model1", "question2", 100)
        
        assert key1 == key2  # Same inputs = same key
        assert key1 != key3  # Different inputs = different key
    
    def test_delete(self):
        """Test deleting a cache entry."""
        cache = CacheManager()
        cache.set("key1", "value1")
        assert cache.delete("key1") == True
        assert cache.get("key1") is None
        assert cache.delete("key1") == False  # Already deleted
    
    def test_clear(self):
        """Test clearing the cache."""
        cache = CacheManager()
        cache.set("key1", "value1")
        cache.set("key2", "value2")
        cache.clear()
        assert cache.get("key1") is None
        assert cache.get("key2") is None


@pytest.mark.asyncio
class TestRedisCacheTTL:
    """TTL handling for RedisCache (same `ttl or default` regression as CacheManager)."""

    async def test_explicit_zero_ttl_not_stored_in_memory(self):
        """ttl=0 in the in-memory fallback must not keep the value around."""
        cache = RedisCache(default_ttl=86400)
        assert await cache.set("key1", "value1", ttl=0) is True
        assert await cache.get("key1") is None

    async def test_explicit_zero_ttl_never_calls_setex(self):
        """With Redis, ttl=0 must not reach SETEX (Redis rejects expiry <= 0)."""
        cache = RedisCache(default_ttl=86400)
        cache._use_redis = True
        cache._redis_client = AsyncMock()

        assert await cache.set("key1", "value1", ttl=0) is True
        cache._redis_client.setex.assert_not_called()
        cache._redis_client.delete.assert_awaited_once_with("key1")

    async def test_omitted_ttl_uses_default_with_redis(self):
        """When ttl is not passed, SETEX receives the default TTL."""
        cache = RedisCache(default_ttl=86400)
        cache._use_redis = True
        cache._redis_client = AsyncMock()

        await cache.set("key1", "value1")
        args = cache._redis_client.setex.await_args.args
        assert args[0] == "key1"
        assert args[1] == 86400


class TestRateLimiter:
    """Tests for RateLimiter."""
    
    def test_allows_under_limit(self):
        """Test that requests under limit are allowed."""
        limiter = RateLimiter(max_requests=5, window_seconds=60)
        for _ in range(5):
            assert limiter.is_allowed("client1") == True
    
    def test_blocks_over_limit(self):
        """Test that requests over limit are blocked."""
        limiter = RateLimiter(max_requests=2, window_seconds=60)
        assert limiter.is_allowed("client1") == True
        assert limiter.is_allowed("client1") == True
        assert limiter.is_allowed("client1") == False
    
    def test_separate_clients(self):
        """Test that different clients have separate limits."""
        limiter = RateLimiter(max_requests=1, window_seconds=60)
        assert limiter.is_allowed("client1") == True
        assert limiter.is_allowed("client2") == True
        assert limiter.is_allowed("client1") == False
    
    def test_get_remaining(self):
        """Test getting remaining requests."""
        limiter = RateLimiter(max_requests=5, window_seconds=60)
        assert limiter.get_remaining("client1") == 5
        limiter.is_allowed("client1")
        assert limiter.get_remaining("client1") == 4
    
    def test_reset(self):
        """Test resetting a client's rate limit."""
        limiter = RateLimiter(max_requests=1, window_seconds=60)
        limiter.is_allowed("client1")
        assert limiter.is_allowed("client1") == False
        limiter.reset("client1")
        assert limiter.is_allowed("client1") == True


class TestModelResponse:
    """Tests for ModelResponse schema."""
    
    def test_create_success_response(self):
        """Test creating a successful model response."""
        response = ModelResponse(
            model_name="gpt-6-luna",
            response_text="Test response",
            tokens_used=TokenUsage(prompt_tokens=10, completion_tokens=20, total_tokens=30),
            cost_estimate=0.001,
            response_time_seconds=1.5,
            timestamp=datetime.utcnow(),
            cache_status=CacheStatus.MISS,
            success=True,
        )
        assert response.model_name == "gpt-6-luna"
        assert response.success == True
        assert response.error is None
    
    def test_create_error_response(self):
        """Test creating an error model response."""
        response = ModelResponse(
            model_name="gpt-6-luna",
            response_text="",
            tokens_used=TokenUsage(),
            cost_estimate=0.0,
            response_time_seconds=0.5,
            timestamp=datetime.utcnow(),
            cache_status=CacheStatus.MISS,
            success=False,
            error="API timeout",
        )
        assert response.success == False
        assert response.error == "API timeout"


# Async tests
@pytest.mark.asyncio
class TestLLMServiceAsync:
    """Async tests for LLM Service."""
    
    async def test_call_model_without_client(self):
        """Test calling model when client is not initialized."""
        service = LLMService()
        service.client = None  # Simulate no API key
        
        response = await service.call_model("gpt-6-luna", "Test question")
        
        assert response.success == False
        assert "not initialized" in response.error.lower()
    
    @patch("app.services.llm_service.AsyncOpenAI")
    async def test_call_models_parallel(self, mock_openai):
        """Test parallel model calls."""
        # Setup mock
        mock_client = AsyncMock()
        mock_response = Mock()
        mock_response.choices = [Mock(message=Mock(content="Test response"))]
        mock_response.usage = Mock(prompt_tokens=10, completion_tokens=20, total_tokens=30)
        mock_client.chat.completions.create = AsyncMock(return_value=mock_response)
        
        service = LLMService()
        service.client = mock_client
        
        responses = await service.call_models_parallel(
            models=["gpt-5.6-sol", "gpt-6-luna"],
            question="Test question",
            use_cache=False,
        )

        assert len(responses) == 2

    @pytest.mark.parametrize("model", ["gpt-6-luna", "gpt-5.6-sol", "gpt-5.2"])
    async def test_call_model_sends_max_completion_tokens(self, model):
        """Every model gets max_completion_tokens, never the deprecated max_tokens.

        Regression: only names starting with "gpt-5" got max_completion_tokens,
        so gpt-6-luna would have been sent max_tokens.
        """
        mock_response = Mock()
        mock_response.choices = [Mock(message=Mock(content="ok"))]
        mock_response.usage = Mock(prompt_tokens=1, completion_tokens=1, total_tokens=2)
        service = LLMService()
        service.client = AsyncMock()
        service.client.chat.completions.create = AsyncMock(return_value=mock_response)

        await service.call_model(model, "Q", max_tokens=123, use_cache=False)

        kwargs = service.client.chat.completions.create.await_args.kwargs
        assert kwargs["max_completion_tokens"] == 123
        assert "max_tokens" not in kwargs


class TestUniqueModels:
    """unique_models() collapses roles that share a model."""

    def test_preserves_order_and_drops_duplicates(self):
        assert unique_models("a", "b", "a", "c", "b") == ["a", "b", "c"]

    def test_drops_blank_entries(self):
        assert unique_models("a", "", None, "b") == ["a", "b"]

    def test_default_models_list_deduplicates_env_value(self):
        with patch.dict("os.environ", {"DEFAULT_MODELS": "m1, m2,m1,,m3"}):
            assert Settings().default_models_list == ["m1", "m2", "m3"]

    def test_tier_models_overridable_from_env(self):
        """Swapping a model is a config change: MODEL_* env vars take effect."""
        env = {"MODEL_FAST": "f", "MODEL_BALANCED": "b", "MODEL_POWERFUL": "p"}
        with patch.dict("os.environ", env):
            assert Settings().tiered_ensemble_models == ["p", "b", "f"]


# Run tests with: pytest tests/test_main.py -v
if __name__ == "__main__":
    pytest.main([__file__, "-v"])
