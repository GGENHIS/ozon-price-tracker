import asyncio
import logging
from typing import Callable, Awaitable

from apscheduler.schedulers.asyncio import AsyncIOScheduler

logger = logging.getLogger(__name__)


def build_scheduler(check_func: Callable[[], Awaitable[None]]) -> AsyncIOScheduler:
    """Create scheduler; caller must call .start() inside a running event loop."""
    from proxy_manager import proxy_manager

    scheduler = AsyncIOScheduler(timezone="Europe/Moscow")

    # Price-check reminder every 6 hours
    scheduler.add_job(
        check_func,
        trigger="interval",
        hours=6,
        id="price_check",
        max_instances=1,
        replace_existing=True,
        misfire_grace_time=300,
    )

    # Proxy list refresh every hour (runs in thread pool — blocking I/O)
    async def _refresh_proxies():
        loop = asyncio.get_running_loop()
        await loop.run_in_executor(None, proxy_manager.refresh)
        logger.info("Proxy list refreshed. Stats: %s", proxy_manager.stats())

    scheduler.add_job(
        _refresh_proxies,
        trigger="interval",
        hours=1,
        id="proxy_refresh",
        max_instances=1,
        replace_existing=True,
        misfire_grace_time=120,
    )

    logger.info("Scheduler configured — price check/6h, proxy refresh/1h")
    return scheduler
