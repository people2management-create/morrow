from __future__ import annotations

import logging
import time
from collections.abc import Callable

from app import config
from app.channels.service import process_update
from app.channels.telegram import TelegramAPIError, TelegramAdapter

logger = logging.getLogger("morrow.channels.poll")


def run_polling(
    adapter: TelegramAdapter,
    *,
    stop_requested: Callable[[], bool] = lambda: False,
    retry_delay_seconds: float = 2.0,
    sleep: Callable[[float], None] = time.sleep,
) -> None:
    """Long-poll updates until stopped; tests inject only a fake adapter."""
    offset: int | None = None
    while not stop_requested():
        try:
            updates = adapter.get_updates(offset=offset, timeout_seconds=30)
        except TelegramAPIError:
            logger.warning("Telegram polling request failed; retrying")
            sleep(max(0.0, retry_delay_seconds))
            continue
        for update in updates:
            try:
                process_update(adapter, update)
            except TelegramAPIError:
                logger.warning("Telegram update delivery failed")
            update_id = update.get("update_id")
            if isinstance(update_id, int) and not isinstance(update_id, bool):
                offset = max(offset or 0, update_id + 1)


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    if not config.channels_enabled():
        logger.info("Telegram polling is disabled (CHANNELS_ENABLED=0)")
        return 0
    if config.telegram_mode() != "poll":
        logger.error("TELEGRAM_MODE is not poll; refusing to start")
        return 2
    if not config.telegram_bot_token():
        logger.error("TELEGRAM_BOT_TOKEN is not configured; value is not shown")
        return 2

    adapter = TelegramAdapter()
    try:
        run_polling(adapter)
    except KeyboardInterrupt:
        logger.info("Telegram polling stopped")
    finally:
        adapter.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
