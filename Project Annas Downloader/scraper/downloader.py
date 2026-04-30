"""
downloader.py
MirrorResolver: resolve a URL final a partir de páginas /slow_download/...
Downloader: realiza download, verifica integridade e salva arquivo renomeado.
"""

import re
import asyncio
import random
import logging
import aiofiles
from pathlib import Path
from typing import Optional

import aiohttp
from playwright.async_api import Page, BrowserContext

from .utils import random_delay, build_filename_from_url, human_size


LOGGER = logging.getLogger("scraper")

RE_FINAL_URL = re.compile(r"writeText\('([^']+)'\)")
RE_HTTP_URL  = re.compile(r"https?://\S+")

ALLOWED_EXTENSIONS = {".pdf", ".epub"}
MIN_SIZE_BYTES     = 50 * 1024  # 50 KB


# ---------------------------------------------------------------------------
# MirrorResolver
# ---------------------------------------------------------------------------

class MirrorResolver:
    """
    Abre cada página /slow_download/... e localiza a URL final do arquivo.
    Testa mirrors em ordem até encontrar URL válida e ativa.
    """

    def __init__(
        self,
        context: BrowserContext,
        delay_min: float = 2.0,
        delay_max: float = 6.0,
        retry_attempts: int = 5,
    ):
        self.context    = context
        self.delay_min  = delay_min
        self.delay_max  = delay_max
        self.retries    = retry_attempts

    async def resolve(self, slow_links: list[str]) -> Optional[str]:
        """
        Itera pelos mirrors e retorna a primeira URL final válida.
        Retorna None se todos os mirrors falharem.
        """
        for mirror_url in slow_links:
            final = await self._try_mirror(mirror_url)
            if final:
                LOGGER.info("[MirrorResolver] URL final resolvida: %s", final)
                return final
            LOGGER.warning("[MirrorResolver] Mirror indisponível: %s", mirror_url)

        LOGGER.error("[MirrorResolver] Todos os mirrors falharam.")
        return None

    async def _try_mirror(self, slow_url: str) -> Optional[str]:
        page = await self.context.new_page()

        try:
            LOGGER.debug("[MirrorResolver] Tentando mirror: %s", slow_url)
            await self._goto_with_retry(page, slow_url)

            # --------------------------------------------------
            # AGUARDA CHALLENGE / REDIRECT
            # --------------------------------------------------
            for _ in range(20):
                html = await page.content()

                if "DDoS-Guard" in html or "Checking your browser" in html:
                    LOGGER.debug("[MirrorResolver] DDoS-Guard detectado, aguardando...")
                    await asyncio.sleep(2)
                    continue

                break

            await page.wait_for_load_state("networkidle", timeout=15000)

            # --------------------------------------------------
            # VERIFICA REDIRECIONAMENTO DIRETO
            # --------------------------------------------------
            current_url = page.url
            if current_url.startswith("http") and "annas-archive.gl" not in current_url:
                return current_url

            html = await page.content()

            # Estratégia 1
            match = RE_FINAL_URL.search(html)
            if match:
                url = match.group(1).strip()
                if RE_HTTP_URL.match(url):
                    return url

            # Estratégia 2
            for link_match in RE_HTTP_URL.finditer(html):
                url = link_match.group(0).rstrip("\"'>;")
                if any(url.lower().endswith(ext) for ext in [".pdf", ".epub", ".mobi"]):
                    return url

            return None

        except Exception as e:
            LOGGER.error("[MirrorResolver] Erro no mirror %s: %s", slow_url, e)
            return None

        finally:
            await page.close()
            await random_delay(self.delay_min, self.delay_max)

    async def _goto_with_retry(self, page: Page, url: str) -> None:
        for attempt in range(1, self.retries + 1):
            try:
                await page.goto(url, wait_until="domcontentloaded", timeout=30_000)
                return

            except Exception as e:
                error_msg = str(e)

                # --------------------------------------------------
                # DOWNLOAD INICIADO PELO NAVEGADOR (não é erro real)
                # --------------------------------------------------
                if "ERR_ABORTED" in error_msg:
                    LOGGER.info(
                        "[MirrorResolver] Navegação interrompida por início de download: %s",
                        url
                    )
                    return

                wait = random.uniform(2, 8)

                LOGGER.warning(
                    "[MirrorResolver] Tentativa %d/%d falhou (%s). Aguardando %.1fs.",
                    attempt,
                    self.retries,
                    e,
                    wait
                )

                if attempt == self.retries:
                    raise

                await asyncio.sleep(wait)


# ---------------------------------------------------------------------------
# Downloader
# ---------------------------------------------------------------------------

class Downloader:
    """
    Realiza download do arquivo a partir da URL final.
    Verifica: status HTTP, content-length, extensão, tamanho mínimo.
    Salva com nome sanitizado no padrão: Autor - Ano - Título.ext
    """

    def __init__(
        self,
        download_dir: str = "./data/downloads",
        allowed_extensions: Optional[set] = None,
        min_size_bytes: int = MIN_SIZE_BYTES,
        retry_attempts: int = 5,
    ):
        self.download_dir       = Path(download_dir)
        self.allowed_extensions = allowed_extensions or ALLOWED_EXTENSIONS
        self.min_size_bytes     = min_size_bytes
        self.retries            = retry_attempts
        self.download_dir.mkdir(parents=True, exist_ok=True)

    async def download(
        self,
        final_url: str,
        metadata: dict,
    ) -> Optional[str]:
        """
        Baixa o arquivo e retorna o caminho local.
        Retorna None em caso de falha.
        """
        extension = self._infer_extension(final_url, metadata.get("extension", ""))

        if extension not in self.allowed_extensions:
            LOGGER.warning(
                "[Downloader] Extensão não permitida: '%s' para %s",
                extension, final_url
            )
            return None

        filename = build_filename_from_url(final_url)
        
        dest_path = self.download_dir / filename

        # Evita re-download se arquivo já existe e tem tamanho adequado
        if dest_path.exists() and dest_path.stat().st_size >= self.min_size_bytes:
            LOGGER.info("[Downloader] Arquivo já existente: %s", dest_path)
            return str(dest_path)

        for attempt in range(1, self.retries + 1):
            try:
                result = await self._fetch(final_url, dest_path)
                if result:
                    LOGGER.info(
                        "[Downloader] ✔ Download concluído: %s (%s)",
                        filename, human_size(dest_path.stat().st_size)
                    )
                    return str(dest_path)
            except Exception as e:
                wait = random.uniform(2, 8)
                LOGGER.warning(
                    "[Downloader] Tentativa %d/%d falhou (%s). Aguardando %.1fs.",
                    attempt, self.retries, e, wait
                )
                if attempt == self.retries:
                    LOGGER.error("[Downloader] ✘ Falha definitiva: %s", final_url)
                    return None
                await asyncio.sleep(wait)

        return None

    async def _fetch(self, url: str, dest: Path) -> bool:
        headers = {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/122.0.0.0 Safari/537.36"
            )
        }

        async with aiohttp.ClientSession() as session:
            async with session.get(url, headers=headers, timeout=aiohttp.ClientTimeout(total=120)) as resp:

                if resp.status != 200:
                    LOGGER.warning("[Downloader] Status HTTP %d para %s", resp.status, url)
                    return False

                # Verificação de content-length
                content_length = int(resp.headers.get("Content-Length", 0))
                if content_length and content_length < self.min_size_bytes:
                    LOGGER.warning(
                        "[Downloader] Arquivo muito pequeno: %s (%s)",
                        url, human_size(content_length)
                    )
                    return False

                # Gravação incremental
                async with aiofiles.open(dest, "wb") as f:
                    total = 0
                    async for chunk in resp.content.iter_chunked(8192):
                        await f.write(chunk)
                        total += len(chunk)

                # Verificação pós-download
                if total < self.min_size_bytes:
                    dest.unlink(missing_ok=True)
                    LOGGER.warning(
                        "[Downloader] Arquivo rejeitado pós-download (tamanho insuficiente): %s",
                        human_size(total)
                    )
                    return False

        return True

    def _infer_extension(self, url: str, fallback: str) -> str:
        """Infere extensão a partir da URL; usa fallback dos metadados."""
        url_lower = url.lower().split("?")[0]
        for ext in [".pdf", ".epub", ".mobi"]:
            if url_lower.endswith(ext):
                return ext
        # fallback dos metadados
        if fallback and fallback.startswith("."):
            return fallback
        if fallback:
            return f".{fallback}"
        return ".pdf"  # último recurso
