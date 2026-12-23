"""The single OpenRouter gateway used by every AgentOps agent.

No other module may instantiate ``openai.OpenAI`` directly. Funnelling every
LLM call through :class:`OpenRouterClient` keeps three things in one place:

* **Model routing** - expensive models for planning/coding, ``:free`` models
  for routing and log triage (``task="plan"`` vs ``task="fast"``).
* **Token budgets** - every call carries an explicit ``max_tokens`` cap.
* **Structured output** - JSON is stripped of markdown fences, parsed, and
  validated against a Pydantic model, with bounded retries on failure.
"""

from __future__ import annotations

import json
import logging
import re
import time
from typing import Any, Literal, TypeVar
from urllib.parse import urlsplit

import openai
from openai import OpenAI
from pydantic import BaseModel

from .config import DEFAULT_OPENROUTER_BASE_URL, Settings, get_settings

__all__ = [
    "DEFAULT_JSON_SYSTEM_PROMPT",
    "LLMError",
    "OpenRouterClient",
    "StructuredOutputError",
    "extract_json_object",
    "strip_markdown_fences",
]

ModelT = TypeVar("ModelT", bound=BaseModel)

TaskKind = Literal["plan", "fast"]

DEFAULT_JSON_SYSTEM_PROMPT = (
    "You are a deterministic JSON generator. Reply with exactly one valid JSON "
    "object that conforms to the requested schema. Do not add explanations, "
    "comments, or markdown code fences."
)

DEFAULT_MAX_TOKENS = 8192
LOCAL_OLLAMA_MAX_TOKENS = 8192
REMOTE_MAX_TOKENS = 32768
_CHAT_RETRY_BACKOFFS: tuple[float, ...] = (2.0, 4.0, 8.0)

logger = logging.getLogger(__name__)

_FENCE_RE = re.compile(r"```[^\n`]*\n(.*?)(?:```|\Z)", re.DOTALL)


class LLMError(RuntimeError):
    """Base class for failures raised by :class:`OpenRouterClient`."""


class _EmptyCompletionError(LLMError):
    """A completion contained no usable message."""


class StructuredOutputError(LLMError):
    """The model never returned JSON that validated against the schema."""


def strip_markdown_fences(text: str) -> str:
    """Return the payload of the first markdown code fence, if any.

    Handles the three shapes free-tier models routinely produce::

        {"a": 1}
        ```json
        {"a": 1}
        ```
        Here is the JSON:
        ```
        {"a": 1}
        ```
    """
    if not text or not text.strip():
        return ""

    match = _FENCE_RE.search(text)
    if match:
        return match.group(1).strip()

    stripped = text.strip()
    if stripped.startswith("```"):
        # Unterminated or single-line fence: drop the opening marker and tag.
        remainder = stripped[3:].lstrip("`").lstrip()
        first_newline = remainder.find("\n")
        if first_newline != -1:
            remainder = remainder[first_newline + 1 :]
        if remainder.endswith("```"):
            remainder = remainder[:-3]
        return remainder.strip()
    return stripped


def extract_json_object(text: str) -> str:
    """Extract the outermost ``{...}`` object from a model response.

    Raises:
        ValueError: when no JSON object delimiters are present.
    """
    cleaned = strip_markdown_fences(text)
    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start == -1 or end == -1 or end <= start:
        raise ValueError("no JSON object found in model response")
    return cleaned[start : end + 1]


def _shorten(exc: BaseException, limit: int = 400) -> str:
    message = str(exc).replace("\n", " ")
    return message if len(message) <= limit else f"{message[:limit]}..."


class OpenRouterClient:
    """Async-free, dependency-light wrapper around the OpenRouter chat API.

    Args:
        settings: Injected settings; falls back to the cached global settings.
        client: Pre-built ``OpenAI`` compatible client (used by tests).
        max_retries: Extra parse attempts after the first one, per call.
        timeout: Per-request timeout in seconds passed to the SDK.
    """

    def __init__(
        self,
        *,
        settings: Settings | None = None,
        client: OpenAI | None = None,
        max_retries: int = 2,
        timeout: float = 90.0,
    ) -> None:
        self.settings = settings or get_settings()
        self.max_retries = max(0, int(max_retries))
        self.timeout = timeout
        self.last_usage: dict[str, Any] | None = None
        self.last_finish_reason: str | None = None
        self._client = client

    # ------------------------------------------------------------------ models
    @property
    def plan_model(self) -> str:
        return self.settings.openrouter_plan_model

    @property
    def fast_model(self) -> str:
        return self.settings.openrouter_fast_model

    @property
    def client(self) -> OpenAI:
        """Lazily build the SDK client so imports never need network access."""
        if self._client is None:
            self._client = OpenAI(
                base_url=self.settings.openrouter_base_url or DEFAULT_OPENROUTER_BASE_URL,
                api_key=self.settings.openrouter_api_key,
                timeout=self.timeout,
                default_headers={"X-Title": "AgentOps"},
            )
        return self._client

    def resolve_model(self, model: str | None = None, task: TaskKind = "plan") -> str:
        """Pick an explicit model, or the configured model for the task."""
        if model:
            return model
        if task == "plan":
            return self.plan_model
        if task == "fast":
            return self.fast_model
        raise ValueError(f"unknown task {task!r}; expected 'plan' or 'fast'")

    # ------------------------------------------------------------------- calls
    def complete(
        self,
        prompt: str,
        *,
        model: str | None = None,
        task: TaskKind = "plan",
        max_tokens: int | None = None,
        temperature: float = 0.2,
        system: str | None = None,
    ) -> str:
        """Return the model's plain-text answer."""
        messages = self._build_messages(prompt, system)
        return self._chat(
            messages,
            model=self.resolve_model(model, task),
            max_tokens=self._resolve_max_tokens(max_tokens),
            temperature=temperature,
        )

    def structured(
        self,
        prompt: str,
        schema: type[ModelT],
        *,
        model: str | None = None,
        task: TaskKind = "plan",
        max_tokens: int | None = None,
        temperature: float = 0.0,
        system: str | None = None,
    ) -> ModelT:
        """Return ``prompt``'s answer parsed into ``schema``.

        The model is asked for JSON matching ``schema``'s JSON Schema. Markdown
        fences and surrounding prose are stripped before validation. On a parse
        or validation failure the model is shown its own bad answer and asked
        to correct it, up to ``max_retries`` extra times.

        Raises:
            StructuredOutputError: when every attempt was invalid.
        """
        if not prompt.strip():
            raise ValueError("prompt must not be empty")
        resolved_model = self.resolve_model(model, task)
        json_schema = json.dumps(schema.model_json_schema(), indent=2)
        messages = self._build_messages(
            f"{prompt.strip()}\n\n"
            "Respond with a JSON object that validates against this JSON Schema:\n"
            f"{json_schema}",
            system or DEFAULT_JSON_SYSTEM_PROMPT,
        )

        attempts = self.max_retries + 1
        last_error: BaseException | None = None

        for attempt in range(1, attempts + 1):
            try:
                content = self._chat(
                    messages,
                    model=resolved_model,
                    max_tokens=self._resolve_max_tokens(max_tokens),
                    temperature=temperature,
                )
            except _EmptyCompletionError as exc:
                # _chat already retried empty completions with backoff.
                last_error = exc
                break
            try:
                return schema.model_validate_json(extract_json_object(content))
            except ValueError as exc:  # includes pydantic.ValidationError
                last_error = exc
                logger.warning(
                    "Failed to parse %s JSON from model %r "
                    "(attempt %d/%d, finish_reason=%r): %s",
                    schema.__name__,
                    resolved_model,
                    attempt,
                    attempts,
                    self.last_finish_reason,
                    _shorten(exc),
                )
                if attempt < attempts:
                    # K3 requires reasoning_content in prior assistant messages.
                    # Send the correction as a fresh request with the original prompt.
                    if self._uses_kimi_k3(resolved_model):
                        messages = messages[:2]
                    else:
                        messages.append({"role": "assistant", "content": content})
                    messages.append(
                        {
                            "role": "user",
                            "content": (
                                "That reply was not valid JSON for the schema "
                                f"({_shorten(exc)}). Reply again with ONLY the "
                                "corrected JSON object."
                            ),
                        }
                    )

        raise StructuredOutputError(
            f"model {resolved_model!r} failed to produce valid "
            f"{schema.__name__} JSON after {attempts} attempt(s): {_shorten(last_error or '')}"
        )

    def close(self) -> None:
        """Release the underlying HTTP client, if it was ever created."""
        if self._client is not None:
            close = getattr(self._client, "close", None)
            if callable(close):
                close()

    # ---------------------------------------------------------------- internals
    @staticmethod
    def _build_messages(prompt: str, system: str | None) -> list[dict[str, str]]:
        prompt = prompt.strip()
        if not prompt:
            raise ValueError("prompt must not be empty")
        messages: list[dict[str, str]] = []
        if system:
            messages.append({"role": "system", "content": system})
        messages.append({"role": "user", "content": prompt})
        return messages

    def _is_local_ollama(self) -> bool:
        parsed = urlsplit(self.settings.openrouter_base_url)
        host = (parsed.hostname or "").lower()
        return host in {"localhost", "127.0.0.1"} and parsed.port == 11434

    def _is_remote_high_budget(self) -> bool:
        host = (urlsplit(self.settings.openrouter_base_url).hostname or "").lower()
        return host.endswith("generativelanguage.googleapis.com") or host.endswith(
            "openrouter.ai"
        )

    def _resolve_max_tokens(self, max_tokens: int | None) -> int:
        if max_tokens is not None:
            return max_tokens
        if self._is_local_ollama():
            return LOCAL_OLLAMA_MAX_TOKENS
        if self._is_remote_high_budget():
            return REMOTE_MAX_TOKENS
        return DEFAULT_MAX_TOKENS

    def _uses_kimi_k3(self, model: str) -> bool:
        host = urlsplit(self.settings.openrouter_base_url).hostname
        return host in {"api.moonshot.ai", "api.moonshot.cn"} and model in {
            "kimi-k3", "kimi-k3.1-pro", "kimi-k3.1-pro-highspeed",
        }

    def _chat(
        self,
        messages: list[dict[str, str]],
        *,
        model: str,
        max_tokens: int | None = None,
        temperature: float,
    ) -> str:
        effective_max_tokens = self._resolve_max_tokens(max_tokens)
        # Kimi K3 fixes temperature at 1.0 and rejects other values.
        options: dict[str, Any] = {"temperature": temperature}
        if self._uses_kimi_k3(model):
            options = {"extra_body": {"reasoning_effort": "low"}}
        elif self._is_local_ollama():
            options["extra_body"] = {"think": False}
        elif "openrouter.ai" in self.settings.openrouter_base_url:
            # Mandatory-reasoning models (e.g. z-ai/glm-*) reject "none";
            # other OpenRouter models disable reasoning with "none" so tokens
            # go directly to message.content instead of exhausting max_tokens.
            effort = "minimal" if model.startswith("z-ai/") else "none"
            options["extra_body"] = {"reasoning": {"effort": effort}}
        retryable = (
            LLMError,
            openai.InternalServerError,
            openai.APIConnectionError,
            openai.RateLimitError,
        )
        for attempt in range(len(_CHAT_RETRY_BACKOFFS) + 1):
            try:
                response = self.client.chat.completions.create(
                    model=model,
                    messages=messages,
                    max_tokens=effective_max_tokens,
                    timeout=self.timeout,
                    **options,
                )
                choices = getattr(response, "choices", None)
                self.last_finish_reason = (
                    getattr(choices[0], "finish_reason", None) if choices else None
                )
                self.last_usage = self._usage_dict(getattr(response, "usage", None))
                return self._content(response)
            except retryable:
                if attempt >= len(_CHAT_RETRY_BACKOFFS):
                    raise
                time.sleep(_CHAT_RETRY_BACKOFFS[attempt])
        raise RuntimeError("unreachable retry loop exit")

    @staticmethod
    def _content(response: Any) -> str:
        choices = getattr(response, "choices", None)
        if not choices:
            raise _EmptyCompletionError("OpenRouter returned no choices")
        message = getattr(choices[0], "message", None)
        content = getattr(message, "content", None)
        if isinstance(content, list):
            content = "".join(
                part.get("text", "") for part in content if isinstance(part, dict)
            )
        if not isinstance(content, str) or not content.strip():
            raise _EmptyCompletionError("OpenRouter returned an empty message")
        return content.strip()

    @staticmethod
    def _usage_dict(usage: Any) -> dict[str, Any] | None:
        if usage is None:
            return None
        dump = getattr(usage, "model_dump", None)
        if callable(dump):
            return dict(dump())
        if hasattr(usage, "__dict__"):
            return dict(vars(usage))
        return None
