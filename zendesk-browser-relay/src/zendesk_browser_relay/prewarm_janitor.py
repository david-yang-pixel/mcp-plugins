from __future__ import annotations

import asyncio
import logging
from typing import Protocol


logger = logging.getLogger("uvicorn.error")


class PreparedTabExpirer(Protocol):
    async def expire_prepared_tabs(self) -> int: ...


def prewarm_cleanup_interval_seconds(ttl_seconds: int) -> float:
    """Check a few times per TTL, but never busier than every 5 seconds."""
    return float(max(5, min(30, ttl_seconds // 3)))


async def run_prepared_tab_janitor(
    relay: PreparedTabExpirer,
    *,
    interval_seconds: float,
) -> None:
    """Close prewarmed ticket tabs that outlived their TTL without a /send."""
    while True:
        await asyncio.sleep(interval_seconds)
        try:
            closed = await relay.expire_prepared_tabs()
            if closed:
                logger.info("browser_relay_prepared_tabs_expired count=%s", closed)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - janitor must stay alive.
            logger.warning(
                "browser_relay_prepared_tab_janitor_failed error_type=%s",
                type(exc).__name__,
            )
