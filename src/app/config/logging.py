"""Centralized logging configuration for the multi-agent investment system."""

import logging.config
from typing import Final

# Module-level constant for logging configuration
_LOGGING_CONFIG: Final[dict] = {
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {
        "standard": {
            "format": "%(asctime)s - %(name)s - %(levelname)s - %(message)s",
            "datefmt": "%Y-%m-%d %H:%M:%S",
        },
    },
    "handlers": {
        "console": {
            "class": "logging.StreamHandler",
            "formatter": "standard",
            "level": "INFO",
            "stream": "ext://sys.stdout",
        },
    },
    "loggers": {
        "": {  # Root logger
            "handlers": ["console"],
            "level": "INFO",
            "propagate": True,
        },
        "httpx": {
            "level": "WARNING",
            "propagate": False,
        },
        "hishel": {
            "level": "WARNING",
            "propagate": False,
        },
    },
}


def setup_logging() -> None:
    """Initialize the logging system using the configuration dictionary."""
    logging.config.dictConfig(_LOGGING_CONFIG)
