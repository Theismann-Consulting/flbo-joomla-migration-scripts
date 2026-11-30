"""Run logging: timestamped file log (DEBUG) + console (INFO), with secrets masked."""
from __future__ import annotations

import logging
import subprocess
import sys
from pathlib import Path

from rich.logging import RichHandler

from .config import SECRET_ENV_KEYS, Site

FILE_FMT = "%(asctime)s %(levelname)-7s %(message)s"


class RedactFilter(logging.Filter):
    def __init__(self, secrets: list[str]):
        super().__init__()
        self.secrets = sorted({s for s in secrets if s and len(s) >= 4}, key=len, reverse=True)

    def add(self, value: str) -> None:
        if value and len(value) >= 4 and value not in self.secrets:
            self.secrets.append(value)
            self.secrets.sort(key=len, reverse=True)

    def filter(self, record: logging.LogRecord) -> bool:
        msg = record.getMessage()
        for s in self.secrets:
            if s in msg:
                msg = msg.replace(s, "********")
        record.msg, record.args = msg, None
        return True


def setup(site: Site, log_file: Path) -> tuple[logging.Logger, RedactFilter]:
    logger = logging.getLogger(f"jmig.run.{site.name}")
    logger.setLevel(logging.DEBUG)
    logger.handlers.clear()
    logger.propagate = False
    redact = RedactFilter([site.get(k) for k in SECRET_ENV_KEYS])

    fh = logging.FileHandler(log_file, encoding="utf-8")
    fh.setLevel(logging.DEBUG)
    fh.setFormatter(logging.Formatter(FILE_FMT))
    fh.addFilter(redact)
    logger.addHandler(fh)

    ch = RichHandler(show_path=False, markup=False, rich_tracebacks=False, log_time_format="%H:%M:%S")
    ch.setLevel(logging.INFO)
    ch.addFilter(redact)
    logger.addHandler(ch)
    log_file.chmod(0o600)
    return logger, redact


def notify(site: Site, title: str, message: str) -> None:
    """macOS notification (disable with JMIG_NOTIFY=0)."""
    if sys.platform != "darwin" or site.get("JMIG_NOTIFY", "1") in ("0", "false", "no"):
        return
    safe = lambda s: s.replace("\\", "").replace('"', "'")  # noqa: E731
    try:
        subprocess.run(["osascript", "-e", f'display notification "{safe(message)}" with title "{safe(title)}"'],
                       timeout=5, check=False, capture_output=True)
    except Exception:
        pass
