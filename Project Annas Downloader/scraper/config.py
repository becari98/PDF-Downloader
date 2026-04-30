"""
config.py
Carrega e valida configuração externa a partir de config.yaml.
"""

import yaml
from pathlib import Path
from dataclasses import dataclass, field
from typing import Optional


@dataclass
class Config:
    search_query: str
    start_page: int = 1
    max_pages: Optional[int] = None
    download_dir: str = "./data/downloads"
    headless: bool = True
    retry_attempts: int = 5
    delay_min: float = 2.0
    delay_max: float = 6.0
    allowed_extensions: list = field(default_factory=lambda: [".pdf", ".epub"])
    min_file_size_kb: int = 50
    log_file: str = "./logs/scraper.log"
    db_path: str = "./data/library.db"

    BASE_URL: str = "https://annas-archive.gl"

    def search_url(self, page: int) -> str:
        import urllib.parse
        q = urllib.parse.quote(self.search_query)
        return (
            f"{self.BASE_URL}/search"
            f"?index=&page={page}&sort=newest&display=list_compact&q={q}"
        )


def load_config(path: str = "config.yaml") -> Config:
    config_path = Path(path)
    if not config_path.exists():
        raise FileNotFoundError(f"Arquivo de configuração não encontrado: {path}")

    with open(config_path, "r", encoding="utf-8") as f:
        raw = yaml.safe_load(f)

    return Config(
        search_query=raw.get("search_query", ""),
        start_page=raw.get("start_page", 1),
        max_pages=raw.get("max_pages"),
        download_dir=raw.get("download_dir", "./data/downloads"),
        headless=raw.get("headless", True),
        retry_attempts=raw.get("retry_attempts", 5),
        delay_min=raw.get("delay_min", 2.0),
        delay_max=raw.get("delay_max", 6.0),
        allowed_extensions=raw.get("allowed_extensions", [".pdf", ".epub"]),
        min_file_size_kb=raw.get("min_file_size_kb", 50),
        log_file=raw.get("log_file", "./logs/scraper.log"),
        db_path=raw.get("db_path", "./data/library.db"),
    )
