import os
from unittest.mock import patch

import pytest
from langsmith import Client, traceable, tracing_context

from doctorly.core.config import Settings, configure_langsmith, get_settings


def test_cors_origins_read_from_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(
        "CORS_ORIGINS",
        "https://doctorly.example, https://staff.doctorly.example",
    )

    settings = Settings(_env_file=None)
    origins = [
        origin.strip() for origin in settings.cors_origins.split(",") if origin.strip()
    ]

    assert origins == [
        "https://doctorly.example",
        "https://staff.doctorly.example",
    ]


def test_langsmith_hide_defaults_and_configuration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("LANGSMITH_HIDE_INPUTS", raising=False)
    monkeypatch.delenv("LANGSMITH_HIDE_OUTPUTS", raising=False)

    settings = Settings(_env_file=None)
    assert settings.langsmith_hide_inputs is True
    assert settings.langsmith_hide_outputs is True

    monkeypatch.setenv("LANGSMITH_HIDE_INPUTS", "false")
    monkeypatch.setenv("LANGSMITH_HIDE_OUTPUTS", "false")

    configured = Settings(_env_file=None)
    assert configured.langsmith_hide_inputs is False
    assert configured.langsmith_hide_outputs is False


def test_configure_langsmith_applies_hide_settings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("LANGSMITH_HIDE_INPUTS", "true")
    monkeypatch.setenv("LANGSMITH_HIDE_OUTPUTS", "true")
    get_settings.cache_clear()

    configure_langsmith()

    assert os.environ["LANGSMITH_HIDE_INPUTS"] == "true"
    assert os.environ["LANGSMITH_HIDE_OUTPUTS"] == "true"


def test_patient_text_does_not_reach_trace_on_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("LANGSMITH_TRACING", "true")
    monkeypatch.setenv("LANGSMITH_HIDE_INPUTS", "true")
    monkeypatch.setenv("LANGSMITH_HIDE_OUTPUTS", "true")

    patient_text = "My private symptom is a severe headache"
    client = Client(
        api_key="test-key",
        hide_inputs=True,
        hide_outputs=True,
        auto_batch_tracing=False,
    )
    created: list[dict[str, object]] = []
    updated: list[dict[str, object]] = []

    def capture_create(*args: object, **kwargs: object) -> None:
        if "inputs" in kwargs:
            kwargs["inputs"] = client._hide_inputs(kwargs["inputs"])
        created.append(kwargs)

    def capture_update(*args: object, **kwargs: object) -> None:
        if "outputs" in kwargs:
            kwargs["outputs"] = client._hide_outputs(kwargs["outputs"])
        updated.append(kwargs)

    @traceable(client=client, exceptions_to_handle=(RuntimeError,))
    def failing_function(text: str) -> None:
        raise RuntimeError(f"Patient text: {text}")

    with (
        patch.object(Client, "create_run", side_effect=capture_create),
        patch.object(Client, "update_run", side_effect=capture_update),
        tracing_context(enabled=True, client=client),
        pytest.raises(RuntimeError),
    ):
        failing_function(patient_text)

    trace_payload = repr(created) + repr(updated)
    assert patient_text not in trace_payload
