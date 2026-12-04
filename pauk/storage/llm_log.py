from __future__ import annotations

import logging
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Any

from pymongo.database import Database

from pauk.redaction import configured_secret_values, redact_text
from pauk.sources.llm import LlmClient, LlmConfigurationError

logger = logging.getLogger(__name__)


def _redacted(value: Any, secrets: tuple[str, ...]) -> Any:
    """Keep the response structure while removing credentials echoed by a provider."""
    if isinstance(value, str):
        return redact_text(value, secrets)
    if isinstance(value, dict):
        return {_redacted(key, secrets): _redacted(item, secrets) for key, item in value.items()}
    if isinstance(value, list):
        return [_redacted(item, secrets) for item in value]
    return value


class LlmLogStore:
    """Full request/response log for one LLM use case.

    Each call site gets its own collection (e.g. "llm_logs_link_relevance") so
    its logs can be indexed and retained independently.
    """

    def __init__(self, db: Database, collection: str) -> None:
        self.collection = db[collection]

    @contextmanager
    def capture_failure(
        self, client: LlmClient, *, group: str, prompt: str, context: dict[str, Any],
    ) -> Iterator[None]:
        """Persist a fatal provider response without turning it into a classification result."""
        try:
            yield
        except LlmConfigurationError as error:
            key = getattr(client, "api_key", "")
            secrets = configured_secret_values() + ((key,) if isinstance(key, str) and key else ())
            try:
                self.record(
                    group=group, model=_redacted(client.model, secrets), prompt=_redacted(prompt, secrets),
                    raw_response=_redacted(client.last_response, secrets), parsed=None,
                    usage=_redacted(client.last_usage, secrets), error=_redacted(str(error), secrets),
                    context=_redacted(context, secrets),
                )
            except Exception as log_error:
                logger.error("Could not save fatal LLM diagnostic (%s)", type(log_error).__name__)
            raise

    def record(
        self, *, group: str, model: str, prompt: str,
        raw_response: Any | None, parsed: dict[str, Any] | None,
        usage: dict[str, Any] | None, error: str | None, context: dict[str, Any],
    ) -> None:
        self.collection.insert_one({
            "group": group,
            "model": model,
            "prompt": prompt,
            "raw_response": raw_response,
            "parsed": parsed,
            "usage": usage,
            "error": error,
            "context": context,
            "called_at": datetime.now(UTC).isoformat(),
        })
