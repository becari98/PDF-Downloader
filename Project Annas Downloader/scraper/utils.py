"""
utils.py
Utilitários: sanitização de nomes de arquivo, helpers de delay
e funções auxiliares diversas.
"""

import re
import asyncio
import random
from pathlib import Path
from urllib.parse import urlparse, unquote
import re


def build_filename_from_url(file_url: str, max_len: int = 180) -> str:
    """
    Preserva o nome original do arquivo presente na URL,
    removendo apenas caracteres inválidos e excesso de tamanho.
    """
    parsed = urlparse(file_url)
    original_name = Path(parsed.path).name
    original_name = unquote(original_name)

    if not original_name:
        return "unnamed_file"

    stem = Path(original_name).stem
    suffix = Path(original_name).suffix

    stem = sanitize_filename(stem, max_len=max_len - len(suffix))

    return f"{stem}{suffix.lower()}"

def sanitize_filename(name: str, max_len: int = 180) -> str:
    sanitized = re.sub(r'[\\/:*?"<>|]', "", name)
    sanitized = re.sub(r"\s+", " ", sanitized).strip()
    sanitized = sanitized.rstrip(". ")
    sanitized = sanitized[:max_len]
    return sanitized or "unnamed"


async def random_delay(min_sec: float = 2.0, max_sec: float = 6.0) -> None:
    """Delay aleatório para evitar flood."""
    delay = random.uniform(min_sec, max_sec)
    await asyncio.sleep(delay)


def ensure_dirs(*paths: str) -> None:
    """Cria diretórios necessários se não existirem."""
    for p in paths:
        Path(p).mkdir(parents=True, exist_ok=True)


def human_size(size_bytes: int) -> str:
    """Converte bytes em representação legível."""
    for unit in ["B", "KB", "MB", "GB"]:
        if size_bytes < 1024.0:
            return f"{size_bytes:.1f} {unit}"
        size_bytes /= 1024.0
    return f"{size_bytes:.1f} TB"
