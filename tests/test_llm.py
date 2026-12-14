import httpx
import pytest
from openai import BadRequestError, RateLimitError

from dreamscape.config import Settings
from dreamscape.llm import LLMError, Provider, ProviderChain, complete_json, parse_json_object, retry_delay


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


def test_rate_limit_is_retried_after_suggested_wait(monkeypatch):
    sleeps = []
    monkeypatch.setattr("dreamscape.llm.time.sleep", sleeps.append)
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


def test_throttle_spaces_requests(monkeypatch):
    clock = iter([100.0, 100.0, 101.0, 107.0])
    sleeps = []
    monkeypatch.setattr("dreamscape.llm.time.monotonic", lambda: next(clock))
    monkeypatch.setattr("dreamscape.llm.time.sleep", sleeps.append)
    provider = Provider("groq", "http://unused", "key", {"fast": "m"}, requests_per_minute=10)
    provider._throttle()
    provider._throttle()
    assert sleeps == [pytest.approx(5.0)]
