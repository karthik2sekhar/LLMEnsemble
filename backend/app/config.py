"""
Configuration management for the LLM Ensemble application.
Handles environment variables, model settings, and application configuration.
"""

import os
import re
from typing import Optional, Dict, List
from pydantic_settings import BaseSettings
from pydantic import Field
from functools import lru_cache
from datetime import datetime


class TemporalConfig:
    """Configuration for temporal query detection."""
    
    # Model knowledge cutoff date
    MODEL_KNOWLEDGE_CUTOFF = "2023-10"
    MODEL_KNOWLEDGE_CUTOFF_DISPLAY = "October 2023"
    
    # Temporal keyword patterns (case-insensitive regex)
    TEMPORAL_KEYWORDS = [
        r'\blatest\b',
        r'\bcurrent\b',
        r'\bnow\b',
        r'\btoday\b',
        r'\brecent\b',
        r'\brecently\b',
        r'\b202[4-9]\b',  # Years 2024-2029
        r'\b203\d\b',     # Years 2030-2039
        r'\bthis\s+year\b',
        r'\bright\s+now\b',
        r'\bup[- ]to[- ]date\b',
        r'\bnewest\b',
        r'\bmost\s+recent\b',
        r'\bbreaking\b',
        r'\btrending\b',
        r'\bthis\s+month\b',
        r'\bthis\s+week\b',
        r'\bhappening\s+now\b',
        r'\bjust\s+announced\b',
        r'\bnew\s+in\s+\d{4}\b',
        r'\bas\s+of\s+\d{4}\b',
        # Month name followed by a recent year, e.g. "March 2025". The group is
        # required: without it, `|` splits the pattern and any lone month word
        # ("May I ask...", "the march of progress") is flagged as temporal.
        r'\b(?:january|february|march|april|may|june|july|august|september|october|november|december)\b.*\b202[4-9]\b',
    ]
    
    # Compiled patterns for efficiency
    _compiled_patterns = None
    _combined_pattern = None
    
    @classmethod
    def get_compiled_patterns(cls) -> List[re.Pattern]:
        """Get compiled regex patterns (cached)."""
        if cls._compiled_patterns is None:
            cls._compiled_patterns = [
                re.compile(pattern, re.IGNORECASE) 
                for pattern in cls.TEMPORAL_KEYWORDS
            ]
        return cls._compiled_patterns
    
    @classmethod
    def get_compiled_pattern(cls) -> re.Pattern:
        """Get a single combined pattern for findall (cached)."""
        if cls._combined_pattern is None:
            # Combine all patterns into one with alternation
            combined = '|'.join(f'({p})' for p in cls.TEMPORAL_KEYWORDS)
            cls._combined_pattern = re.compile(combined, re.IGNORECASE)
        return cls._combined_pattern
    
    @classmethod
    def get_current_year(cls) -> int:
        """Get current year for temporal detection."""
        return datetime.now().year
    
    @classmethod
    def is_future_year(cls, year: int) -> bool:
        """Check if a year reference is current or future."""
        cutoff_year = int(cls.MODEL_KNOWLEDGE_CUTOFF.split("-")[0])
        return year > cutoff_year


def unique_models(*models: str) -> List[str]:
    """Return the given model IDs in order, dropping blanks and repeats.

    Several roles can map to the same model (e.g. fast and balanced are both
    gpt-6-luna), and calling one model twice for the same question would just
    double the cost without adding a second opinion.
    """
    seen = []
    for model in models:
        if model and model not in seen:
            seen.append(model)
    return seen


class ModelConfig:
    """Configuration for individual LLM models."""
    
    # This is the catalog of models the app knows about. Which model plays which
    # role (fast / balanced / powerful / synthesis) is chosen in Settings, so
    # swapping models is a config change; a new model only needs entries here.
    #
    # Costs per 1K tokens (input/output), OpenAI Standard tier, short context
    # (<=272K input tokens). Source: developers.openai.com/api/docs/pricing
    # (checked 2026-12-15).
    COSTS = {
        "gpt-5.6-sol": {"input": 0.005, "output": 0.03},     # $5 / $30 per 1M
        "gpt-6-luna": {"input": 0.0001, "output": 0.0005},   # $0.10 / $0.50 per 1M
        "gpt-5.2": {"input": 0.00175, "output": 0.014},      # $1.75 / $14 per 1M
    }

    # Context window (tokens), from each model's OpenAI docs page
    TOKEN_LIMITS = {
        "gpt-5.6-sol": 1050000,
        "gpt-6-luna": 1050000,
        "gpt-5.2": 400000,
    }

    # Model descriptions for UI tooltips
    DESCRIPTIONS = {
        "gpt-5.6-sol": "Higher-cost model - OpenAI's listed replacement for GPT-4 Turbo",
        "gpt-6-luna": "Low-cost model - OpenAI's listed replacement for GPT-4o and GPT-4o mini",
        "gpt-5.2": "Latest generation model - advanced reasoning, creativity, and efficiency",
    }

    # reasoning_effort sent with every request, per model. Measured on the live
    # API on 2026-12-15:
    #   - gpt-6-luna and gpt-5.6-sol reject a non-default temperature (HTTP 400)
    #     unless the effort is "none".
    #   - reasoning tokens count against max_completion_tokens; at default effort
    #     gpt-6-luna spent a whole 1000-token cap on reasoning and returned no text.
    # Before raising an effort, drop temperature for that model and raise the caps.
    # Models not listed here get no reasoning_effort (older models reject it).
    REASONING_EFFORT = {
        "gpt-5.6-sol": "none",
        "gpt-6-luna": "none",
        "gpt-5.2": "none",
    }

    # Rough per-call latency estimates (seconds) used only for the router's
    # "estimated time" display. Not measured - adjust once real timings exist.
    LATENCY_ESTIMATES = {
        "gpt-5.6-sol": 5.0,
        "gpt-6-luna": 1.5,
        "gpt-5.2": 4.0,
    }
    DEFAULT_LATENCY_ESTIMATE = 3.0

    @classmethod
    def get_cost(cls, model: str, input_tokens: int, output_tokens: int) -> float:
        """Calculate the cost for a model call."""
        if model not in cls.COSTS:
            return 0.0
        costs = cls.COSTS[model]
        return (input_tokens * costs["input"] / 1000) + (output_tokens * costs["output"] / 1000)
    
    @classmethod
    def request_options(cls, model: str) -> Dict[str, str]:
        """Model-specific arguments to add to every Chat Completions request."""
        effort = cls.REASONING_EFFORT.get(model)
        return {"reasoning_effort": effort} if effort else {}

    @classmethod
    def get_available_models(cls) -> list:
        """Return list of available models with their configurations."""
        return [
            {
                "id": model_id,
                "name": model_id,
                "description": cls.DESCRIPTIONS.get(model_id, ""),
                "token_limit": cls.TOKEN_LIMITS.get(model_id, 128000),
                "cost_per_1k_input": cls.COSTS.get(model_id, {}).get("input", 0),
                "cost_per_1k_output": cls.COSTS.get(model_id, {}).get("output", 0),
            }
            for model_id in cls.COSTS.keys()
        ]


class Settings(BaseSettings):
    """Application settings loaded from environment variables."""
    
    # OpenAI Configuration
    openai_api_key: str = Field(default="", env="OPENAI_API_KEY")
    openai_org_id: Optional[str] = Field(default=None, env="OPENAI_ORG_ID")
    
    # Database Configuration
    database_url: Optional[str] = Field(default=None, env="DATABASE_URL")
    
    # Server Configuration
    host: str = Field(default="0.0.0.0", env="HOST")
    port: int = Field(default=8000, env="PORT")
    debug: bool = Field(default=False, env="DEBUG")
    
    # Logging Configuration
    log_level: str = Field(default="INFO", env="LOG_LEVEL")
    
    # Rate Limiting
    rate_limit_requests: int = Field(default=60, env="RATE_LIMIT_REQUESTS")
    rate_limit_window: int = Field(default=60, env="RATE_LIMIT_WINDOW")  # seconds
    
    # Cache Configuration
    cache_ttl: int = Field(default=86400, env="CACHE_TTL")  # 24 hours in seconds
    cache_enabled: bool = Field(default=True, env="CACHE_ENABLED")
    
    # API Configuration
    max_question_length: int = Field(default=5000, env="MAX_QUESTION_LENGTH")
    request_timeout: int = Field(default=30, env="REQUEST_TIMEOUT")
    max_retries: int = Field(default=3, env="MAX_RETRIES")
    
    # CORS Configuration
    cors_origins: str = Field(default="http://localhost:3000,http://127.0.0.1:3000", env="CORS_ORIGINS")
    
    # Model roles. Every service reads models from here instead of hard-coding
    # IDs, so replacing a model is a config/env change. Defaults follow OpenAI's
    # listed replacements: gpt-4o-mini and gpt-4o -> gpt-6-luna,
    # gpt-4-turbo -> gpt-5.6-sol. Two roles may point at the same model; callers
    # de-duplicate so a model is never called twice for one question.
    model_fast: str = Field(default="gpt-6-luna", env="MODEL_FAST")            # classifier, simple queries, extraction
    model_balanced: str = Field(default="gpt-6-luna", env="MODEL_BALANCED")    # moderate queries, narratives
    model_powerful: str = Field(default="gpt-5.6-sol", env="MODEL_POWERFUL")   # complex queries

    # Models used by the plain /api/ensemble endpoint (comma-separated)
    default_models: str = Field(
        default="gpt-5.6-sol,gpt-6-luna,gpt-5.2",
        env="DEFAULT_MODELS"
    )

    # Synthesis model
    synthesis_model: str = Field(default="gpt-5.2", env="SYNTHESIS_MODEL")

    # Temporal Detection Configuration
    temporal_upgrade_enabled: bool = Field(default=True, env="TEMPORAL_UPGRADE_ENABLED")
    require_search_enabled: bool = Field(default=True, env="REQUIRE_SEARCH_ENABLED")
    
    # Web Search API Configuration
    search_api_provider: str = Field(default="perplexity", env="SEARCH_API_PROVIDER")
    tavily_api_key: str = Field(default="", env="TAVILY_API_KEY")
    serper_api_key: str = Field(default="", env="SERPER_API_KEY")
    search_result_cache_ttl_hours: int = Field(default=24, env="SEARCH_RESULT_CACHE_TTL_HOURS")
    search_max_results: int = Field(default=5, env="SEARCH_MAX_RESULTS")
    
    # Perplexity API Configuration
    perplexity_api_key: str = Field(default="", env="PERPLEXITY_API_KEY")
    perplexity_model: str = Field(default="sonar", env="PERPLEXITY_MODEL")
    perplexity_enabled: bool = Field(default=True, env="PERPLEXITY_ENABLED")
    perplexity_timeout: int = Field(default=30, env="PERPLEXITY_TIMEOUT")
    perplexity_recency_filter: str = Field(default="month", env="PERPLEXITY_RECENCY_FILTER")
    
    # Time-Travel Feature Configuration
    time_travel_enabled: bool = Field(default=True, env="TIME_TRAVEL_ENABLED")
    time_travel_min_snapshots: int = Field(default=3, env="TIME_TRAVEL_MIN_SNAPSHOTS")
    time_travel_max_snapshots: int = Field(default=5, env="TIME_TRAVEL_MAX_SNAPSHOTS")
    time_travel_sensitivity_threshold: float = Field(default=0.7, env="TIME_TRAVEL_SENSITIVITY_THRESHOLD")
    time_travel_include_future: bool = Field(default=False, env="TIME_TRAVEL_INCLUDE_FUTURE")
    
    class Config:
        env_file = ".env"
        env_file_encoding = "utf-8"
        extra = "ignore"
    
    @property
    def cors_origins_list(self) -> list:
        """Return CORS origins as a list."""
        return [origin.strip() for origin in self.cors_origins.split(",")]
    
    @property
    def default_models_list(self) -> list:
        """Return default models as a list (blank entries and duplicates removed)."""
        return unique_models(*(model.strip() for model in self.default_models.split(",")))

    @property
    def tiered_ensemble_models(self) -> list:
        """All distinct role models, strongest first (powerful, balanced, fast)."""
        return unique_models(self.model_powerful, self.model_balanced, self.model_fast)

    def validate_api_key(self) -> bool:
        """Check if OpenAI API key is configured."""
        return bool(self.openai_api_key and self.openai_api_key.strip())
    
    def validate_search_api_key(self) -> bool:
        """Check if search API key is configured."""
        if self.search_api_provider == "tavily":
            return bool(self.tavily_api_key and self.tavily_api_key.strip())
        elif self.search_api_provider == "serper":
            return bool(self.serper_api_key and self.serper_api_key.strip())
        return False


@lru_cache()
def get_settings() -> Settings:
    """Get cached settings instance."""
    return Settings()
