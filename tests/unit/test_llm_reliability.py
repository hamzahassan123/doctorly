import httpx
import pytest

from doctorly.services import llm_reliability
from doctorly.services.llm_reliability import (
    LLMProviderUnavailable,
    invoke_with_retry,
)


def test_retry_retries_transient_network_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = 0
    monkeypatch.setattr(llm_reliability.time, "sleep", lambda _delay: None)
    monkeypatch.setattr(llm_reliability.random, "uniform", lambda _a, _b: 0)

    def operation() -> str:
        nonlocal calls
        calls += 1
        if calls < 3:
            raise httpx.ConnectError("provider unavailable")
        return "response"

    assert invoke_with_retry(operation) == "response"
    assert calls == 3


def test_retry_exhaustion_raises_safe_provider_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = 0
    monkeypatch.setattr(llm_reliability.time, "sleep", lambda _delay: None)
    monkeypatch.setattr(llm_reliability.random, "uniform", lambda _a, _b: 0)

    def operation() -> None:
        nonlocal calls
        calls += 1
        raise httpx.ReadTimeout("provider timed out")

    with pytest.raises(LLMProviderUnavailable):
        invoke_with_retry(operation)
    assert calls == 3


def test_non_transient_errors_are_not_misclassified() -> None:
    error = ValueError("invalid structured model response")

    def operation() -> None:
        raise error

    with pytest.raises(ValueError) as raised:
        invoke_with_retry(operation)

    assert raised.value is error
