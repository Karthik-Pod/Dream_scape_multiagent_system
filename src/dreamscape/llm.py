"""LLM access: a provider chain over OpenAI-compatible endpoints, plus JSON helpers.

Groq and Gemini both expose OpenAI-compatible APIs, so one client library covers
both. Providers are tried in order; a provider without an API key is skipped.
"""

from __future__ import annotations

import json
import logging
import re
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Protocol

from .config import Settings

log = logging.getLogger(__name__)


class LLMError(RuntimeError):
    pass


class LLM(Protocol):
    def complete(
        self,
        system: str,
        user: str,
        *,
        tier: str = "fast",
        temperature: float = 0.7,
        max_tokens: int = 1024,
        json_mode: bool = False,
    ) -> str: ...


RETRY_HINT = re.compile(r"try again in ([\d.]+)\s*(ms|s)\b", re.IGNORECASE)
MAX_RETRY_WAIT = 60.0


def retry_delay(exc: Exception, default: float = 5.0) -> float:
    """Seconds to wait after a rate-limit error, from the Retry-After header or the error text."""
    response = getattr(exc, "response", None)
    header = response.headers.get("retry-after") if response is not None else None
    if header:
        try:
            return min(float(header) + 0.5, MAX_RETRY_WAIT)
        except ValueError:
            pass
    match = RETRY_HINT.search(str(exc))
    if match:
        seconds = float(match.group(1)) / (1000 if match.group(2).lower() == "ms" else 1)
        return min(seconds + 0.5, MAX_RETRY_WAIT)
    return default


class RateLimiter:
    """Thread-safe request pacing shared by every caller of one provider.

    Two rules, both enforced across threads:
    - requests start at least ``60 / requests_per_minute`` seconds apart (0 disables spacing);
    - after a 429, ``pause`` holds back *every* caller, not only the one that was rejected.

    Callers reserve a start slot under the lock and sleep outside it, so waiting threads
    don't serialise on the lock itself.
    """

    def __init__(self, requests_per_minute: int = 0, *, clock=None, sleep=None):
        self.interval = 60.0 / requests_per_minute if requests_per_minute > 0 else 0.0
        # Resolve time functions at call time so tests can patch dreamscape.llm.time.
        self._clock = clock or (lambda: time.monotonic())
        self._sleep = sleep or (lambda seconds: time.sleep(seconds))
        self._lock = threading.Lock()
        self._next_slot = 0.0
        self._paused_until = 0.0

    def acquire(self) -> None:
        """Block until this caller may send one request."""
        while True:
            with self._lock:
                now = self._clock()
                start = max(now, self._next_slot, self._paused_until)
                self._next_slot = start + self.interval
            if start > now:
                self._sleep(start - now)
            with self._lock:
                # A 429 seen by another thread while we slept moves the pause past our slot: wait again.
                if self._paused_until <= start:
                    return

    def pause(self, seconds: float) -> None:
        """Hold back all callers for `seconds` (e.g. the provider's suggested retry wait)."""
        with self._lock:
            self._paused_until = max(self._paused_until, self._clock() + seconds)


@dataclass
class Provider:
    name: str
    base_url: str
    api_key: str
    models: dict[str, str]
    supports_json_mode: bool = True
    requests_per_minute: int = 0  # 0 = no client-side limit
    max_rate_limit_retries: int = 6
    _client: Any = field(default=None, init=False, repr=False)
    limiter: RateLimiter = field(init=False, repr=False)

    def __post_init__(self) -> None:
        self.limiter = RateLimiter(self.requests_per_minute)

    def client(self):
        if self._client is None:
            from openai import OpenAI

            # Retries are handled here, where we can honour the provider's suggested wait.
            self._client = OpenAI(api_key=self.api_key, base_url=self.base_url, max_retries=0)
        return self._client

    def complete(self, system, user, *, tier, temperature, max_tokens, json_mode) -> str:
        from openai import BadRequestError, RateLimitError

        model = self.models.get(tier) or self.models["fast"]
        kwargs: dict[str, Any] = {
            "model": model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            "temperature": temperature,
            "max_tokens": max_tokens,
        }
        if "gpt-oss" in model:
            kwargs["reasoning_effort"] = "low"  # reasoning tokens count against max_tokens and rate limits
        use_json_mode = json_mode and self.supports_json_mode

        for attempt in range(self.max_rate_limit_retries + 1):
            if use_json_mode:
                kwargs["response_format"] = {"type": "json_object"}
            else:
                kwargs.pop("response_format", None)
            self.limiter.acquire()
            try:
                response = self.client().chat.completions.create(**kwargs)
            except RateLimitError as exc:
                if attempt == self.max_rate_limit_retries:
                    raise
                delay = retry_delay(exc)
                log.info("%s rate limited, pausing all callers for %.1fs", self.name, delay)
                self.limiter.pause(delay)  # the next acquire() waits it out, as do concurrent jobs
                continue
            except BadRequestError as exc:
                # Server-side JSON validation can reject output our own parser would accept.
                if use_json_mode and "json" in str(exc).lower():
                    log.info("%s rejected JSON mode output, retrying without it", self.name)
                    use_json_mode = False
                    continue
                raise
            content = response.choices[0].message.content
            if not content:
                raise LLMError(f"{self.name} returned an empty response")
            return content.strip()
        raise LLMError(f"{self.name}: gave up after repeated rate limiting")


class ProviderChain:
    """Tries each configured provider in order until one answers."""

    def __init__(self, providers: list[Provider]):
        self.providers = [p for p in providers if p.api_key]
        if not self.providers:
            raise LLMError(
                "No LLM provider configured. Set GROQ_API_KEY and/or GEMINI_API_KEY "
                "(see .env.example), or run with --offline."
            )

    @classmethod
    def from_settings(cls, settings: Settings) -> ProviderChain:
        return cls(
            [
                Provider(
                    "groq",
                    "https://api.groq.com/openai/v1",
                    settings.groq_api_key,
                    settings.groq_models,
                    requests_per_minute=settings.groq_requests_per_minute,
                ),
                Provider(
                    "gemini",
                    "https://generativelanguage.googleapis.com/v1beta/openai/",
                    settings.gemini_api_key,
                    settings.gemini_models,
                ),
            ]
        )

    def complete(self, system, user, *, tier="fast", temperature=0.7, max_tokens=1024, json_mode=False):
        errors = []
        for provider in self.providers:
            try:
                return provider.complete(
                    system,
                    user,
                    tier=tier,
                    temperature=temperature,
                    max_tokens=max_tokens,
                    json_mode=json_mode,
                )
            except Exception as exc:  # noqa: BLE001 - any provider failure means "try the next one"
                log.warning("%s failed: %s", provider.name, str(exc)[:200])
                errors.append(f"{provider.name}: {exc}")
        raise LLMError("All providers failed:\n" + "\n".join(errors))


_FENCE = re.compile(r"^```(?:json)?\s*|\s*```$", re.IGNORECASE)


def parse_json_object(text: str) -> dict:
    """Parse a JSON object from model output, tolerating code fences and surrounding prose."""
    cleaned = _FENCE.sub("", text.strip())
    try:
        value = json.loads(cleaned)
    except json.JSONDecodeError:
        start, end = cleaned.find("{"), cleaned.rfind("}")
        if start == -1 or end <= start:
            raise ValueError("no JSON object found in model output") from None
        value = json.loads(cleaned[start : end + 1])
    if not isinstance(value, dict):
        raise ValueError(f"expected a JSON object, got {type(value).__name__}")
    return value


def complete_json(llm: LLM, system: str, user: str, **kwargs) -> dict:
    """Ask for JSON; retry once with a stricter reminder if the first answer doesn't parse."""
    raw = llm.complete(system, user, json_mode=True, **kwargs)
    try:
        return parse_json_object(raw)
    except ValueError:
        log.info("Model returned invalid JSON, retrying once")
    raw = llm.complete(
        system + "\n\nReturn a single valid JSON object and nothing else.",
        user,
        json_mode=True,
        **kwargs,
    )
    return parse_json_object(raw)
