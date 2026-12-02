"""Provider abstraction for OpenAI-compatible chat completion endpoints.

Design constraints:

* **No SDK dependency.** vLLM, Ollama, llama.cpp server, DeepSeek, OpenAI, Azure
  and every other OpenAI-compatible service speak the same `/chat/completions`
  JSON, so one stdlib `urllib` transport covers all of them.
* **Two routes.** Formalisation needs a *reasoning* model for planning and
  repair diagnosis and an *execution* model for emitting Lean code. They may be
  the same deployment (one config) or different ones (local 7B executor + remote
  reasoner).
* **No key ever logged.** API keys only travel in the `Authorization` header;
  `RouteConfig.redacted()` is what diagnostics are allowed to print.
"""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field, replace
from typing import Any, Callable

LOOPBACK_HOSTS = {"localhost", "127.0.0.1", "::1", "[::1]", "0.0.0.0"}


def is_loopback_url(url: str) -> bool:
    try:
        host = urllib.parse.urlsplit(url).hostname
    except ValueError:
        return False
    return (host or "").casefold() in LOOPBACK_HOSTS


class ProviderError(RuntimeError):
    """Raised when an LLM call fails after retries."""


@dataclass(frozen=True)
class HttpResult:
    status: int
    text: str
    headers: dict[str, str] = field(default_factory=dict)


Transport = Callable[[str, dict[str, str], bytes, float], HttpResult]


def urllib_transport(url: str, headers: dict[str, str], body: bytes, timeout: float) -> HttpResult:
    request = urllib.request.Request(url, data=body, headers=headers, method="POST")
    # P2: never send localhost requests through a system-defined proxy; a proxy
    # would answer HTTP 502 for the local Ollama/mock server.
    if is_loopback_url(url):
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    else:
        opener = urllib.request.build_opener()
    try:
        with opener.open(request, timeout=timeout) as response:
            text = response.read().decode("utf-8", "replace")
            return HttpResult(
                status=int(getattr(response, "status", 200)),
                text=text,
                headers={k.lower(): v for k, v in response.headers.items()},
            )
    except urllib.error.HTTPError as exc:
        return HttpResult(
            status=int(exc.code),
            text=exc.read().decode("utf-8", "replace"),
            headers={k.lower(): v for k, v in exc.headers.items()} if exc.headers else {},
        )
    except urllib.error.URLError as exc:
        raise ProviderError(f"transport error for {url}: {exc.reason}") from exc


@dataclass(frozen=True)
class RouteConfig:
    """One OpenAI-compatible deployment."""

    base_url: str
    model: str
    api_key: str = ""
    temperature: float = 0.2
    max_tokens: int = 8192
    timeout: float = 120.0
    extra_headers: dict[str, str] = field(default_factory=dict)

    @property
    def endpoint(self) -> str:
        return self.base_url.rstrip("/") + "/chat/completions"

    def redacted(self) -> dict[str, Any]:
        key = self.api_key
        masked = "***" if key else "(none)"
        return {
            "base_url": self.base_url,
            "model": self.model,
            "api_key": masked,
            "temperature": self.temperature,
            "max_tokens": self.max_tokens,
            "timeout": self.timeout,
        }


@dataclass(frozen=True)
class Completion:
    text: str
    reasoning: str | None
    model: str
    usage: dict[str, Any]
    raw: dict[str, Any]
    latency_s: float = 0.0

    def to_record(self) -> dict[str, Any]:
        return {
            "text": self.text,
            "reasoning": self.reasoning,
            "model": self.model,
            "usage": self.usage,
            "latency_s": round(self.latency_s, 3),
        }


def _content_to_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, dict) and item.get("type") in ("text", "output_text"):
                parts.append(str(item.get("text", "")))
            elif isinstance(item, str):
                parts.append(item)
        return "".join(parts)
    return "" if content is None else str(content)


class OpenAICompatibleProvider:
    """Minimal, retrying chat-completion client."""

    RETRY_STATUS = frozenset({408, 409, 425, 429, 500, 502, 503, 504})

    def __init__(
        self,
        config: RouteConfig,
        *,
        transport: Transport | None = None,
        retries: int = 3,
        backoff_seconds: float = 1.0,
        sleep: Callable[[float], None] = time.sleep,
        max_retry_after: float = 60.0,
        name: str = "openai-compatible",
    ) -> None:
        self.config = config
        self.transport = transport or urllib_transport
        self.retries = max(0, int(retries))
        self.backoff_seconds = backoff_seconds
        self._sleep = sleep
        self.max_retry_after = max_retry_after
        self.name = name

    def _headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        if self.config.api_key:
            headers["Authorization"] = f"Bearer {self.config.api_key}"
        headers.update(self.config.extra_headers)
        return headers

    def build_payload(
        self,
        messages: list[dict[str, str]],
        *,
        model: str | None = None,
        temperature: float | None = None,
        max_tokens: int | None = None,
        extra: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "model": model or self.config.model,
            "messages": messages,
            "temperature": self.config.temperature if temperature is None else temperature,
            "max_tokens": self.config.max_tokens if max_tokens is None else max_tokens,
            "stream": False,
        }
        if extra:
            payload.update(extra)
        return payload

    def complete(
        self,
        messages: list[dict[str, str]],
        *,
        model: str | None = None,
        temperature: float | None = None,
        max_tokens: int | None = None,
        extra: dict[str, Any] | None = None,
    ) -> Completion:
        payload = self.build_payload(messages, model=model, temperature=temperature, max_tokens=max_tokens, extra=extra)
        body = json.dumps(payload).encode("utf-8")
        last_error = "unknown error"
        started = time.monotonic()
        for attempt in range(self.retries + 1):
            try:
                response = self.transport(self.config.endpoint, self._headers(), body, self.config.timeout)
            except ProviderError as exc:
                last_error = str(exc)
            else:
                if 200 <= response.status < 300:
                    return self._parse(response, latency=time.monotonic() - started)
                last_error = f"HTTP {response.status}: {response.text[:400]}"
                if response.status not in self.RETRY_STATUS:
                    raise ProviderError(last_error)
            if attempt < self.retries:
                delay = self.backoff_seconds * (2 ** attempt)
                self._sleep(delay)
        raise ProviderError(f"provider call failed after {self.retries + 1} attempts: {last_error}")

    def _parse(self, response: HttpResult, *, latency: float) -> Completion:
        try:
            data = json.loads(response.text)
        except json.JSONDecodeError as exc:
            raise ProviderError(f"provider returned non-JSON response: {response.text[:400]}") from exc
        if "error" in data and not data.get("choices"):
            raise ProviderError(f"provider error: {json.dumps(data['error'])[:400]}")
        choices = data.get("choices") or []
        if not choices:
            raise ProviderError(f"provider response has no choices: {json.dumps(data)[:400]}")
        message = choices[0].get("message") or {}
        text = _content_to_text(message.get("content"))
        if not text and not message.get("reasoning_content"):
            finish = choices[0].get("finish_reason")
            raise ProviderError(f"provider returned empty content (finish_reason={finish!r})")
        reasoning = message.get("reasoning_content") or message.get("reasoning")
        return Completion(
            text=text,
            reasoning=str(reasoning) if reasoning else None,
            model=str(data.get("model") or self.config.model),
            usage=dict(data.get("usage") or {}),
            raw=data,
            latency_s=latency,
        )


class ScriptedProvider:
    """Deterministic provider used by tests and offline demos.

    Script items may be strings or callables `(messages) -> str`. Every call is
    recorded so a test can assert on the prompt that produced each completion.
    """

    def __init__(self, script: list[Any], *, name: str = "scripted", model: str = "scripted-1") -> None:
        self.script = list(script)
        self.name = name
        self.model = model
        self.calls: list[dict[str, Any]] = []

    def complete(self, messages: list[dict[str, str]], **kwargs: Any) -> Completion:
        self.calls.append({"messages": messages, "kwargs": kwargs})
        if not self.script:
            raise ProviderError("scripted provider exhausted")
        item = self.script.pop(0)
        if callable(item):
            text = item(messages)
        elif isinstance(item, Completion):
            return item
        else:
            text = str(item)
        return Completion(text=text, reasoning=None, model=self.model, usage={}, raw={}, latency_s=0.0)


# Backwards-friendly alias: many tests and docs refer to a "mock provider".
MockProvider = ScriptedProvider


@dataclass(frozen=True)
class RouterConfig:
    """Dual-route configuration: reasoner + executor may be different deployments."""

    base_url: str
    reasoning_model: str
    execution_model: str
    api_key: str = ""
    temperature: float = 0.2
    max_tokens: int = 8192
    timeout: float = 120.0
    reasoning_base_url: str | None = None
    execution_base_url: str | None = None
    reasoning_api_key: str | None = None
    execution_api_key: str | None = None
    extra_headers: dict[str, str] = field(default_factory=dict)

    def reasoning_route(self) -> RouteConfig:
        return RouteConfig(
            base_url=self.reasoning_base_url or self.base_url,
            model=self.reasoning_model,
            api_key=self.reasoning_api_key if self.reasoning_api_key is not None else self.api_key,
            temperature=self.temperature,
            max_tokens=self.max_tokens,
            timeout=self.timeout,
            extra_headers=dict(self.extra_headers),
        )

    def execution_route(self) -> RouteConfig:
        return RouteConfig(
            base_url=self.execution_base_url or self.base_url,
            model=self.execution_model,
            api_key=self.execution_api_key if self.execution_api_key is not None else self.api_key,
            temperature=self.temperature,
            max_tokens=self.max_tokens,
            timeout=self.timeout,
            extra_headers=dict(self.extra_headers),
        )

    def redacted(self) -> dict[str, Any]:
        return {
            "reasoning": self.reasoning_route().redacted(),
            "execution": self.execution_route().redacted(),
        }


class ProviderRouter:
    """Routes `reasoning` and `execution` calls to their providers."""

    ROUTES = ("reasoning", "execution")

    def __init__(
        self,
        reasoning: OpenAICompatibleProvider | ScriptedProvider,
        execution: OpenAICompatibleProvider | ScriptedProvider | None = None,
        *,
        transport: Transport | None = None,
        sleep: Callable[[float], None] = time.sleep,
        retries: int = 3,
        backoff_seconds: float = 1.0,
    ) -> None:
        self.reasoning = reasoning
        self.execution = execution or reasoning
        self._transport = transport
        self._sleep = sleep
        self._retries = retries
        self._backoff = backoff_seconds

    @classmethod
    def from_config(
        cls,
        config: RouterConfig,
        *,
        transport: Transport | None = None,
        sleep: Callable[[float], None] = time.sleep,
        retries: int = 3,
        backoff_seconds: float = 1.0,
    ) -> "ProviderRouter":
        reasoning = OpenAICompatibleProvider(
            config.reasoning_route(),
            transport=transport,
            retries=retries,
            backoff_seconds=backoff_seconds,
            sleep=sleep,
            name="reasoning",
        )
        execution = OpenAICompatibleProvider(
            config.execution_route(),
            transport=transport,
            retries=retries,
            backoff_seconds=backoff_seconds,
            sleep=sleep,
            name="execution",
        )
        return cls(reasoning, execution, transport=transport, sleep=sleep, retries=retries, backoff_seconds=backoff_seconds)

    def complete(self, route: str, messages: list[dict[str, str]], **kwargs: Any) -> Completion:
        if route not in self.ROUTES:
            raise ProviderError(f"unknown route {route!r}; expected one of {self.ROUTES}")
        provider = self.reasoning if route == "reasoning" else self.execution
        return provider.complete(messages, **kwargs)

    def models(self) -> dict[str, str]:
        def model_of(provider: Any) -> str:
            config = getattr(provider, "config", None)
            return str(getattr(config, "model", getattr(provider, "model", "unknown")))

        return {"reasoning": model_of(self.reasoning), "execution": model_of(self.execution)}

    def names(self) -> dict[str, str]:
        return {
            "reasoning": getattr(self.reasoning, "name", "reasoning"),
            "execution": getattr(self.execution, "name", "execution"),
        }


__all__ = [
    "Completion",
    "HttpResult",
    "MockProvider",
    "OpenAICompatibleProvider",
    "ProviderError",
    "ProviderRouter",
    "RouteConfig",
    "RouterConfig",
    "ScriptedProvider",
    "Transport",
    "urllib_transport",
]
