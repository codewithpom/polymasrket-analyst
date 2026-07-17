"""Shared utilities: config loading, logging, HTTP session with polite rate limiting."""
from __future__ import annotations

import json
import logging
import logging.handlers
import os
import threading
import time
from pathlib import Path
from typing import Any

import requests

ROOT = Path(__file__).resolve().parent
DATA_DIR = ROOT / "data"
LOG_DIR = ROOT / "logs"
DATA_DIR.mkdir(exist_ok=True)
LOG_DIR.mkdir(exist_ok=True)

class ClientError(RuntimeError):
    """Deterministic HTTP 4xx (not 429) — do not retry."""

    def __init__(self, status: int, url: str):
        self.status = status
        super().__init__(f"HTTP {status} for {url}")


_CONFIG_CACHE: dict[str, Any] | None = None


def load_config() -> dict[str, Any]:
    global _CONFIG_CACHE
    if _CONFIG_CACHE is None:
        with open(ROOT / "config.json") as f:
            _CONFIG_CACHE = json.load(f)
    return _CONFIG_CACHE


CONFIG = load_config()

_LOGGERS: dict[str, logging.Logger] = {}


def get_logger(name: str) -> logging.Logger:
    if name in _LOGGERS:
        return _LOGGERS[name]
    logger = logging.getLogger(name)
    logger.setLevel(logging.INFO)
    logger.propagate = False
    if not logger.handlers:
        fmt = logging.Formatter(
            "%(asctime)s %(levelname)s %(name)s %(message)s",
            "%Y-%m-%dT%H:%M:%S",
        )
        fh = logging.handlers.RotatingFileHandler(
            LOG_DIR / f"{name}.log", maxBytes=5_000_000, backupCount=5
        )
        fh.setFormatter(fmt)
        logger.addHandler(fh)
        sh = logging.StreamHandler()
        sh.setFormatter(fmt)
        logger.addHandler(sh)
    _LOGGERS[name] = logger
    return logger


class RateLimitedSession:
    """A thread-safe requests session with a global minimum interval between
    calls and exponential backoff on HTTP 429."""

    def __init__(self, min_interval: float | None = None):
        self.session = requests.Session()
        self.session.headers.update({"User-Agent": "negrisk-arb/1.0"})
        self.min_interval = (
            min_interval
            if min_interval is not None
            else CONFIG.get("http_min_interval_sec", 0.12)
        )
        self._lock = threading.Lock()
        self._last = 0.0

    def _throttle(self) -> None:
        with self._lock:
            now = time.monotonic()
            wait = self.min_interval - (now - self._last)
            if wait > 0:
                time.sleep(wait)
            self._last = time.monotonic()

    def get(self, url: str, *, params: dict | None = None, timeout: float = 30,
            max_retries: int = 5) -> requests.Response:
        backoff = 2.0
        last_exc: Exception | None = None
        for attempt in range(max_retries):
            self._throttle()
            try:
                resp = self.session.get(url, params=params, timeout=timeout)
                if resp.status_code == 429:
                    ra = resp.headers.get("Retry-After")
                    delay = float(ra) if ra else backoff
                    time.sleep(min(delay, 30))
                    backoff = min(backoff * 2, 32)
                    continue
                # Non-429 client errors are deterministic (bad params, past-end
                # offset); don't waste retries — raise immediately.
                if 400 <= resp.status_code < 500:
                    raise ClientError(resp.status_code, url)
                resp.raise_for_status()
                return resp
            except ClientError:
                raise
            except requests.RequestException as exc:  # network / 5xx
                last_exc = exc
                time.sleep(min(backoff, 32))
                backoff = min(backoff * 2, 32)
        raise RuntimeError(f"GET failed after {max_retries} retries: {url}") from last_exc

    def get_json(self, url: str, *, params: dict | None = None,
                 timeout: float = 30) -> Any:
        return self.get(url, params=params, timeout=timeout).json()


def utcnow() -> float:
    return time.time()


def iso_now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def env_flag(name: str) -> bool:
    return os.environ.get(name, "").strip() in ("1", "true", "TRUE", "yes")
