import logging
import random
import time
from collections.abc import Callable
from typing import TypeVar

import httpx

from doctorly.core.config import get_settings
from doctorly.core.llm import LLMConfigurationError

logger = logging.getLogger(__name__)
T = TypeVar("T")


class LLMProviderUnavailable(RuntimeError):
    """The configured language model did not respond after bounded retries."""


def _is_transient_provider_error(error: Exception) -> bool:
    if isinstance(error, (httpx.TransportError, ConnectionError, TimeoutError)):
        return True

    status_code = getattr(error, "status_code", None)
    if status_code is None:
        status_code = getattr(error, "code", None)
    return isinstance(status_code, int) and (
        status_code in {408, 425, 429} or 500 <= status_code <= 599
    )


def invoke_with_retry(operation: Callable[[], T]) -> T:
    attempts = 3
    for attempt in range(attempts):
        try:
            return operation()
        except Exception as error:
            if isinstance(error, LLMConfigurationError):
                raise
            if not _is_transient_provider_error(error):
                logger.warning(
                    "LLM provider request failed",
                    extra={
                        "attempt": attempt + 1,
                        "error_type": type(error).__name__,
                        "provider_status": getattr(error, "status_code", None),
                    },
                )
                raise
            if attempt + 1 == attempts:
                logger.warning(
                    "LLM provider remained unavailable after retries",
                    extra={
                        "attempt": attempt + 1,
                        "error_type": type(error).__name__,
                        "provider_status": getattr(error, "status_code", None),
                    },
                )
                raise LLMProviderUnavailable(
                    "The patient-support assistant is temporarily unavailable."
                ) from error

            delay = min(0.25 * (2**attempt), 1.5) + random.uniform(0, 0.15)
            logger.info(
                "Retrying transient LLM provider failure",
                extra={
                    "attempt": attempt + 1,
                    "error_type": type(error).__name__,
                    "provider_status": getattr(error, "status_code", None),
                    "retry_delay_seconds": round(delay, 2),
                },
            )
            time.sleep(delay)

    raise RuntimeError("LLM retry loop exited unexpectedly")
