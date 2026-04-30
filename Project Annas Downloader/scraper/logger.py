"""
logger.py
LoggerManager: configura logging estruturado para arquivo e console.
Registra URLs, falhas, tempos e sucessos.
"""

import logging
import sys
from pathlib import Path
from datetime import datetime,UTC


class LoggerManager:
    def __init__(self, log_file: str = "./logs/scraper.log", level: int = logging.DEBUG):
        Path(log_file).parent.mkdir(parents=True, exist_ok=True)

        self.logger = logging.getLogger("scraper")
        self.logger.setLevel(level)

        if self.logger.handlers:
            self.logger.handlers.clear()

        # Handler para arquivo
        file_fmt = logging.Formatter(
            "%(asctime)s | %(levelname)-8s | %(message)s",
            datefmt="%Y-%m-%d %H:%M:%S"
        )
        fh = logging.FileHandler(log_file, encoding="utf-8")
        fh.setLevel(logging.DEBUG)
        fh.setFormatter(file_fmt)
        self.logger.addHandler(fh)

        # Handler para console
        console_fmt = logging.Formatter(
            "%(asctime)s | %(levelname)-8s | %(message)s",
            datefmt="%H:%M:%S"
        )
        ch = logging.StreamHandler(sys.stdout)
        ch.setLevel(logging.INFO)
        ch.setFormatter(console_fmt)
        self.logger.addHandler(ch)

    def get(self) -> logging.Logger:
        return self.logger

    # Métodos utilitários de conveniência

    def info(self, step: str, message: str, url: str = ""):
        self.logger.info(f"[{step}] {message}" + (f" | URL: {url}" if url else ""))

    def success(self, step: str, message: str, url: str = ""):
        self.logger.info(f"[{step}] ✔ {message}" + (f" | URL: {url}" if url else ""))

    def warning(self, step: str, message: str, url: str = ""):
        self.logger.warning(f"[{step}] ⚠ {message}" + (f" | URL: {url}" if url else ""))

    def error(self, step: str, message: str, url: str = ""):
        self.logger.error(f"[{step}] ✘ {message}" + (f" | URL: {url}" if url else ""))

    def debug(self, step: str, message: str):
        self.logger.debug(f"[{step}] {message}")
