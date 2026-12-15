import threading

import httpx
import pytest
from openai import BadRequestError, RateLimitError

from dreamscape.config import Settings
from dreamscape.llm import (
    LLMError,
    Provider,
    ProviderChain,
    RateLimiter,
    complete_json,
    parse_json_object,
    retry_delay,
)


@pytest.mark.parametrize(
    "raw",
    [
        '{"a": 1}',
        '```json\n{"a": 1}\n```',
        'Sure! Here it is: {"a": 1} Hope that helps.',
    ],
)
def test_parse_json_object_tolerates_wrapping(raw):
    assert parse_json_object(raw) == {"a": 1}


@pytest.mark.parametrize("raw", ["no braces here", "[1, 2, 3]"])
def test_parse_json_object_rejects_non_objects(raw):
    with pytest.raises(ValueError):
        parse_json_object(raw)


def test_complete_json_retries_once():
    replies = iter(["oops", '{"ok": true}'])

    class Flaky:
        def complete(self, system, user, **kwargs):
            return next(replies)

    assert complete_json(Flaky(), "sys", "user") == {"ok": True}


class FakeProvider(Provider):
    def __init__(self, name, reply=None, error=None):
        super().__init__(name, "http://unused", "key", {"fast": "m"})
        self.reply, self.error = reply, error

    def complete(self, *args, **kwargs):
        if self.error:
            raise self.error
        return self.reply


def test_chain_falls_back_to_next_provider():
    chain = ProviderChain([FakeProvider("a", error=TimeoutError("slow")), FakeProvider("b", reply="hi")])
    assert chain.complete("s", "u") == "hi"


def test_chain_reports_every_failure():
    chain = ProviderChain([FakeProvider("a", error=ValueError("x")), FakeProvider("b", error=ValueError("y"))])
    with pytest.raises(LLMError, match="a: x"):
        chain.complete("s", "u")


def test_chain_without_keys_explains_what_to_do():
    with pytest.raises(LLMError, match="GROQ_API_KEY"):
        ProviderChain.from_settings(Settings())


def _error(cls, status, message, headers=None):
    response = httpx.Response(status, headers=headers or {}, request=httpx.Request("POST", "http://test"))
    return cls(message, response=response, body=None)


class _Completions:
    def __init__(self, outcomes):
        self.outcomes = list(outcomes)
        self.calls = []

    def create(self, **kwargs):
        self.calls.append(kwargs)
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        message = type("Message", (), {"content": outcome})
        return type("Response", (), {"choices": [type("Choice", (), {"message": message})]})


def _provider_with(outcomes, model="openai/gpt-oss-20b"):
    provider = Provider("groq", "http://unused", "key", {"fast": model})
    completions = _Completions(outcomes)
    provider._client = type("Client", (), {"chat": type("Chat", (), {"completions": completions})})
    return provider, completions


def _call(provider, json_mode=True):
    return provider.complete("s", "u", tier="fast", temperature=0.5, max_tokens=100, json_mode=json_mode)


@pytest.mark.parametrize(
    ("message", "headers", "expected"),
    [
        ("Please try again in 6s.", {}, 6.5),
        ("Please try again in 142.5ms.", {}, 0.6425),
        ("slow down", {"retry-after": "3"}, 3.5),
        ("no hint here", {}, 5.0),
        ("Please try again in 900s.", {}, 60.0),
    ],
)
def test_retry_delay(message, headers, expected):
    assert retry_delay(_error(RateLimitError, 429, message, headers)) == pytest.approx(expected)


class FakeClock:
    """Deterministic monotonic clock: sleeping advances time instead of blocking."""

    def __init__(self):
        self.now = 1000.0
        self.sleeps = []

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds


def test_rate_limit_is_retried_after_suggested_wait(monkeypatch):
    clock = FakeClock()
    monkeypatch.setattr("dreamscape.llm.time.monotonic", clock.monotonic)
    monkeypatch.setattr("dreamscape.llm.time.sleep", clock.sleep)
    sleeps = clock.sleeps
    provider, completions = _provider_with([_error(RateLimitError, 429, "try again in 2s"), '{"ok": 1}'])
    assert _call(provider) == '{"ok": 1}'
    assert sleeps == [pytest.approx(2.5)]
    assert len(completions.calls) == 2


def test_rejected_json_mode_falls_back_to_plain_output():
    provider, completions = _provider_with([_error(BadRequestError, 400, "Failed to validate JSON"), '{"ok": 1}'])
    assert _call(provider) == '{"ok": 1}'
    assert "response_format" in completions.calls[0]
    assert "response_format" not in completions.calls[1]


def test_other_bad_requests_are_not_retried():
    provider, _ = _provider_with([_error(BadRequestError, 400, "model not found")])
    with pytest.raises(BadRequestError):
        _call(provider)


def test_reasoning_effort_only_for_reasoning_models():
    provider, completions = _provider_with(["x"])
    _call(provider, json_mode=False)
    assert completions.calls[0]["reasoning_effort"] == "low"

    provider, completions = _provider_with(["x"], model="some-other-model")
    _call(provider, json_mode=False)
    assert "reasoning_effort" not in completions.calls[0]


def test_provider_limiter_spaces_requests(monkeypatch):
    clock = FakeClock()
    monkeypatch.setattr("dreamscape.llm.time.monotonic", clock.monotonic)
    monkeypatch.setattr("dreamscape.llm.time.sleep", clock.sleep)
    provider = Provider("groq", "http://unused", "key", {"fast": "m"}, requests_per_minute=10)
    provider.limiter.acquire()
    clock.now += 1.0  # first call took 1s
    provider.limiter.acquire()
    assert clock.sleeps == [pytest.approx(5.0)]


def test_limiter_spaces_requests_evenly():
    clock = FakeClock()
    limiter = RateLimiter(30, clock=clock.monotonic, sleep=clock.sleep)  # one request every 2s
    for _ in range(3):
        limiter.acquire()
    assert clock.sleeps == [pytest.approx(2.0), pytest.approx(2.0)]


def test_limiter_without_rpm_only_honours_pauses():
    clock = FakeClock()
    limiter = RateLimiter(0, clock=clock.monotonic, sleep=clock.sleep)
    limiter.acquire()
    limiter.acquire()
    assert clock.sleeps == []
    limiter.pause(4.0)
    limiter.acquire()
    assert clock.sleeps == [pytest.approx(4.0)]


def test_pause_after_429_holds_back_other_callers(monkeypatch):
    """A 429 seen by one job must delay the next request of every job sharing the provider."""
    clock = FakeClock()
    monkeypatch.setattr("dreamscape.llm.time.monotonic", clock.monotonic)
    monkeypatch.setattr("dreamscape.llm.time.sleep", clock.sleep)
    provider, _ = _provider_with([_error(RateLimitError, 429, "try again in 3s"), "a", "b"])
    assert _call(provider, json_mode=False) == "a"  # job 1: rejected once, waits 3.5s, succeeds
    clock.sleeps.clear()
    provider.limiter.pause(3.5)  # another 429 just now
    assert _call(provider, json_mode=False) == "b"  # job 2 on the same provider waits too
    assert clock.sleeps == [pytest.approx(3.5)]


def test_shared_limiter_spaces_concurrent_threads():
    """Real threads and a real clock: N callers through one limiter take ~(N-1) intervals."""
    import time

    limiter = RateLimiter(1200)  # 50ms apart
    starts = []
    lock = threading.Lock()

    def worker():
        limiter.acquire()
        with lock:
            starts.append(time.monotonic())

    threads = [threading.Thread(target=worker) for _ in range(5)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    starts.sort()
    gaps = [b - a for a, b in zip(starts, starts[1:], strict=False)]
    assert min(gaps) >= 0.04  # small slack for scheduler jitter


def test_waiting_caller_rechecks_pause_set_while_it_slept():
    clock = FakeClock()
    limiter = RateLimiter(60, clock=clock.monotonic, sleep=None)
    limiter.acquire()  # first slot is free; next one is 1s later

    def sleep_and_get_rate_limited(seconds):
        clock.sleeps.append(seconds)
        clock.now += seconds
        if len(clock.sleeps) == 1:
            limiter.pause(10.0)  # another thread hit a 429 while we were waiting

    limiter._sleep = sleep_and_get_rate_limited
    limiter.acquire()
    assert clock.sleeps[0] == pytest.approx(1.0)
    assert sum(clock.sleeps) >= 11.0 - 1e-9
