"""
Central logging setup. Call setup_logging() once, at bot startup, before
importing/using anything else that logs.
Creates logs/ and writes one file per day: logs/bot_YYYY-MM-DD.log
"""

import logging
import os
from datetime import datetime, timezone, timedelta

from config import LOG_FOLDER, IST


def setup_logging(level: int = logging.INFO) -> None:
    os.makedirs(LOG_FOLDER, exist_ok=True)
    log_filename = os.path.join(LOG_FOLDER, f"bot_{datetime.now(IST).strftime('%Y-%m-%d')}.log")

    logging.basicConfig(
        level=level,
        format="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
        handlers=[
            logging.FileHandler(log_filename, encoding="utf-8"),
            logging.StreamHandler(),
        ],
    )
    logging.getLogger(__name__).info("Logging initialized -> %s", log_filename)
