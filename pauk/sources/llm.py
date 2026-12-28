from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
from concurrent.futures import CancelledError
from dataclasses import dataclass
from pathlib import Path
from time import monotonic
from typing import TYPE_CHECKING, Any, Never, Protocol
from urllib.parse import urlsplit

import requests
from urllib3.util import Timeout

from pauk.logging import Throttled
from pauk.redaction import redact_payload, redact_text

from .base import HttpClient, HttpRequestError

if TYPE_CHECKING:
    from pauk.settings import Settings

OPENROUTER_URL = "https://openrouter.ai/api/v1/chat/completions"
OPENROUTER_KEY_URL = "https://openrouter.ai/api/v1/key"
_CODE_FENCE = re.compile(r"^```(?:json)?\s*(.*?)\s*```$", re.DOTALL)
_RAW_TEXT_LIMIT = 64 * 1024
_TRANSIENT_RETRIES = 2
_BAD_REQUEST_LIMIT = 20
_JSON_ONLY = "Reply with exactly one JSON object and nothing else."
_CLAUDE_DROPPED_VARS = (
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_AUTH_TOKEN",
    "ANTHROPIC_BASE_URL",
    "CLAUDE_CODE_USE_BEDROCK",
    "CLAUDE_CODE_USE_VERTEX",
    "CLAUDE_CODE_USE_FOUNDRY",
    "CLAUDE_CODE_MAX_OUTPUT_TOKENS",
)
_CODEX_DROPPED_VARS = ("OPENAI_API_KEY", "OPENAI_BASE_URL", "CODEX_API_KEY", "CODEX_ACCESS_TOKEN")
_QUOTA_PATTERN = re.compile(r"usage[ _]limit|limit reached|hit your", re.IGNORECASE)
_RATE_PATTERN = re.compile(r"rate[ _]limit|too many requests|\b429\b", re.IGNORECASE)
_AUTH_PATTERN = re.compile(
    r"not logged in|/login|sign in again|log in again|refresh token|unauthorized|invalid api key|\b401\b",
    re.IGNORECASE,
)
_CLI_FAILURE_LIMIT = 20
_CLI_ENV_NAMES = frozenset({
    "ALL_PROXY",
    "APPDATA",
    "COMSPEC",
    "HOME",
    "HOMEDRIVE",
    "HOMEPATH",
    "HTTPS_PROXY",
    "HTTP_PROXY",
    "LANG",
    "LANGUAGE",
    "LOCALAPPDATA",
    "LOGNAME",
    "NODE_EXTRA_CA_CERTS",
    "NO_PROXY",
    "PATH",
    "PATHEXT",
    "PROGRAMDATA",
    "PROGRAMFILES",
    "PROGRAMFILES(X86)",
    "PROGRAMW6432",
    "SHELL",
    "SSL_CERT_DIR",
    "SSL_CERT_FILE",
    "SYSTEMDRIVE",
    "SYSTEMROOT",
    "TEMP",
    "TERM",
    "TMP",
    "TMPDIR",
    "TZ",
    "USER",
    "USERNAME",
    "USERPROFILE",
    "WINDIR",
})
_CLI_ENV_PREFIXES = ("LC_", "XDG_")

logger = logging.getLogger(__name__)
_warn = Throttled(logger)


def _strip_code_fence(content: str) -> str:
    """Handle providers that wrap JSON replies in Markdown fences."""
    match = _CODE_FENCE.match(content.strip())
    return match.group(1) if match else content


class BadRequestGuard:
    """Share a consecutive-response limit across HTTP clients in one operation."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._streak = 0
        self._tripped = False

    def record(self, status: int) -> None:
        with self._lock:
            if not self._tripped:
                self._streak = self._streak + 1 if status in (400, 422) else 0
                self._tripped = self._streak >= _BAD_REQUEST_LIMIT

    def check(self, provider: str) -> None:
        with self._lock:
            tripped = self._tripped
        if tripped:
            raise LlmConfigurationError(
                f"{provider}: {_BAD_REQUEST_LIMIT} consecutive HTTP 400/422 responses; check request configuration"
            )


def _moderation_metadata(metadata: Any) -> bool:
    """Recognize OpenRouter's structured moderation error without relying on its message."""
    return (
        isinstance(metadata, dict) and isinstance(metadata.get("reasons"), list)
        and all(isinstance(reason, str) for reason in metadata["reasons"])
        and all(isinstance(metadata.get(key), str) for key in ("flagged_input", "provider_name", "model_slug"))
    )


class ChatCompletionsClient(HttpClient):
    """Shared JSON chat-completions transport; credentials belong to one endpoint."""

    _token_limit_parameter = "max_tokens"

    def __init__(
        self, timeout: int, api_key: str, model: str, *, base_url: str,
        provider: str, key_setting: str, proxy_url: str = "",
        cancel: threading.Event | None = None, stop_on_quota: bool = False,
    ) -> None:
        super().__init__(timeout, {"Authorization": f"Bearer {api_key}"}, cancel=cancel)
        self.api_key = api_key
        self.stop_on_quota = stop_on_quota
        self.model = model
        parsed = urlsplit(base_url)
        if (parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password
                or parsed.query or parsed.fragment):
            raise ValueError("LLM base URL must be an HTTPS URL without credentials, query or fragment")
        self.base_url = base_url.rstrip("/")
        self.url = f"{self.base_url}/chat/completions"
        self.provider = provider
        self.key_setting = key_setting
        self.cache_identity = hashlib.sha256(
            f"{provider}\n{self.base_url}\n{model}".encode()
        ).hexdigest()
        # Routes only this client's traffic through a forward proxy (e.g. an
        # internal tunnel that bypasses a geo-block) - other HttpClient
        # instances (OpenAlex, Crossref, ...) are untouched.
        self.proxies = {"http": proxy_url, "https": proxy_url} if proxy_url else None
        if self.proxies:
            self.session.proxies.update(self.proxies)
        # Token usage from the most recent chat_json() call (or None if it
        # failed before the provider replied) - read by callers that need to
        # track cost, e.g. the model-comparison script.
        self.last_usage: dict | None = None
        # The full parsed provider response body from the most recent
        # chat_json() call (or None if it failed before the provider replied) -
        # read by callers that log LLM calls in full (see LlmLogStore).
        self.last_response: Any | None = None
        self.last_error: str | None = None
        self.bad_request_guard = BadRequestGuard()

    def unavailable_reason(self) -> str | None:
        """Why no call can be made, or None."""
        return None if self.api_key.strip() else f"{self.key_setting} not set"

    def _quota_retry_delay(self, response: requests.Response, attempt: int) -> float | None:
        """Retry temporary limits and raise on confirmed quota exhaustion."""
        status = response.status_code
        if status in (402, 403):
            try:
                payload = response.json()
                error = payload["error"]
                metadata = error.get("metadata")
            except (ValueError, KeyError, TypeError, AttributeError):
                metadata = None
            source = metadata.get("limit_source") if isinstance(metadata, dict) else None
            if source in ("openrouter_key_limit", "openrouter_guardrail_budget", "openrouter_workspace_budget"):
                self._stop_for_quota(payload, f"OpenRouter spending limit reached ({source})")
            if status == 402 and source == "openrouter_in_flight_budget":
                delay = self._parse_retry_after(response.headers.get("Retry-After"))
                return delay if delay is not None else self._backoff_delay(attempt)
        elif (status == 429 and (self.model.endswith(":free") or self.model == "openrouter/free")
              and response.headers.get("X-RateLimit-Remaining") == "0"
              and response.headers.get("X-RateLimit-Reset")):
            try:
                key = self._request("GET", OPENROUTER_KEY_URL, retries=0, deadline=self.timeout,
                                    consume=self._read_body)
                remaining = key.json()["data"]["free_model_daily_requests"]["remaining"]
                if type(remaining) is int and remaining == 0:
                    self._stop_for_quota(self._response_payload(response), "OpenRouter daily quota for free models reached")
            except (HttpRequestError, ValueError, KeyError, TypeError):
                pass
        return self._retry_delay(response, attempt)

    def _stop_for_quota(self, payload: Any, reason: str) -> Never:
        self.last_response = payload
        self.last_error = reason
        raise SubscriptionLimitError(reason)

    def _response_payload(self, response: requests.Response) -> Any:
        try:
            return response.json()
        except ValueError:
            _warn.warning("non-json", f"{self.provider}: %s returned a non-JSON response body", self.model)
            return {
                "_http_status": response.status_code,
                "_content_type": response.headers.get("Content-Type"),
                "_raw_text": (response.text or "")[:_RAW_TEXT_LIMIT],
            }

    def chat_json(
        self,
        prompt: str,
        *,
        system_prompt: str | None = None,
        max_tokens: int | None = None,
        reasoning: dict | None = None,
    ) -> dict | None:
        """Return a parsed JSON object, or None on failure.

        None on: no API key, exhausted network/transient-HTTP retries,
        other non-retryable status, empty content (reasoning models sometimes do
        this), a length-truncated reply or invalid JSON - the caller treats all of these as one failed
        classification, not a crash. Every final failure is logged with the
        reason: the first of each kind and every hundredth as a warning, the
        rest at debug, so a batch run shows what went wrong without one line
        per request. HTTP 401/404 and access-related 403 raise
        LlmConfigurationError; content blocks remain per-record failures.

        Raises:
            SubscriptionLimitError: Quota exhaustion was confirmed with stop_on_quota enabled.
            CancelledError: The call was cancelled.
        """
        self.last_usage = None
        self.last_response = None
        self.last_error = None
        if self.unavailable_reason():
            self.last_error = self.unavailable_reason()
            _warn.warning("no-key", "%s: %s, skipping request", self.provider, self.last_error)
            return None
        messages = []
        if system_prompt:
            messages.append({"role": "system", "content": system_prompt})
        messages.append({"role": "user", "content": prompt})
        body = {
            "model": self.model,
            "messages": messages,
            "response_format": {"type": "json_object"},
            "temperature": 0,
        }
        if max_tokens is not None:
            body[self._token_limit_parameter] = max_tokens
        if reasoning is not None and self.provider == "OpenRouter":
            body["reasoning"] = reasoning

        response = None
        for attempt in range(_TRANSIENT_RETRIES + 1):
            self.bad_request_guard.check(self.provider)
            if self._cancel is not None and self._cancel.is_set():
                raise CancelledError
            try:
                with self._watch_response(monotonic() + self.timeout) as hooks:
                    response = self.session.post(
                        self.url,
                        headers={"Authorization": f"Bearer {self.api_key}"},
                        json=body,
                        timeout=Timeout(total=self.timeout),
                        proxies=self.proxies,
                        hooks=hooks,
                    )
            except requests.RequestException as exc:
                if attempt < _TRANSIENT_RETRIES:
                    self._wait(
                        self._backoff_delay(attempt), type(exc).__name__, "POST", self.url,
                        attempt, _TRANSIENT_RETRIES, cancel=self._cancel,
                    )
                    continue
                self.last_error = type(exc).__name__
                _warn.warning("request", f"{self.provider}: request to %s failed: %s", self.model, redact_text(exc, (self.api_key,)))
                return None

            self.bad_request_guard.record(response.status_code)
            delay = (self._quota_retry_delay(response, attempt) if self.stop_on_quota and self.provider == "OpenRouter"
                     else self._retry_delay(response, attempt))
            if delay is not None and attempt < _TRANSIENT_RETRIES:
                self._wait(delay, self._retry_reason(response), "POST", self.url,
                           attempt, _TRANSIENT_RETRIES, cancel=self._cancel)
                continue
            break

        if response is None:  # pragma: no cover - the loop always returns or assigns it
            raise RuntimeError(f"{self.provider} request loop finished without a response")

        payload = self._response_payload(response)
        is_error = response.status_code >= 400 or isinstance(payload, dict) and "error" in payload
        self.last_response = redact_payload(payload, (self.api_key,)) if is_error else payload
        if self.provider == "Cloud.ru" and _cloud_invalid_key_message(response.status_code, payload):
            self.last_error = f"HTTP {response.status_code}: API key was rejected"
            raise CloudRuKeyError(f"Cloud.ru: {self.last_error}")
        try:
            response.raise_for_status()
        except requests.HTTPError:
            self.last_error = f"HTTP {response.status_code}"
            error = payload.get("error") if isinstance(payload, dict) else None
            metadata = error.get("metadata") if isinstance(error, dict) else None
            message = error.get("message", "") if isinstance(error, dict) else ""
            content_block = (
                self.provider == "OpenRouter" and response.status_code == 403
                and (
                    _moderation_metadata(metadata)
                    or isinstance(metadata, dict)
                    and metadata.get("error_type") in ("content_policy_violation", "refusal")
                    or isinstance(message, str) and any(
                        reason in message.lower() for reason in (
                            "content filter", "prompt injection", "moderation", "policy violation", "sensitive info"
                        )
                    )
                )
            )
            if response.status_code in (401, 404) or (response.status_code == 403 and not content_block):
                raise LlmConfigurationError(
                    f"{self.provider}: HTTP {response.status_code}; check {self.key_setting}, model and base URL"
                ) from None
            self.bad_request_guard.check(self.provider)
            _warn.warning("http", f"{self.provider}: request to %s failed with HTTP %s", self.model, response.status_code)
            return None
        if not isinstance(payload, dict):
            self.last_error = f"{self.provider} response is {type(payload).__name__}, not an object"
            _warn.warning(
                "envelope",
                f"{self.provider}: %s returned a %s response envelope, not an object",
                self.model,
                type(payload).__name__,
            )
            return None
        self.last_usage = payload.get("usage")
        if "error" in payload:
            # Some providers return an error payload with HTTP 200.
            error = payload["error"]
            message = redact_text(error.get("message") if isinstance(error, dict) else str(error or ""), (self.api_key,))
            self.last_error = f"{self.provider} error: {message or 'unknown error'}"
            _warn.warning("error-body", f"{self.provider}: %s returned an error body: %s", self.model, message)
            return None
        try:
            choice = payload["choices"][0]
            if isinstance(choice, dict) and choice.get("finish_reason") == "length":
                self.last_error = "model response truncated (finish_reason=length)"
                _warn.warning("length", f"{self.provider}: %s exhausted its output token budget", self.model)
                return None
            message = choice["message"]
            if not isinstance(message, dict):
                raise TypeError("message must be an object")
            content = message.get("content")
            if content is not None and not isinstance(content, str):
                raise TypeError("content must be text")
            if not content:
                self.last_error = "empty model response"
                _warn.warning("empty", f"{self.provider}: %s returned an empty response body", self.model)
                return None
            parsed = json.loads(_strip_code_fence(content))
        except (KeyError, IndexError, TypeError, json.JSONDecodeError) as exc:
            self.last_error = f"could not parse model response: {type(exc).__name__}"
            _warn.warning("unparsable", f"{self.provider}: could not parse %s's response: %s", self.model, redact_text(exc, (self.api_key,)))
            return None
        if not isinstance(parsed, dict):
            self.last_error = f"model response is {type(parsed).__name__}, not an object"
            _warn.warning("not-object", f"{self.provider}: %s replied with %s, not a JSON object", self.model, type(parsed).__name__)
            return None
        return parsed


class OpenRouterClient(ChatCompletionsClient):
    """OpenRouter transport and its key-level USD spending endpoint."""

    def __init__(self, timeout: int, api_key: str, model: str, proxy_url: str = "", *,
                 cancel: threading.Event | None = None, stop_on_quota: bool = False) -> None:
        super().__init__(timeout, api_key, model, base_url="https://openrouter.ai/api/v1",
                         provider="OpenRouter", key_setting="OPENROUTER_API_KEY", proxy_url=proxy_url,
                         cancel=cancel, stop_on_quota=stop_on_quota)
        self.url = OPENROUTER_URL
        self.cache_identity = None

    def usage(self) -> float:
        """Dollars this API key has spent so far, OpenRouter's running total.

        Raises:
            HttpRequestError: the key is rejected or OpenRouter is unreachable.
        """
        return float(self.get_json(OPENROUTER_KEY_URL)["data"]["usage"])


def _cloud_invalid_key_message(status: int, payload: Any) -> bool:
    if status != 400 and not (status == 200 and isinstance(payload, dict) and "error" in payload):
        return False
    # Inspect only the provider's error, never echoed input or generated text.
    error = payload.get("error", payload) if isinstance(payload, dict) else payload
    message = error.get("message", error.get("_raw_text")) if isinstance(error, dict) else error
    return isinstance(message, str) and "invalid api key" in message.lower()


class CloudRuClient(ChatCompletionsClient):
    """Cloud.ru Foundation Models through its OpenAI-compatible API."""

    _token_limit_parameter = "max_completion_tokens"

    def __init__(self, timeout: int, api_key: str, model: str,
                 base_url: str = "https://foundation-models.api.cloud.ru/v1", *,
                 cancel: threading.Event | None = None) -> None:
        super().__init__(timeout, api_key, model, base_url=base_url,
                         provider="Cloud.ru", key_setting="CLOUDRU_API_KEY", cancel=cancel)

    def available_models(self) -> set[str]:
        payload = self.get_json(f"{self.base_url}/models", retries=0)
        if not isinstance(payload, dict) or not isinstance(payload.get("data"), list):
            raise ValueError("Cloud.ru returned an invalid models response")
        return {row["id"] for row in payload["data"] if isinstance(row, dict) and isinstance(row.get("id"), str)}

    def check_access(self, models: set[str]) -> None:
        """Check the catalogue once, then prove access with one synthetic request per model."""
        require_http_credentials(self)
        try:
            missing = models - self.available_models()
        except (requests.RequestException, ValueError) as error:
            if isinstance(error, HttpRequestError) and error.status_code in (401, 403):
                raise CloudRuKeyError("Cloud.ru: API key was rejected") from None
            raise LlmConfigurationError(f"Cloud.ru model check failed: {type(error).__name__}") from None
        if missing:
            raise LlmConfigurationError(f"Cloud.ru model is unavailable: {', '.join(sorted(missing))}")
        for model in sorted(models):
            self._probe_model(model)

    def _probe_model(self, model: str) -> None:
        body = {
            "model": model,
            "messages": [{"role": "user", "content": "Reply OK"}],
            self._token_limit_parameter: 1,
        }
        try:
            response = self.session.post(self.url, json=body, timeout=min(self.timeout, 15), allow_redirects=False)
        except (requests.RequestException, ValueError) as error:
            raise LlmConfigurationError(f"Cloud.ru access check for {model} failed: {type(error).__name__}") from None
        payload = self._response_payload(response)
        if response.status_code in (401, 403) or _cloud_invalid_key_message(response.status_code, payload):
            raise CloudRuKeyError(f"Cloud.ru: API key was rejected for {model} (HTTP {response.status_code})")
        if response.status_code != 200:
            raise LlmConfigurationError(f"Cloud.ru access check for {model} failed: HTTP {response.status_code}")
        # A reasoning model can spend its only token before returning any visible text.
        choices = payload.get("choices") if isinstance(payload, dict) and "error" not in payload else None
        choice = choices[0] if isinstance(choices, list) and choices and isinstance(choices[0], dict) else {}
        message = choice.get("message")
        content = message.get("content") if isinstance(message, dict) else None
        truncated = isinstance(message, dict) and choice.get("finish_reason") == "length"
        if not truncated and not (isinstance(content, str) and content.strip()):
            raise LlmConfigurationError(f"Cloud.ru returned an invalid completion for {model}")


class LlmClient(Protocol):
    """What the LLM stages need from a client: one JSON reply per call."""

    model: str
    last_usage: dict | None
    last_response: Any | None
    last_error: str | None

    def unavailable_reason(self) -> str | None: ...

    def chat_json(
        self, prompt: str, *, system_prompt: str | None = None, max_tokens: int | None = None
    ) -> dict | None: ...


class LlmConfigurationError(ValueError):
    """The selected HTTP provider cannot run with these credentials, model or endpoint."""


class CloudRuKeyError(LlmConfigurationError):
    """Cloud.ru rejected the supplied credentials for the selected model."""


def require_http_credentials(client: LlmClient) -> None:
    """Reject missing HTTP credentials; subscription clients use their own availability checks."""
    if isinstance(client, ChatCompletionsClient) and (reason := client.unavailable_reason()):
        raise LlmConfigurationError(reason)


class SubscriptionLimitError(RuntimeError):
    """A provider limit requires the stage to stop."""


class CliUnusableError(RuntimeError):
    """The CLI is signed out or has reached the consecutive failure limit."""


class CliStoppedError(RuntimeError):
    """A CLI call was refused because the stage that made it is being interrupted."""


def _classify(message: str, status: int | None = None) -> tuple[str, type[RuntimeError] | None]:
    """The error text for a failed CLI call, and what to raise if the run cannot go on.

    A bare 429 may be a short rate limit, not a spent subscription, so the text keeps the two apart.
    """
    if status == 401 or _AUTH_PATTERN.search(message):
        return f"CLI is not signed in: {message}", CliUnusableError
    if _QUOTA_PATTERN.search(message):
        return f"subscription limit reached: {message}", SubscriptionLimitError
    if status == 429 or _RATE_PATTERN.search(message):
        return f"rate limited: {message}", SubscriptionLimitError
    return f"CLI error: {message}", None


@dataclass(frozen=True)
class CliReply:
    """What one CLI call produced: the model's text, or why there is none."""

    text: str | None
    usage: dict | None
    error: str | None
    raw: Any
    stop: type[RuntimeError] | None = None


class ClaudeCli:
    """`claude -p` on a Claude subscription, without user or project settings and with thinking off."""

    name = "claude"
    executable = "claude"
    env_prefix = "CLAUDE_"
    dropped_vars = _CLAUDE_DROPPED_VARS
    extra_env = {"MAX_THINKING_TOKENS": "0"}

    def command(self, executable: str, model: str, workdir: Path) -> list[str]:
        return [
            executable,
            "-p",
            "--safe-mode",
            "--setting-sources",
            "",
            "--tools",
            "",
            "--output-format",
            "json",
            "--no-session-persistence",
            "--model",
            model,
            "--system-prompt-file",
            str(workdir / "system.txt"),
        ]

    def stdin(self, system: str, prompt: str, workdir: Path) -> str:
        """The system prompt goes through a file: on Windows the npm shim runs through cmd.exe, which mangles quotes."""
        (workdir / "system.txt").write_text(system, encoding="utf-8")
        return prompt

    def parse(self, returncode: int, stdout: str, stderr: str, workdir: Path) -> CliReply:
        try:
            payload = json.loads(stdout)
        except json.JSONDecodeError:
            raw = {
                "_returncode": returncode,
                "_raw_text": stdout[:_RAW_TEXT_LIMIT],
                "_stderr": stderr[:_RAW_TEXT_LIMIT],
            }
            _, stop = _classify(f"{stdout}\n{stderr}")
            return CliReply(None, None, f"exit {returncode}, output is not JSON", raw, stop)
        if not isinstance(payload, dict):
            return CliReply(None, None, f"CLI output is {type(payload).__name__}, not an object", payload)
        usage = payload.get("usage")
        usage = usage if isinstance(usage, dict) else {}
        usage = {
            "prompt_tokens": sum(
                usage.get(key) or 0
                for key in ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")
            ),
            "completion_tokens": usage.get("output_tokens") or 0,
            "cost": payload.get("total_cost_usd"),
        }
        result = payload.get("result")
        if payload.get("is_error") or not isinstance(result, str):
            message = str(result or payload.get("subtype") or "error")
            error, stop = _classify(message, payload.get("api_error_status"))
            return CliReply(None, usage, error, payload, stop)
        return CliReply(result, usage, None, payload)


class CodexCli:
    """`codex exec` on a ChatGPT subscription, read-only, without user config and without shell tools.

    The system prompt goes in front of the message; the reply is read from --output-last-message and token
    usage from the --json event stream.
    """

    name = "codex"
    executable = "codex"
    env_prefix = "CODEX_"
    dropped_vars = _CODEX_DROPPED_VARS
    extra_env = {"NO_COLOR": "1"}

    def command(self, executable: str, model: str, workdir: Path) -> list[str]:
        return [
            executable,
            "exec",
            "--ephemeral",
            "--skip-git-repo-check",
            "--ignore-user-config",
            "--sandbox",
            "read-only",
            "-c",
            "features.shell_tool=false",
            "-c",
            "features.unified_exec=false",
            "--color",
            "never",
            "--json",
            "--cd",
            str(workdir),
            "--output-last-message",
            str(workdir / "reply.txt"),
            "--model",
            model,
            "-",
        ]

    def stdin(self, system: str, prompt: str, workdir: Path) -> str:
        return f"{system}\n\n{prompt}"

    def parse(self, returncode: int, stdout: str, stderr: str, workdir: Path) -> CliReply:
        events = []
        for line in stdout.splitlines():
            with contextlib.suppress(json.JSONDecodeError):
                event = json.loads(line)
                if isinstance(event, dict):
                    events.append(event)
        counts = _last_token_counts(events)
        usage = (
            {"prompt_tokens": counts.get("input_tokens") or 0, "completion_tokens": counts.get("output_tokens") or 0}
            if counts
            else None
        )
        reply = workdir / "reply.txt"
        text = reply.read_text(encoding="utf-8", errors="replace") if reply.exists() else ""
        raw = {"_returncode": returncode, "events": events[-20:], "_stderr": stderr[:_RAW_TEXT_LIMIT]}
        failure = _event_error(events)
        if returncode != 0 or (failure and not text.strip()):
            message = (failure or stderr.strip() or f"exit {returncode}")[-500:]
            error, stop = _classify(message)
            return CliReply(None, usage, error, raw, stop)
        return CliReply(text, usage, None, raw)


def _last_token_counts(events: list[dict]) -> dict:
    """The last object in the event stream that carries input_tokens."""
    found: dict = {}

    def walk(value: Any) -> None:
        nonlocal found
        if isinstance(value, dict):
            if "input_tokens" in value:
                found = value
            for item in value.values():
                walk(item)
        elif isinstance(value, list):
            for item in value:
                walk(item)

    walk(events)
    return found


def _event_error(events: list[dict]) -> str:
    for event in reversed(events):
        kind = str(event.get("type", ""))
        if "error" in kind or "fail" in kind:
            message = event.get("message") or event.get("error")
            return message if isinstance(message, str) else json.dumps(message, ensure_ascii=False)
    return ""


class CliFailureStreak:
    """Count consecutive CLI failures in reply order across a stage's clients."""

    def __init__(self) -> None:
        self._count = 0
        self._lock = threading.Lock()

    def record(self, *, failed: bool) -> int:
        with self._lock:
            self._count = self._count + 1 if failed else 0
            return self._count


class SubscriptionCliClient:
    """Run subscription CLI calls in separate temporary directories."""

    def __init__(self, timeout: int, backend: ClaudeCli | CodexCli, model: str, *,
                 failures: CliFailureStreak | None = None, cancel: threading.Event | None = None) -> None:
        self.timeout = timeout
        self.backend = backend
        self.cli_model = model
        self.model = f"{backend.name}-cli/{model}"
        self.executable = shutil.which(backend.executable)
        self.last_usage: dict | None = None
        self.last_response: Any | None = None
        self.last_error: str | None = None
        self._failures = failures if failures is not None else CliFailureStreak()
        self._cancel = cancel

    def unavailable_reason(self) -> str | None:
        """Why no call can be made, or None."""
        return None if self.executable else f"{self.backend.executable} CLI not found"

    def _env(self) -> dict[str, str]:
        """Limit the environment exposed to a CLI handling untrusted PDFs."""
        prefixes = (*_CLI_ENV_PREFIXES, self.backend.env_prefix)
        env = {
            key: value
            for key, value in os.environ.items()
            if (key.upper() in _CLI_ENV_NAMES or key.upper().startswith(prefixes))
            and key not in self.backend.dropped_vars
        }
        env.update(self.backend.extra_env)
        return env

    def _fail(self, error: str) -> None:
        self.last_error = error
        logger.warning("%s CLI: %s: %s", self.backend.name, self.cli_model, error)

    def _call_failed(self, error: str) -> None:
        """Count failures that occur before the model replies."""
        self._fail(error)
        count = self._failures.record(failed=True)
        if count >= _CLI_FAILURE_LIMIT:
            raise CliUnusableError(f"{count} CLI calls failed in a row, the last with: {error}")

    def chat_json(
        self,
        prompt: str,
        *,
        system_prompt: str | None = None,
        max_tokens: int | None = None,
    ) -> dict | None:
        """Return a parsed CLI reply or None.

        Ignore max_tokens because the CLI can return only the tail of a capped reply.

        Raises:
            SubscriptionLimitError: A subscription or rate limit stopped the call.
            CliUnusableError: The CLI is signed out, or too many calls failed in a row.
            CliStoppedError: The stage is being interrupted.
        """
        del max_tokens
        self.last_usage = None
        self.last_response = None
        self.last_error = None
        if unavailable := self.unavailable_reason():
            self._fail(unavailable)
            return None
        system = f"{system_prompt}\n\n{_JSON_ONLY}" if system_prompt else _JSON_ONLY
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as directory:
            workdir = Path(directory)
            try:
                stdin = self.backend.stdin(system, prompt, workdir)
                command = self.backend.command(self.executable, self.cli_model, workdir)
                returncode, stdout, stderr = _run_cli(command, stdin, self._env(), self.timeout, workdir, cancel=self._cancel)
            except subprocess.TimeoutExpired:
                self._call_failed(f"timed out after {self.timeout}s")
                return None
            except OSError as exc:
                self._call_failed(type(exc).__name__)
                return None
            reply = self.backend.parse(returncode, stdout, stderr, workdir)
        self.last_response = reply.raw
        self.last_usage = reply.usage
        if reply.error:
            if reply.stop:
                self._fail(reply.error)
                raise reply.stop(reply.error)
            self._call_failed(reply.error)
            return None
        self._failures.record(failed=False)
        if not reply.text or not reply.text.strip():
            self._fail("empty model response")
            return None
        try:
            parsed = json.loads(_strip_code_fence(reply.text))
        except json.JSONDecodeError as exc:
            self._fail(f"could not parse model response: {type(exc).__name__}")
            return None
        if not isinstance(parsed, dict):
            self._fail(f"model response is {type(parsed).__name__}, not an object")
            return None
        return parsed


_running: dict[subprocess.Popen, threading.Event | None] = {}
_running_lock = threading.Lock()
_stopping = threading.Event()


def _kill_tree(process: subprocess.Popen) -> None:
    """Kill the CLI with its children: on Windows the npm shim starts node under cmd.exe, which outlives cmd.exe."""
    if sys.platform == "win32":
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(process.pid)], capture_output=True, check=False)
    else:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGKILL)


def kill_running_clis(*, cancel: threading.Event | None = None) -> None:
    """Stop and block CLI calls for a stage, or all calls until resume_clis().

    Child process groups need an explicit stop when the parent receives Ctrl-C.
    """
    with _running_lock:
        if cancel is None:
            _stopping.set()
        else:
            cancel.set()
        processes = [process for process, event in _running.items() if cancel is None or event is cancel]
    for process in processes:
        _kill_tree(process)


def resume_clis() -> None:
    """Allow new CLI calls after a process-wide stop."""
    _stopping.clear()


def _run_cli(
    command: list[str], prompt: str, env: dict[str, str], timeout: int, cwd: Path | None = None, *,
    cancel: threading.Event | None = None,
) -> tuple[int, str, str]:
    """Run the CLI; on timeout or interruption kill it with its children.

    Raises:
        CliStoppedError: The stage is being interrupted (see kill_running_clis).
        subprocess.TimeoutExpired: The CLI did not finish in time.
    """
    windows = sys.platform == "win32"
    with _running_lock:
        if _stopping.is_set() or (cancel is not None and cancel.is_set()):
            raise CliStoppedError("the stage is being interrupted")
        process = subprocess.Popen(
            command,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
            cwd=cwd or tempfile.gettempdir(),
            creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if windows else 0,
            start_new_session=not windows,
        )
        _running[process] = cancel
    try:
        stdout, stderr = process.communicate(prompt.encode("utf-8"), timeout=timeout)
    except BaseException:
        _kill_tree(process)
        with contextlib.suppress(subprocess.TimeoutExpired):
            process.communicate(timeout=10)
        raise
    finally:
        with _running_lock:
            _running.pop(process, None)
    if cancel is not None and cancel.is_set() and process.returncode != 0:
        raise CliStoppedError("the stage is being interrupted")
    return process.returncode, stdout.decode("utf-8", "replace"), stderr.decode("utf-8", "replace")


_CLIS = {"claude": ClaudeCli, "codex": CodexCli}
LLM_STAGES = ("link_relevance", "author_names", "person_resolution", "versions")


def parse_provider(provider: str) -> tuple[str, str]:
    """The provider name and optional model of a setting: "cloudru[:<model>]", "openrouter", "claude:<model>" or "codex:<model>".

    Raises:
        ValueError: the name is unknown, a CLI comes without a model, or openrouter comes with one.

    Example:
        >>> parse_provider(""), parse_provider("claude:haiku"), parse_provider("codex:gpt-5")
        (('openrouter', ''), ('claude', 'haiku'), ('codex', 'gpt-5'))
    """
    name, separator, model = provider.strip().partition(":")
    if name in ("", "openrouter"):
        if separator:
            raise ValueError(f"openrouter takes no model in {provider!r}: it comes from the model settings")
        return "openrouter", ""
    if name == "cloudru":
        if separator and not model.strip():
            raise ValueError("cloudru model must not be empty")
        return name, model.strip()
    if name not in _CLIS:
        raise ValueError(
            f"unknown LLM provider {provider!r}, expected cloudru, openrouter, {', '.join(_CLIS)} or <cli>:<model>"
        )
    if not model:
        raise ValueError(f"{name} needs a model, e.g. {name}:<model>")
    return name, model


def check_providers(
    config: Settings, *, stages: tuple[str, ...] = LLM_STAGES, require_keys: bool = False,
) -> None:
    """Check selected stages before work starts; optionally require their HTTP credentials.

    Raises:
        ValueError: a stage's provider setting does not parse (see parse_provider), or its CLI is not on PATH.
    """
    providers = []
    for stage in stages:
        if stage == "person_resolution" and not config.person_resolution_enabled:
            continue
        try:
            name, model = parse_provider(config.provider_for(stage))
        except ValueError as exc:
            raise ValueError(f"{stage}: {exc}") from None
        if name in _CLIS and not shutil.which(_CLIS[name].executable):
            raise ValueError(f"{stage}: {_CLIS[name].executable} CLI not found")
        providers.append((stage, name, model))
    if require_keys:
        for stage, name, _ in providers:
            key_setting = {"cloudru": "cloudru_api_key", "openrouter": "openrouter_api_key"}.get(name)
            if key_setting and not getattr(config, key_setting).strip():
                raise LlmConfigurationError(f"{stage}: {key_setting.upper()} not set")
        cloud_models = {model or config.cloudru_model for _, name, model in providers if name == "cloudru"}
        if cloud_models:
            client = CloudRuClient(15, config.cloudru_api_key, config.cloudru_model, config.cloudru_base_url)
            try:
                client.check_access(cloud_models)
            finally:
                client.close()


def llm_client(
    provider: str, *, timeout: int, api_key: str, openrouter_model: str, proxy_url: str = "",
    cloudru_api_key: str = "", cloudru_model: str = "GigaChat/GigaChat-4-708B-A41",
    cloudru_base_url: str = "https://foundation-models.api.cloud.ru/v1",
    cancel: threading.Event | None = None, cli_failures: CliFailureStreak | None = None,
    stop_on_quota: bool = False,
) -> LlmClient:
    """A client for a provider setting (see parse_provider). A CLI call gets at least 120 s."""
    name, model = parse_provider(provider)
    if name == "cloudru":
        return CloudRuClient(timeout, cloudru_api_key, model or cloudru_model, cloudru_base_url, cancel=cancel)
    if name == "openrouter":
        return OpenRouterClient(
            timeout, api_key, openrouter_model, proxy_url, cancel=cancel, stop_on_quota=stop_on_quota,
        )
    return SubscriptionCliClient(max(timeout, 120), _CLIS[name](), model, failures=cli_failures, cancel=cancel)
