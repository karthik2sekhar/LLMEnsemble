"""Helpers for reading Chat Completions responses."""

from .logging import get_logger

logger = get_logger(__name__)


class EmptyCompletionError(Exception):
    """The API call succeeded but returned no text."""


class AllModelsFailedError(Exception):
    """No model produced an answer for the request."""


def extract_text(response, model: str) -> str:
    """
    Return the text of a completion, treating "no text" as a failure.

    A 200 response can be empty, for example when reasoning used the whole
    max_completion_tokens budget, and must not be shown or cached as an answer.
    """
    choice = response.choices[0]
    text = (choice.message.content or "").strip()
    if not text:
        raise EmptyCompletionError(f"{model} returned no text (finish_reason={choice.finish_reason})")
    if choice.finish_reason == "length":
        logger.warning(f"{model} answer was cut off at the token limit")
    return text
