"""
Tests for the Query Router Service.
Tests classification, routing decisions, and cost calculations.
"""

import pytest
from unittest.mock import AsyncMock, MagicMock, patch
from datetime import datetime

import re
from pathlib import Path

from app.config import Settings, ModelConfig
from app.services.router_service import RouterService, router_service, detect_temporal_query
from app.schemas import (
    QueryClassification, RoutingDecision, CostBreakdown,
    ComplexityLevel, QueryIntent, QueryDomain,
    ModelResponse, TokenUsage, CacheStatus, TemporalScope,
    TemporalDetectionResult,
)


def _response(model_name: str) -> ModelResponse:
    return ModelResponse(
        model_name=model_name,
        response_text=f"answer from {model_name}",
        tokens_used=TokenUsage(),
        cost_estimate=0.0,
        response_time_seconds=1.0,
        timestamp=datetime.utcnow(),
        cache_status=CacheStatus.MISS,
        success=True,
    )


class TestTemporalDetection:
    """Test keyword/year-based temporal query detection."""

    @pytest.mark.parametrize("question", [
        "May I ask what photosynthesis is?",
        "Explain the march of progress in science",
        "Who wrote the novel August?",
        "What does the word june mean in Latin?",
    ])
    def test_month_words_alone_are_not_temporal(self, question):
        """A month word without a recent year must not flag the query as temporal.

        Regression: the month regex lacked a group, so `|` split it into
        separate alternatives and any lone month word matched.
        """
        result = detect_temporal_query(question)

        assert result.is_temporal is False
        assert result.temporal_scope == TemporalScope.EVERGREEN

    @pytest.mark.parametrize("question", [
        "What happened in March 2025?",
        "Summarize the news from december of 2024",
    ])
    def test_month_with_recent_year_is_temporal(self, question):
        """A month followed by a recent year is still detected."""
        result = detect_temporal_query(question)

        assert result.is_temporal is True
        assert any("202" in kw for kw in result.detected_keywords)

    def test_timeless_question_is_not_temporal(self):
        """Plain factual questions stay evergreen."""
        result = detect_temporal_query("What is photosynthesis?")

        assert result.is_temporal is False
        assert result.temporal_scope == TemporalScope.EVERGREEN

    def test_temporal_keyword_is_detected(self):
        """Explicit temporal keywords still trigger detection."""
        result = detect_temporal_query("What are the latest AI models?")

        assert result.is_temporal is True
        assert "latest" in result.detected_keywords


class TestQueryClassification:
    """Test query classification functionality."""
    
    @pytest.fixture
    def router(self):
        """Create a router service instance."""
        return RouterService()
    
    def test_default_classification(self, router):
        """Test default classification returns expected values."""
        classification = router._default_classification()
        
        assert classification.complexity == ComplexityLevel.MODERATE
        assert classification.intent == QueryIntent.FACTUAL
        assert classification.domain == QueryDomain.GENERAL
        assert classification.confidence == 0.5
        assert classification.recommended_models == router.models_for_complexity(ComplexityLevel.MODERATE)
    
    def test_cache_key_generation(self, router):
        """Test cache key generation is consistent."""
        question = "What is Python?"
        key1 = router._get_cache_key(question)
        key2 = router._get_cache_key(question)
        key3 = router._get_cache_key("  What is Python?  ")  # With whitespace
        
        assert key1 == key2
        assert key1 == key3  # Should normalize whitespace
    
    def test_cache_key_different_questions(self, router):
        """Test cache keys are different for different questions."""
        key1 = router._get_cache_key("What is Python?")
        key2 = router._get_cache_key("What is JavaScript?")
        
        assert key1 != key2


def _classification(complexity: ComplexityLevel) -> QueryClassification:
    """Build a classification; recommended_models is informational only."""
    return QueryClassification(
        complexity=complexity,
        intent=QueryIntent.FACTUAL,
        domain=QueryDomain.GENERAL,
        requires_search=False,
        recommended_models=[],
        reasoning="test",
        confidence=0.9,
    )


def _temporal_hint() -> TemporalDetectionResult:
    return TemporalDetectionResult(
        is_temporal=True,
        temporal_scope=TemporalScope.CURRENT,
        requires_current_data=False,
    )


class TestRoutingDecision:
    """Routing logic, using three distinct placeholder tier models.

    Placeholder IDs keep these tests about routing behaviour rather than about
    whichever real models happen to be configured today.
    """

    @pytest.fixture
    def router(self):
        """Router with three distinct tier models."""
        router = RouterService()
        router.settings = Settings(
            model_fast="fast-model",
            model_balanced="balanced-model",
            model_powerful="powerful-model",
            synthesis_model="synth-model",
        )
        return router

    def test_simple_routing(self, router):
        """Simple queries use only the fast-tier model, no synthesis."""
        decision = router.determine_execution_path(_classification(ComplexityLevel.SIMPLE))

        assert decision.models_to_use == ["fast-model"]
        assert decision.use_synthesis == False
        assert decision.synthesis_model is None

    def test_moderate_routing(self, router):
        """Moderate queries use fast + balanced tiers, no synthesis."""
        decision = router.determine_execution_path(_classification(ComplexityLevel.MODERATE))

        assert decision.models_to_use == ["fast-model", "balanced-model"]
        assert decision.use_synthesis == False

    def test_complex_routing(self, router):
        """Complex queries use every tier, strongest first, with synthesis."""
        decision = router.determine_execution_path(_classification(ComplexityLevel.COMPLEX))

        assert decision.models_to_use == ["powerful-model", "balanced-model", "fast-model"]
        assert decision.use_synthesis == True
        assert decision.synthesis_model == "synth-model"

    def test_override_models(self, router):
        """Test model override functionality."""
        decision = router.determine_execution_path(
            _classification(ComplexityLevel.SIMPLE),
            override_models=["model-a", "model-b"]
        )

        assert decision.models_to_use == ["model-a", "model-b"]
        assert "override" in decision.routing_rationale.lower()

    def test_override_list_not_mutated_by_temporal_routing(self, router):
        """Temporal routing must not append to the caller's override list."""
        override = ["model-a"]
        decision = router.determine_execution_path(
            _classification(ComplexityLevel.SIMPLE),
            override_models=override,
            temporal_detection=_temporal_hint(),
        )

        assert override == ["model-a"]
        assert len(decision.models_to_use) >= 2

    def test_force_synthesis(self, router):
        """Test force synthesis functionality."""
        decision = router.determine_execution_path(
            _classification(ComplexityLevel.SIMPLE),
            override_models=["model-a", "model-b"],
            force_synthesis=True
        )

        assert decision.use_synthesis == True

    def test_pick_best_response_prefers_strongest_tier(self, router):
        """The strongest tier's answer wins regardless of response order.

        Regression: the old loop only broke out of the inner loop, so the
        *lowest*-priority model that responded was chosen.
        """
        responses = [
            _response("fast-model"),
            _response("powerful-model"),
            _response("balanced-model"),
        ]
        assert router._pick_best_response(responses).model_name == "powerful-model"

    def test_pick_best_response_falls_back_to_first(self, router):
        """If no tier model responded (e.g. manual override), use the first response."""
        responses = [_response("model-a"), _response("model-b")]
        assert router._pick_best_response(responses).model_name == "model-a"


class TestRoutingWithSharedTierModel:
    """Roles that share a model (today fast == balanced == gpt-6-luna)."""

    @pytest.fixture
    def router(self):
        router = RouterService()
        router.settings = Settings(
            model_fast="shared-model",
            model_balanced="shared-model",
            model_powerful="powerful-model",
        )
        return router

    def test_moderate_does_not_call_same_model_twice(self, router):
        decision = router.determine_execution_path(_classification(ComplexityLevel.MODERATE))
        assert decision.models_to_use == ["shared-model"]

    def test_complex_deduplicates_models(self, router):
        decision = router.determine_execution_path(_classification(ComplexityLevel.COMPLEX))
        assert decision.models_to_use == ["powerful-model", "shared-model"]

    def test_temporal_query_still_gets_two_distinct_models(self, router):
        """Temporal queries need >= 2 models; with fast == balanced the router
        must reach for the powerful tier instead of adding a duplicate."""
        decision = router.determine_execution_path(
            _classification(ComplexityLevel.MODERATE),
            temporal_detection=_temporal_hint(),
        )
        assert decision.models_to_use == ["shared-model", "powerful-model"]


class TestConfiguredModels:
    """Every model the app is configured to call must be known to ModelConfig,
    otherwise its cost silently reports as $0 and it is missing from /api/models."""

    def test_all_configured_models_have_pricing(self):
        s = Settings()
        configured = {
            s.model_fast, s.model_balanced, s.model_powerful, s.synthesis_model,
            *s.default_models_list,
        }
        unknown = configured - set(ModelConfig.COSTS)
        assert not unknown, f"Configured models missing from ModelConfig.COSTS: {unknown}"

    def test_no_hard_coded_model_ids_outside_config(self):
        """Model IDs belong in config.py so a model swap is a config change.

        Flags quoted IDs like "gpt-4o" in app code (comments and prose such as
        "GPT-4 Turbo" in time-travel labels are fine).
        """
        app_dir = Path(__file__).resolve().parent.parent / "app"
        pattern = re.compile(r"""["'](gpt-|o\d-|chatgpt-)[\w.-]*["']""")
        offenders = []
        for path in app_dir.rglob("*.py"):
            if path.name == "config.py":
                continue
            for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                if line.lstrip().startswith("#"):
                    continue
                if pattern.search(line):
                    offenders.append(f"{path.relative_to(app_dir)}:{lineno}: {line.strip()}")
        assert not offenders, "Hard-coded model IDs:\n" + "\n".join(offenders)


class TestCostCalculation:
    """Test cost calculation functionality."""
    
    @pytest.fixture
    def router(self):
        """Create a router service instance."""
        return RouterService()
    
    def test_cost_calculation(self, router):
        """Test cost calculation for model call."""
        token_usage = TokenUsage(
            prompt_tokens=1000,
            completion_tokens=500,
            total_tokens=1500
        )
        
        cost = router._calculate_cost("gpt-6-luna", token_usage)

        # gpt-6-luna: $0.0001 input, $0.0005 output per 1K tokens
        expected_cost = (1000 * 0.0001 / 1000) + (500 * 0.0005 / 1000)
        assert abs(cost - expected_cost) < 1e-9
    
    def test_cost_calculation_unknown_model(self, router):
        """Test cost calculation for unknown model returns 0."""
        token_usage = TokenUsage(
            prompt_tokens=1000,
            completion_tokens=500,
            total_tokens=1500
        )
        
        cost = router._calculate_cost("unknown-model", token_usage)
        assert cost == 0.0
    
    def test_cost_breakdown_calculation(self, router):
        """Test cost breakdown calculation."""
        model_responses = [
            ModelResponse(
                model_name="gpt-6-luna",
                response_text="Test response",
                tokens_used=TokenUsage(prompt_tokens=500, completion_tokens=500, total_tokens=1000),
                cost_estimate=0.001,
                response_time_seconds=1.0,
                timestamp=datetime.utcnow(),
                cache_status=CacheStatus.MISS,
                success=True
            ),
            ModelResponse(
                model_name="gpt-5.6-sol",
                response_text="Test response",
                tokens_used=TokenUsage(prompt_tokens=500, completion_tokens=500, total_tokens=1000),
                cost_estimate=0.01,
                response_time_seconds=2.0,
                timestamp=datetime.utcnow(),
                cache_status=CacheStatus.MISS,
                success=True
            )
        ]
        
        breakdown = router.calculate_cost_breakdown(
            model_responses=model_responses,
            synthesis_result=None,
            classification_cost=0.0001
        )
        
        assert breakdown.total_cost > 0
        assert breakdown.full_ensemble_cost > 0
        assert breakdown.savings >= 0
        assert breakdown.savings_percentage >= 0
        assert "gpt-6-luna" in breakdown.model_costs
        assert "gpt-5.6-sol" in breakdown.model_costs


class TestRoutingStats:
    """Test routing statistics functionality."""
    
    @pytest.fixture
    def router(self):
        """Create a fresh router service instance."""
        return RouterService()
    
    def test_initial_stats(self, router):
        """Test initial statistics are zeroed."""
        stats = router.get_stats()
        
        assert stats["total_queries"] == 0
        assert stats["simple_queries"] == 0
        assert stats["moderate_queries"] == 0
        assert stats["complex_queries"] == 0
        assert stats["total_cost"] == 0.0
        assert stats["total_savings"] == 0.0


class TestClassificationExamples:
    """Test classification with example queries."""
    
    # These are example queries that should be classified correctly
    # Note: These tests would require mocking the OpenAI API call
    
    SIMPLE_QUERIES = [
        "What is the capital of France?",
        "What is 25 * 4?",
        "Translate 'Hello' to Spanish",
        "How many days are in a year?",
    ]
    
    MODERATE_QUERIES = [
        "Explain how photosynthesis works",
        "Compare React vs Vue for web development",
        "How do I make pasta carbonara?",
        "What are the best practices for REST API design?",
    ]
    
    COMPLEX_QUERIES = [
        "Design a microservices architecture for an e-commerce platform",
        "Analyze the themes in Shakespeare's Hamlet",
        "Explain the ethical implications of AI in healthcare",
        "Write a 2000-word short story about a time traveler",
    ]
    
    def test_query_lists_defined(self):
        """Verify test query lists are defined."""
        assert len(self.SIMPLE_QUERIES) > 0
        assert len(self.MODERATE_QUERIES) > 0
        assert len(self.COMPLEX_QUERIES) > 0


# Integration tests would require actual API calls or more complex mocking
class TestRouterIntegration:
    """Integration tests for router service."""
    
    @pytest.mark.asyncio
    async def test_route_and_answer_with_mock(self):
        """Test full route and answer flow with mocked services."""
        # This test would require mocking both the classifier and LLM services
        # Skipping for now as it requires more complex setup
        pass


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
