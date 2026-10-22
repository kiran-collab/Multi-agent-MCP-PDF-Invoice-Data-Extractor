"""Minimal async retry with exponential backoff and full jitter."""

from __future__ import annotations

import asyncio
import logging
import random
from collections.abc import Awaitable, Callable
from typing import TypeVar

T = TypeVar("T")

logger = logging.getLogger(__name__)


async def retry_async(
    fn: Callable[[], Awaitable[T]],
    *,
    attempts: int,
    retry_on: tuple[type[BaseException], ...],
    base_delay: float = 0.5,
    max_delay: float = 10.0,
    description: str = "operation",
    on_retry: Callable[[BaseException], Awaitable[None]] | None = None,
) -> T:
    """Call `fn` up to `attempts` times, retrying only on `retry_on` exceptions."""
    for attempt in range(1, attempts + 1):
        try:
            return await fn()
        except retry_on as exc:
            if attempt == attempts:
                raise
            delay = random.uniform(0, min(max_delay, base_delay * 2 ** (attempt - 1)))  # noqa: S311 - jitter, not crypto  # nosec B311
            logger.warning(
                "%s failed (attempt %d/%d), retrying in %.2fs: %s",
                description,
                attempt,
                attempts,
                delay,
                exc,
                extra={"attempt": attempt},
            )
            if on_retry is not None:
                await on_retry(exc)
            await asyncio.sleep(delay)
    raise AssertionError("unreachable")  # pragma: no cover
