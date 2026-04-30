"""
main.py
Orquestrador principal do scraper automatizado.
Implementa a sequência algorítmica completa e a assinatura run_scraper().
"""

import asyncio
import sys
import logging
from pathlib import Path
from typing import Optional
from datetime import datetime, UTC
from playwright.async_api import async_playwright

# Adiciona raiz do projeto ao path para imports relativos funcionarem
sys.path.insert(0, str(Path(__file__).parent.parent))

from scraper.config import load_config, Config
from scraper.logger import LoggerManager
from scraper.database import DatabaseManager
from scraper.parser import SearchCollector, ItemParser
from scraper.downloader import MirrorResolver, Downloader
from scraper.utils import ensure_dirs


# ---------------------------------------------------------------------------
# Assinatura principal
# ---------------------------------------------------------------------------

async def run_scraper(
    query: str,
    start_page: int = 1,
    max_pages: Optional[int] = None,
    config_path: str = "config.yaml",
) -> None:
    """
    Ponto de entrada principal do scraper.

    Fluxo:
        Busca → Resultados → Item → Slow Download → Link Final → Download → Persistência

    Args:
        query: Termo de busca.
        start_page: Página inicial da busca.
        max_pages: Limite de páginas (None = sem limite).
        config_path: Caminho para config.yaml.
    """
    # ------------------------------------------------------------------
    # Inicialização
    # ------------------------------------------------------------------
    cfg = load_config(config_path)

    # Sobrescreve parâmetros de CLI/chamada direta
    if query:
        cfg.search_query = query
    if start_page != 1:
        cfg.start_page = start_page
    if max_pages is not None:
        cfg.max_pages = max_pages

    ensure_dirs(cfg.download_dir, Path(cfg.log_file).parent, Path(cfg.db_path).parent)

    log_mgr = LoggerManager(log_file=cfg.log_file)
    logger  = log_mgr.get()
    db      = DatabaseManager(db_path=cfg.db_path)

    logger.info("=" * 60)
    logger.info("SCRAPER INICIADO: %s", datetime.now(UTC).isoformat())
    logger.info("Query: %s | Início: p.%d | Máx: %s páginas",
                cfg.search_query, cfg.start_page, cfg.max_pages or "ilimitado")
    logger.info("=" * 60)

    # ------------------------------------------------------------------
    # Playwright: inicialização do browser e contexto
    # ------------------------------------------------------------------
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(
            headless=cfg.headless,
            args=["--disable-blink-features=AutomationControlled"],
        )
        context = await browser.new_context(
            accept_downloads=True,
            user_agent=(
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/122.0.0.0 Safari/537.36"
            ),
        )

        # Instancia módulos com contexto compartilhado
        collector = SearchCollector(
            context=context,
            base_url=cfg.BASE_URL,
            delay_min=cfg.delay_min,
            delay_max=cfg.delay_max,
            retry_attempts=cfg.retry_attempts,
        )
        parser = ItemParser(
            context=context,
            base_url=cfg.BASE_URL,
            delay_min=cfg.delay_min,
            delay_max=cfg.delay_max,
            retry_attempts=cfg.retry_attempts,
        )
        resolver = MirrorResolver(
            context=context,
            delay_min=cfg.delay_min,
            delay_max=cfg.delay_max,
            retry_attempts=cfg.retry_attempts,
        )
        downloader = Downloader(
            download_dir=cfg.download_dir,
            allowed_extensions=set(cfg.allowed_extensions),
            retry_attempts=cfg.retry_attempts,
        )

        # ------------------------------------------------------------------
        # FASE 1: Coleta de links de itens via paginação
        # ------------------------------------------------------------------
        log_mgr.info("FASE_1", f"Iniciando coleta de links para '{cfg.search_query}'")

        item_links = await collector.collect_all(
            search_url_fn=cfg.search_url,
            start_page=cfg.start_page,
            max_pages=cfg.max_pages,
        )

        if not item_links:
            log_mgr.warning("FASE_1", "Nenhum item encontrado. Encerrando.")
            await browser.close()
            return

        log_mgr.success("FASE_1", f"{len(item_links)} itens coletados no total.")
        db.log_event("INFO", "FASE_1", f"{len(item_links)} links coletados", cfg.search_url(1))

        # ------------------------------------------------------------------
        # FASE 2: Processamento de cada item
        # ------------------------------------------------------------------
        log_mgr.info("FASE_2", "Iniciando processamento de itens.")

        stats = {"success": 0, "skipped": 0, "failed": 0, "already_done": 0}

        for idx, item_url in enumerate(item_links, start=1):
            logger.info("[%d/%d] Processando: %s", idx, len(item_links), item_url)

            # Extrai md5 para verificação antecipada de duplicata
            import re
            md5_match = re.search(r"/md5/([a-f0-9]+)", item_url)
            md5 = md5_match.group(1) if md5_match else None

            # Verificação de duplicata antes de acessar a página
            if md5 and db.is_downloaded(md5):
                log_mgr.info("SKIP", f"Já baixado anteriormente: {md5}")
                db.log_event("INFO", "SKIP", "already_downloaded", item_url)
                stats["already_done"] += 1
                continue

            # ----------------------------------------------------------
            # Parsing de metadados
            # ----------------------------------------------------------
            metadata = await parser.parse(item_url)

            if not metadata:
                log_mgr.error("PARSE", f"Falha ao parsear item: {item_url}")
                db.log_event("ERROR", "PARSE", "parse_failed", item_url)
                stats["failed"] += 1
                continue

            # Registro inicial no banco
            db.upsert({
                "md5":        metadata.get("md5", md5 or ""),
                "title":      metadata.get("title", ""),
                "author":     metadata.get("author", ""),
                "year":       metadata.get("year", ""),
                "publisher":  metadata.get("publisher", ""),
                "language":   metadata.get("language", ""),
                "extension":  metadata.get("extension", ""),
                "filesize":   metadata.get("filesize", ""),
                "source_url": item_url,
                "final_url":  None,
                "local_path": None,
                "status":     "parsed",
            })

            slow_links = metadata.get("download_links", [])
            if not slow_links:
                log_mgr.warning("MIRRORS", f"Nenhum mirror encontrado: {item_url}")
                db.set_status(metadata["md5"], "no_mirrors")
                stats["failed"] += 1
                continue

            # ----------------------------------------------------------
            # Resolução de URL final via mirrors
            # ----------------------------------------------------------
            final_url = await resolver.resolve(slow_links)

            if not final_url:
                log_mgr.error("MIRROR", f"Todos os mirrors falharam: {metadata['md5']}")
                db.set_status(metadata["md5"], "mirror_failed")
                db.log_event("ERROR", "MIRROR", "all_mirrors_failed", item_url)
                stats["failed"] += 1
                continue

            db.set_status(metadata["md5"], "resolved", final_url=final_url)

            # ----------------------------------------------------------
            # Download do arquivo
            # ----------------------------------------------------------
            local_path = await downloader.download(final_url, metadata)

            if local_path:
                db.set_status(
                    metadata["md5"],
                    "downloaded",
                    final_url=final_url,
                    local_path=local_path,
                )
                db.log_event("SUCCESS", "DOWNLOAD", "download_complete", final_url)
                log_mgr.success("DOWNLOAD", f"Arquivo salvo: {local_path}")
                stats["success"] += 1
            else:
                db.set_status(metadata["md5"], "download_failed")
                db.log_event("ERROR", "DOWNLOAD", "download_failed", final_url)
                log_mgr.error("DOWNLOAD", f"Falha no download: {final_url}")
                stats["failed"] += 1

        # ------------------------------------------------------------------
        # Encerramento
        # ------------------------------------------------------------------
        await browser.close()

    logger.info("=" * 60)
    logger.info("SCRAPER CONCLUÍDO: %s", datetime.now(UTC).isoformat())
    logger.info(
        "Resultados → Sucesso: %d | Já baixados: %d | Falhas: %d",
        stats["success"], stats["already_done"], stats["failed"]
    )
    logger.info("=" * 60)


# ---------------------------------------------------------------------------
# Retomada de execução interrompida
# ---------------------------------------------------------------------------

async def resume_scraper(config_path: str = "config.yaml") -> None:
    """
    Retoma downloads pendentes registrados no banco.
    Processa apenas registros com status != 'downloaded'.
    """
    cfg     = load_config(config_path)
    log_mgr = LoggerManager(log_file=cfg.log_file)
    logger  = log_mgr.get()
    db      = DatabaseManager(db_path=cfg.db_path)

    pending = db.get_pending()
    logger.info("[RESUME] %d registros pendentes para retomada.", len(pending))

    if not pending:
        logger.info("[RESUME] Nenhum registro pendente.")
        return

    async with async_playwright() as pw:
        browser = await pw.chromium.launch(
            headless=cfg.headless,
            args=["--disable-blink-features=AutomationControlled"],
        )
        context = await browser.new_context(
            accept_downloads=True,
            user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64)"
        )

        parser   = ItemParser(context=context, base_url=cfg.BASE_URL)
        resolver = MirrorResolver(context=context)
        downloader = Downloader(download_dir=cfg.download_dir)

        for record in pending:
            logger.info("[RESUME] Retomando: %s (%s)", record["md5"], record["status"])

            if record.get("final_url"):
                # URL já resolvida, apenas re-baixar
                local_path = await downloader.download(record["final_url"], record)
                if local_path:
                    db.set_status(record["md5"], "downloaded", local_path=local_path)
            else:
                # Re-parsear para obter mirrors
                metadata = await parser.parse(record["source_url"])
                if metadata:
                    final_url = await resolver.resolve(metadata.get("download_links", []))
                    if final_url:
                        local_path = await downloader.download(final_url, record)
                        if local_path:
                            db.set_status(
                                record["md5"], "downloaded",
                                final_url=final_url, local_path=local_path
                            )

        await browser.close()


# ---------------------------------------------------------------------------
# Entrypoint CLI
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    import argparse

    ap = argparse.ArgumentParser(description="Anna's Archive Scraper")
    ap.add_argument("--query",      "-q", type=str,  help="Termo de busca")
    ap.add_argument("--start-page", "-s", type=int,  default=1)
    ap.add_argument("--max-pages",  "-m", type=int,  default=None)
    ap.add_argument("--config",     "-c", type=str,  default="config.yaml")
    ap.add_argument("--resume",     "-r", action="store_true",
                    help="Retomar downloads interrompidos")
    ap.add_argument("--debug",      "-d", action="store_true")

    args = ap.parse_args()

    if args.debug:
        logging.getLogger("scraper").setLevel(logging.DEBUG)

    if args.resume:
        asyncio.run(resume_scraper(config_path=args.config))
    else:
        if not args.query:
            # Usa query do config.yaml se não fornecida na CLI
            cfg = load_config(args.config)
            query = cfg.search_query
        else:
            query = args.query

        asyncio.run(run_scraper(
            query=query,
            start_page=args.start_page,
            max_pages=args.max_pages,
            config_path=args.config,
        ))
