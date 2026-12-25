"""Connection checks for the HTTP LLM providers selected by the stages."""

from collections.abc import Callable
from threading import Lock
from time import monotonic

import requests

from pauk.settings import Settings
from pauk.sources.llm import LLM_STAGES, CloudRuClient, CloudRuKeyError, LlmConfigurationError, parse_provider


class TokenIssue(ValueError):
    """A credential problem distinct from network availability."""


def provider_checks(config: Settings) -> list[tuple[str, Callable[[], None]]]:
    """Check selected HTTP providers once and flag unsupported OSA configurations."""
    try:
        selected = {
            parse_provider(config.provider_for(stage))
            for stage in LLM_STAGES
            if stage != "person_resolution" or config.person_resolution_enabled
        }
    except ValueError:

        def invalid_configuration() -> None:
            raise ValueError("Invalid LLM provider configuration")

        return [("LLM · конфигурация", invalid_configuration)]

    checks = []
    try:
        reports = parse_provider(config.provider_for("reports"))
    except ValueError:
        reports = None
    if reports and reports[0] in ("cloudru", "openrouter"):
        selected.add(reports)
    else:
        def invalid_reports_provider() -> None:
            raise ValueError("Set PAUK_REPORTS_PROVIDER to cloudru or openrouter for OSA reports")

        checks.append(("Отчёты OSA · нужен Cloud.ru или OpenRouter", invalid_reports_provider))

    providers = {name for name, _ in selected}
    models = {model or config.cloudru_model for name, model in selected if name == "cloudru"}
    lock = Lock()
    expires = 0.0
    failure = None

    def cloudru() -> None:
        nonlocal expires, failure
        if not config.cloudru_api_key.strip():
            raise TokenIssue("Cloud.ru: API key is not configured")
        # OPS polls every 15 seconds. Share a bounded result across viewers of this app only.
        with lock:
            if monotonic() >= expires:
                client = CloudRuClient(5, config.cloudru_api_key, config.cloudru_model, config.cloudru_base_url)
                try:
                    client.check_access(models)
                except CloudRuKeyError:
                    failure = TokenIssue
                except LlmConfigurationError:
                    failure = LlmConfigurationError
                else:
                    failure = None
                finally:
                    client.close()
                expires = monotonic() + (60 if failure else 300)
            if failure is TokenIssue:
                raise TokenIssue("Cloud.ru: API key was rejected")
            if failure:
                raise LlmConfigurationError("Cloud.ru model check failed")

    def openrouter() -> None:
        if not config.openrouter_api_key.strip():
            raise TokenIssue("OpenRouter: API key is not configured")
        proxy = config.openrouter_proxy_url
        response = requests.get(
            "https://openrouter.ai/api/v1/auth/key",
            headers={"Authorization": f"Bearer {config.openrouter_api_key}"},
            timeout=5,
            proxies={"http": proxy, "https": proxy} if proxy else None,
        )
        if response.status_code in (401, 403):
            raise TokenIssue("OpenRouter: API key was rejected")
        response.raise_for_status()

    return checks + [
        (f"{label} · соединение", call)
        for provider, label, call in (("cloudru", "Cloud.ru", cloudru), ("openrouter", "OpenRouter", openrouter))
        if provider in providers
    ]
