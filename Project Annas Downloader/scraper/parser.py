"""
parser.py
SearchCollector: navega páginas de busca e coleta links /md5/...
ItemParser: abre páginas de item e extrai metadados + links slow_download.
"""

import re
import logging
import asyncio
import random
from typing import Optional

from playwright.async_api import Page, BrowserContext
from tenacity import (
    retry,
    stop_after_attempt,
    wait_random,
    retry_if_exception_type,
    before_sleep_log,
)

from .utils import random_delay


LOGGER = logging.getLogger("scraper")

# Padrões de extração
RE_MD5_LINK    = re.compile(r'href="(/md5/[a-f0-9]+)"')
RE_SLOW_DL     = re.compile(r'href="(/slow_download/[^"]+)"')
RE_FINAL_URL   = re.compile(r"writeText\('([^']+)'\)")

BASE_URL = "https://annas-archive.gl"


# ---------------------------------------------------------------------------
# SearchCollector
# ---------------------------------------------------------------------------

class SearchCollector:
    """
    Responsável por percorrer páginas de resultado e coletar
    todos os links /md5/... disponíveis.
    """

    def __init__(
        self,
        context: BrowserContext,
        base_url: str = BASE_URL,
        delay_min: float = 2.0,
        delay_max: float = 6.0,
        retry_attempts: int = 5,
    ):
        self.context    = context
        self.base_url   = base_url
        self.delay_min  = delay_min
        self.delay_max  = delay_max
        self.retries    = retry_attempts

    async def collect_page(self, page_url: str) -> list[str]:
        page = await self.context.new_page()

        try:
            LOGGER.info("[SearchCollector] Acessando: %s", page_url)
            await self._goto_with_retry(page, page_url)

            results = page.locator("div.mb-2 a[href^='/md5/']")
            count = await results.count()

            links = []
            for i in range(count):
                href = await results.nth(i).get_attribute("href")
                if href:
                    links.append(f"{self.base_url}{href}")

            unique = list(dict.fromkeys(links))

            LOGGER.info(
                "[SearchCollector] %d resultados válidos encontrados.",
                len(unique)
            )

            return unique

        except Exception as e:
            LOGGER.error("[SearchCollector] Falha: %s", e)
            return []

        finally:
            await page.close()
            await random_delay(self.delay_min, self.delay_max)

    async def collect_all(
        self,
        search_url_fn,
        start_page: int = 1,
        max_pages: Optional[int] = None,
    ) -> list[str]:
        """
        Itera sobre todas as páginas de busca até esgotar resultados
        ou atingir max_pages.
        """
        all_links: list[str] = []
        page = start_page

        while True:
            if max_pages and (page - start_page) >= max_pages:
                LOGGER.info("[SearchCollector] Limite de páginas atingido: %d", max_pages)
                break

            url = search_url_fn(page)
            links = await self.collect_page(url)

            if not links:
                LOGGER.info("[SearchCollector] Sem resultados na página %d. Encerrando coleta.", page)
                break

            all_links.extend(links)
            LOGGER.info("[SearchCollector] Total acumulado: %d links.", len(all_links))
            page += 1

        return list(dict.fromkeys(all_links))  # deduplica globalmente

    async def _goto_with_retry(self, page: Page, url: str) -> None:
        for attempt in range(1, self.retries + 1):
            try:
                await page.goto(url, wait_until="domcontentloaded", timeout=30_000)
                return
            except Exception as e:
                wait = random.uniform(2, 8)
                LOGGER.warning(
                    "[SearchCollector] Tentativa %d/%d falhou (%s). Aguardando %.1fs.",
                    attempt, self.retries, e, wait
                )
                if attempt == self.retries:
                    raise
                await asyncio.sleep(wait)


# ---------------------------------------------------------------------------
# ItemParser
# ---------------------------------------------------------------------------

class ItemParser:
    """
    Responsável por abrir a página de um item (/md5/...) e extrair:
    - metadados bibliográficos
    - links de slow_download
    """

    def __init__(
        self,
        context: BrowserContext,
        base_url: str = BASE_URL,
        delay_min: float = 2.0,
        delay_max: float = 6.0,
        retry_attempts: int = 5,
    ):
        self.context    = context
        self.base_url   = base_url
        self.delay_min  = delay_min
        self.delay_max  = delay_max
        self.retries    = retry_attempts

    async def parse(self, item_url: str) -> Optional[dict]:
        """
        Analisa uma página de item e retorna dicionário de metadados.
        Retorna None em caso de falha total.
        """
        md5 = self._extract_md5(item_url)
        page = await self.context.new_page()

        try:
            LOGGER.info("[ItemParser] Analisando: %s", item_url)
            await self._goto_with_retry(page, item_url)
            html = await page.content()

            metadata = await self._extract_metadata(page, html)
            slow_links = self._extract_slow_links(html)

            LOGGER.info(
                "[ItemParser] md5=%s | ext=%s | mirrors=%d",
                md5, metadata.get("extension", "?"), len(slow_links)
            )

            return {
                "md5": md5,
                **metadata,
                "source_url": item_url,
                "download_links": slow_links,
            }

        except Exception as e:
            LOGGER.error("[ItemParser] Falha em %s: %s", item_url, e)
            return None
        finally:
            await page.close()
            await random_delay(self.delay_min, self.delay_max)

    # ------------------------------------------------------------------

    def _extract_md5(self, url: str) -> str:
        match = re.search(r"/md5/([a-f0-9]+)", url)
        return match.group(1) if match else ""

    def _extract_slow_links(self, html: str) -> list[str]:
        matches = RE_SLOW_DL.findall(html)
        unique = list(dict.fromkeys(matches))
        return [f"{self.base_url}{m}" for m in unique]

    async def _extract_metadata(self, page: Page, html: str) -> dict:
        """
        Extrai metadados bibliográficos da página do item.
        Estratégia: tenta seletores semânticos; fallback para regex/texto.
        """
        meta = {
            "title":     "",
            "author":    "",
            "year":      "",
            "publisher": "",
            "language":  "",
            "extension": "",
            "filesize":  "",
        }

        # Título: elemento mais proeminente na página
        for sel in ["h1", ".text-xl", ".text-2xl", "title"]:
            try:
                el = page.locator(sel).first
                text = await el.inner_text()
                if text and len(text) > 3:
                    meta["title"] = text.strip()
                    break
            except Exception:
                pass

        # Extração por padrões no HTML bruto (robusto a mudanças de layout)
        patterns = {
            "author":    r'(?i)(?:author|autor)[:\s]+([^\n<]{2,80})',
            "year":      r'\b(1[89]\d{2}|20[0-2]\d)\b',
            "publisher": r'(?i)(?:publisher|editora|verlag)[:\s]+([^\n<]{2,80})',
            "language":  r'(?i)(?:language|língua|sprache)[:\s]+([^\n<]{2,60})',
            "extension": r'\b(pdf|epub|mobi|djvu|azw3)\b',
            "filesize":  r'(\d+(?:\.\d+)?\s*(?:KB|MB|GB))',
        }

        for key, pattern in patterns.items():
            match = re.search(pattern, html)
            if match:
                meta[key] = match.group(1).strip() if key != "extension" else match.group(1).lower()

        # Normaliza extensão com ponto
        if meta["extension"] and not meta["extension"].startswith("."):
            meta["extension"] = f".{meta['extension']}"

        return meta

    async def _goto_with_retry(self, page: Page, url: str) -> None:
        for attempt in range(1, self.retries + 1):
            try:
                await page.goto(url, wait_until="domcontentloaded", timeout=30_000)
                return
            except Exception as e:
                wait = random.uniform(2, 8)
                LOGGER.warning(
                    "[ItemParser] Tentativa %d/%d falhou (%s). Aguardando %.1fs.",
                    attempt, self.retries, e, wait
                )
                if attempt == self.retries:
                    raise
                await asyncio.sleep(wait)
