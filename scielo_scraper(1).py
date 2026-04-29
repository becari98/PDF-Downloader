"""
scielo_scraper.py
=================
Raspador estruturado para periódicos da plataforma SciELO Brasil.
Coleta PDFs, metadados (DOI, título, autores, resumo) e gera planilha CSV.

Configuração principal: ajustar as constantes no bloco CONFIG.
"""

import os
import re
import csv
import time
import logging
import unicodedata
from datetime import datetime
from urllib.parse import urljoin, urlparse, parse_qs

import requests
from bs4 import BeautifulSoup

# ─────────────────────────────────────────────
# CONFIG — ajuste aqui antes de executar
# ─────────────────────────────────────────────
JOURNAL_ID   = "cniet"                                        # sigla do periódico na URL
BASE_URL     = "https://www.scielo.br"
GRID_URL     = f"{BASE_URL}/j/{JOURNAL_ID}/grid"
PASTA_BASE   = f"downloads_{JOURNAL_ID}"                      # pasta raiz de saída
ARQUIVO_CSV  = os.path.join(PASTA_BASE, "metadados.csv")
LANGS        = ["pt", "en", "es"]                             # idiomas de PDF a baixar
PAUSA_S      = 4                                              # pausa entre requisições (s)
TIMEOUT_S    = 60                                             # timeout HTTP (s)
MAX_RETRIES  = 5                                              # tentativas por URL

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0 Safari/537.36"
    ),
    "Accept-Language": "pt-BR,pt;q=0.9,en;q=0.8",
}

# Sessão HTTP reutilizável para manter conexões e cookies
SESSION = requests.Session()
SESSION.headers.update(HEADERS)

# ─────────────────────────────────────────────
# LOGGING
# ─────────────────────────────────────────────
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-8s  %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
    handlers=[
        logging.StreamHandler(),
        logging.FileHandler(os.path.join(PASTA_BASE if os.path.exists(PASTA_BASE)
                                         else ".", "scraper.log"), encoding="utf-8"),
    ],
)
log = logging.getLogger(__name__)


# ─────────────────────────────────────────────
# UTILITÁRIOS
# ─────────────────────────────────────────────

def slugify(texto: str, max_len: int = 80) -> str:
    """
    Converte string arbitrária em nome de arquivo seguro:
    remove acentos, substitui espaços/pontuação por '_', trunca.
    """
    texto = unicodedata.normalize("NFKD", texto)
    texto = texto.encode("ascii", "ignore").decode("ascii")
    texto = re.sub(r"[^\w\s-]", "", texto).strip()
    texto = re.sub(r"[\s\-]+", "_", texto)
    return texto[:max_len]


def requisitar(url: str, stream: bool = False):
    """
    GET com retentativas, pausa cortês e tratamento de erros.
    Retorna objeto Response ou None em falha definitiva.
    """
    for tentativa in range(1, MAX_RETRIES + 1):
        try:
            time.sleep(PAUSA_S)
            resp = SESSION.get(url, timeout=TIMEOUT_S, stream=stream)
            resp.raise_for_status()
            return resp
        except requests.HTTPError as e:
            # 404 significa artigo removido - não tentar novamente
            if e.response.status_code == 404:
                log.warning("HTTP 404 - Artigo removido ou URL inválida: %s", url)
                return None
            log.warning("HTTP %s em %s (tentativa %d/%d)", e.response.status_code,
                        url, tentativa, MAX_RETRIES)
        except requests.Timeout as e:
            log.warning("Timeout em %s (tentativa %d/%d)", url, tentativa, MAX_RETRIES)
        except requests.ConnectionError as e:
            log.warning("Erro de conexão: %s (tentativa %d/%d)", url, tentativa, MAX_RETRIES)
        except requests.RequestException as e:
            log.warning("Erro de rede: %s (tentativa %d/%d)", e, tentativa, MAX_RETRIES)
        
        # Back-off progressivo mais longo
        espera = PAUSA_S * (2 ** (tentativa - 1))
        log.info("Aguardando %ds antes de tentar novamente...", espera)
        time.sleep(espera)
    
    log.error("Falha definitiva: %s", url)
    return None


def obter_soup(url: str) -> BeautifulSoup | None:
    resp = requisitar(url)
    if resp is None:
        return None
    return BeautifulSoup(resp.text, "html.parser")


def baixar_arquivo(url: str, caminho: str) -> bool:
    """
    Faz download binário para `caminho`.
    Retorna True em sucesso, False em falha.
    """
    if os.path.exists(caminho):
        log.info("Já existe, ignorado: %s", os.path.basename(caminho))
        return True
    resp = requisitar(url, stream=True)
    if resp is None:
        return False
    os.makedirs(os.path.dirname(caminho), exist_ok=True)
    with open(caminho, "wb") as fh:
        for bloco in resp.iter_content(chunk_size=8192):
            fh.write(bloco)
    log.info("Salvo: %s", caminho)
    return True


# ─────────────────────────────────────────────
# CAMADA 1 — GRADE DE FASCÍCULOS
# ─────────────────────────────────────────────

def coletar_fasciculos() -> list[dict]:
    """
    Varre /grid e retorna lista de dicts com:
      url, volume, numero, ano
    """
    log.info("=== Coletando fascículos em: %s", GRID_URL)
    soup = obter_soup(GRID_URL)
    if soup is None:
        return []

    fasciculos = []
    padrão = re.compile(rf"/j/{JOURNAL_ID}/i/")

    for a in soup.find_all("a", href=padrão):
        href = urljoin(BASE_URL, a["href"])
        # extrai ano, volume, número da URL: /i/YYYY.vXXnYY/
        m = re.search(r"/i/(\d{4})\.v(\d+)n(\d+)", href)
        if m:
            fasciculo = {
                "url":    href,
                "ano":    m.group(1),
                "volume": m.group(2),
                "numero": m.group(3),
            }
        else:
            fasciculo = {"url": href, "ano": "?", "volume": "?", "numero": "?"}

        if fasciculo not in fasciculos:
            fasciculos.append(fasciculo)

    log.info("Fascículos encontrados: %d", len(fasciculos))
    return fasciculos


# ─────────────────────────────────────────────
# CAMADA 2 — ARTIGOS DO FASCÍCULO
# ─────────────────────────────────────────────

def coletar_artigos(fasciculo: dict) -> list[dict]:
    """
    Dado um fascículo, retorna lista de dicts com metadados de cada artigo:
      pid, titulo, autores, doi, resumo, url_abstract, urls_pdf

    Estratégia PID-centrada:
    ─ Varre TODOS os links da página cujo path contém /j/JOURNAL/a/PID/
    ─ Agrupa por PID — evita duplicatas causadas por múltiplos links
      (abstract em pt, en, links de PDF) que apontam para o mesmo artigo
    ─ Constrói url_abstract na forma canônica /j/JOURNAL/a/PID/
      (sem o segmento /abstract/ que o SciELO usa como âncora de texto
      mas que retorna 404 como endpoint REST)
    """
    soup = obter_soup(fasciculo["url"])
    if soup is None:
        return []

    padrão_artigo = re.compile(rf"/j/{JOURNAL_ID}/a/([^/?#]+)")
    por_pid: dict[str, dict] = {}

    for a in soup.find_all("a", href=True):
        href_raw = a["href"]
        href     = urljoin(BASE_URL, href_raw)
        parsed   = urlparse(href)

        m = padrão_artigo.search(parsed.path)
        if not m:
            continue
        pid = m.group(1)

        # — inicializa entrada para o PID —
        if pid not in por_pid:
            # URL canônica: /j/JOURNAL/a/PID/   (sem /abstract/)
            url_canonical = f"{BASE_URL}/j/{JOURNAL_ID}/a/{pid}/"
            por_pid[pid] = {
                "pid":          pid,
                "url_abstract": url_canonical,
                "titulo":       "",
                "autores":      "",
                "doi":          "",
                "resumo":       "",
                "urls_pdf":     {},
                "ano":          fasciculo["ano"],
                "volume":       fasciculo["volume"],
                "numero":       fasciculo["numero"],
            }

        # — captura links de PDF pelo query string —
        qs = parse_qs(parsed.query)
        if qs.get("format", [""])[0] == "pdf":
            lang = qs.get("lang", ["xx"])[0]
            if lang in LANGS:
                por_pid[pid]["urls_pdf"][lang] = href

    artigos = list(por_pid.values())
    log.info("  Fascículo %s v%sn%s — artigos: %d",
             fasciculo["ano"], fasciculo["volume"], fasciculo["numero"], len(artigos))
    return artigos


# ─────────────────────────────────────────────
# CAMADA 3 — METADADOS DETALHADOS (página do artigo)
# ─────────────────────────────────────────────

def enriquecer_metadados(artigo: dict) -> dict:
    """
    Visita a página do artigo para extrair título, autores, DOI, resumo
    e URLs de PDF ausentes.

    Estratégia de URL com fallback:
    1. Tenta URL canônica  : /j/JOURNAL/a/PID/
    2. Se falhar, tenta    : /j/JOURNAL/a/PID/abstract/
    O erro HTTP 404 original ocorria porque coletar_artigos() preservava o
    segmento /abstract/ extraído dos hrefs do fascículo. Corrigido na camada 2
    via construção explícita da URL canônica por PID. Este fallback cobre
    periódicos atípicos que expõem o abstract em sub-rota própria.
    """
    url_principal = artigo["url_abstract"]
    url_fallback  = url_principal.rstrip("/") + "/abstract/"

    soup = obter_soup(url_principal)
    if soup is None:
        log.debug("Tentando URL de fallback: %s", url_fallback)
        soup = obter_soup(url_fallback)
    if soup is None:
        log.warning("Metadados indisponíveis para PID: %s", artigo["pid"])
        return artigo

    # — Título —
    el_titulo = (soup.find("h1", class_=re.compile(r"article-title"))
                 or soup.find("meta", {"name": "citation_title"}))
    if el_titulo:
        artigo["titulo"] = (el_titulo.get("content") or el_titulo.get_text()).strip()

    # — Autores —
    autores = []
    for el in soup.find_all("span", class_=re.compile(r"contrib-name|author")):
        nome = el.get_text(strip=True)
        if nome:
            autores.append(nome)
    if not autores:
        meta_au = soup.find_all("meta", {"name": "citation_author"})
        autores = [m["content"] for m in meta_au if m.get("content")]
    artigo["autores"] = "; ".join(autores)

    # — DOI —
    meta_doi = soup.find("meta", {"name": "citation_doi"})
    if meta_doi and meta_doi.get("content"):
        artigo["doi"] = meta_doi["content"].strip()
    else:
        el_doi = soup.find("a", href=re.compile(r"doi\.org"))
        if el_doi:
            artigo["doi"] = el_doi["href"].strip()

    # — Resumo —
    el_res = (soup.find("div", class_=re.compile(r"abstract"))
              or soup.find("section", class_=re.compile(r"abstract")))
    if el_res:
        artigo["resumo"] = re.sub(r"\s+", " ", el_res.get_text()).strip()[:800]

    # — URLs de PDF (fallback, se não capturadas antes) —
    if not artigo["urls_pdf"]:
        for a in soup.find_all("a", href=re.compile(r"format=pdf")):
            href_pdf = urljoin(BASE_URL, a["href"])
            qs = parse_qs(urlparse(href_pdf).query)
            lang = qs.get("lang", ["xx"])[0]
            if lang in LANGS:
                artigo["urls_pdf"][lang] = href_pdf

    return artigo


# ─────────────────────────────────────────────
# CAMADA 4 — DOWNLOAD DE PDFs
# ─────────────────────────────────────────────

def pasta_fasciculo(artigo: dict) -> str:
    """Retorna caminho da subpasta para o fascículo do artigo."""
    vol_num = f"v{artigo['volume']}n{artigo['numero']}"
    return os.path.join(PASTA_BASE, artigo["ano"], vol_num)


def nome_arquivo(artigo: dict, lang: str) -> str:
    """Gera nome de arquivo a partir do título (ou PID como fallback)."""
    base = slugify(artigo["titulo"]) if artigo["titulo"] else artigo["pid"]
    if not base:
        base = "artigo_sem_titulo"
    return f"{base}_{lang}.pdf"


def baixar_pdfs_artigo(artigo: dict) -> list[str]:
    """
    Baixa todos os PDFs disponíveis de um artigo.
    Retorna lista de caminhos salvos.
    """
    salvos = []
    pasta = pasta_fasciculo(artigo)
    os.makedirs(pasta, exist_ok=True)

    for lang, url_pdf in artigo["urls_pdf"].items():
        caminho = os.path.join(pasta, nome_arquivo(artigo, lang))
        if baixar_arquivo(url_pdf, caminho):
            salvos.append(caminho)

    return salvos


# ─────────────────────────────────────────────
# CSV DE METADADOS
# ─────────────────────────────────────────────

CAMPOS_CSV = [
    "pid", "ano", "volume", "numero", "doi",
    "titulo", "autores", "resumo", "url_abstract",
    "urls_pdf", "arquivos_salvos",
]


def inicializar_csv():
    os.makedirs(PASTA_BASE, exist_ok=True)
    if not os.path.exists(ARQUIVO_CSV):
        with open(ARQUIVO_CSV, "w", newline="", encoding="utf-8") as fh:
            csv.DictWriter(fh, fieldnames=CAMPOS_CSV).writeheader()


def registrar_csv(artigo: dict, arquivos: list[str]):
    linha = {k: artigo.get(k, "") for k in CAMPOS_CSV}
    linha["urls_pdf"]       = " | ".join(artigo.get("urls_pdf", {}).values())
    linha["arquivos_salvos"] = " | ".join(arquivos)
    with open(ARQUIVO_CSV, "a", newline="", encoding="utf-8") as fh:
        csv.DictWriter(fh, fieldnames=CAMPOS_CSV).writerow(linha)


# ─────────────────────────────────────────────
# ORQUESTRADOR PRINCIPAL
# ─────────────────────────────────────────────

def executar():
    inicio = datetime.now()
    log.info("══════════════════════════════════════")
    log.info("SciELO Scraper — periódico: %s", JOURNAL_ID)
    log.info("Início: %s", inicio.strftime("%Y-%m-%d %H:%M:%S"))
    log.info("══════════════════════════════════════")

    os.makedirs(PASTA_BASE, exist_ok=True)
    inicializar_csv()

    fasciculos = coletar_fasciculos()
    if not fasciculos:
        log.error("Nenhum fascículo encontrado. Verifique JOURNAL_ID e conectividade.")
        return

    total_artigos   = 0
    total_pdfs      = 0
    total_falhas    = 0

    for fasciculo in fasciculos:
        artigos = coletar_artigos(fasciculo)

        for artigo in artigos:
            total_artigos += 1

            # enriquece metadados (título, autores, DOI, resumo)
            artigo = enriquecer_metadados(artigo)

            # baixa PDFs
            salvos = baixar_pdfs_artigo(artigo)
            total_pdfs   += len(salvos)
            total_falhas += len(artigo["urls_pdf"]) - len(salvos)

            # registra no CSV
            registrar_csv(artigo, salvos)

    fim = datetime.now()
    duracao = (fim - inicio).seconds

    log.info("══════════════════════════════════════")
    log.info("Concluído em %ds", duracao)
    log.info("Fascículos processados : %d", len(fasciculos))
    log.info("Artigos visitados      : %d", total_artigos)
    log.info("PDFs salvos            : %d", total_pdfs)
    log.info("Falhas de download     : %d", total_falhas)
    log.info("Planilha CSV           : %s", ARQUIVO_CSV)
    log.info("══════════════════════════════════════")


# ─────────────────────────────────────────────
# MODO SELETIVO — baixar apenas um fascículo específico
# ─────────────────────────────────────────────

def executar_fascículo_único(ano: str, volume: str, numero: str):
    """
    Uso direto para coletar um único fascículo sem varrer o /grid.
    Exemplo: executar_fascículo_único("2025", "46", "3")
    """
    url = f"{BASE_URL}/j/{JOURNAL_ID}/i/{ano}.v{volume}n{numero}/"
    fasciculo = {"url": url, "ano": ano, "volume": volume, "numero": numero}

    os.makedirs(PASTA_BASE, exist_ok=True)
    inicializar_csv()

    artigos = coletar_artigos(fasciculo)
    for artigo in artigos:
        artigo = enriquecer_metadados(artigo)
        salvos = baixar_pdfs_artigo(artigo)
        registrar_csv(artigo, salvos)


# ─────────────────────────────────────────────
# PONTO DE ENTRADA
# ─────────────────────────────────────────────

if __name__ == "__main__":
    # Para coletar TODO o periódico:
    executar()

    # Para coletar apenas um fascículo específico, comente a linha acima e use:
    # executar_fascículo_único("2025", "46", "3")
