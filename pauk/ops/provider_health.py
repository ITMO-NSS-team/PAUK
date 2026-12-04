"""Read-only connection checks for the HTTP LLM providers selected by the stages."""

from collections.abc import Callable

import requests

from pauk.settings import Settings
from pauk.sources.llm import CloudRuClient, parse_provider


class TokenIssue(ValueError):
    """A credential problem distinct from network availability."""


def provider_checks(config: Settings) -> list[tuple[str, Callable[[], None]]]:
    """Check selected HTTP providers once; subscription CLIs have no API-key probe."""
    stages = ("author_names", "link_relevance", "person_resolution", "versions", "reports")
    try:
        providers = {
            parse_provider(config.provider_for(stage))[0]
            for stage in stages
            if stage != "person_resolution" or config.person_resolution_enabled
        }
    except ValueError:

        def invalid_configuration() -> None:
            raise ValueError("Invalid LLM provider configuration")

        return [("LLM · конфигурация", invalid_configuration)]

    def probe(label: str, key: str, url: str, proxy: str = "") -> None:
        if not key.strip():
            raise TokenIssue(f"{label}: API key is not configured")
        response = requests.get(
            url,
            headers={"Authorization": f"Bearer {key}"},
            timeout=5,
            proxies={"http": proxy, "https": proxy} if proxy else None,
        )
        if response.status_code in (401, 403):
            raise TokenIssue(f"{label}: API key was rejected")
        response.raise_for_status()

    def cloudru() -> None:
        client = CloudRuClient(5, config.cloudru_api_key, config.cloudru_model, config.cloudru_base_url)
        try:
            probe("Cloud.ru", client.api_key, f"{client.base_url}/models")
        finally:
            client.session.close()

    def openrouter() -> None:
        probe(
            "OpenRouter",
            config.openrouter_api_key,
            "https://openrouter.ai/api/v1/auth/key",
            config.openrouter_proxy_url,
        )

    return [
        (f"{label} · соединение", call)
        for provider, label, call in (("cloudru", "Cloud.ru", cloudru), ("openrouter", "OpenRouter", openrouter))
        if provider in providers
    ]
