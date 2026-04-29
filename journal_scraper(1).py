"""
journal_scraper.py
==================
Raspador multi-plataforma para periódicos filosóficos.
Arquitetura por adaptadores: núcleo compartilhado + classe por plataforma.

Plataformas incluídas
─────────────────────
  • SciELO Brasil  (estrutura REST com PIDs e query strings)
  • GEN WordPress  (site institucional com PDFs diretos em /wp-content/)

Para adicionar uma nova plataforma, basta subclassificar PlataformaBase
e registrá-la em PLATAFORMAS (ver final do arquivo).

Uso
───
  Edite o bloco EXECUÇÃO no final e rode:
      python journal_scraper.py
"""

import os
import re
import csv
import time
import logging
import unicodedata
from abc import ABC, abstractmethod
from datetime import datetime
from urllib.parse import urljoin, urlparse, parse_qs

import requests
from bs4 import BeautifulSoup


# ══════════════════════════════════════════════════════════════════════
# PARÂMETROS GLOBAIS DE REDE
# ══════════════════════════════════════════════════════════════════════

PAUSA_S     = 2        # pausa mínima entre requisições
TIMEOUT_S   = 60       # timeout HTTP
MAX_RETRIES = 5        # tentativas por URL

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0 Safari/537.36"
    ),
    "Accept-Language": "pt-BR,pt;q=0.9,en;q=0.8",
}

SESSION = requests.Session()
SESSION.headers.update(HEADERS)


# ══════════════════════════════════════════════════════════════════════
# LOGGING
# ══════════════════════════════════════════════════════════════════════

def configurar_log(pasta_base: str) -> logging.Logger:
    os.makedirs(pasta_base, exist_ok=True)
    logger = logging.getLogger(pasta_base)
    if logger.handlers:          # evita handlers duplicados em reexecuções
        return logger
    logger.setLevel(logging.INFO)
    fmt = logging.Formatter("%(asctime)s  %(levelname)-8s  %(message)s",
                            datefmt="%Y-%m-%d %H:%M:%S")
    sh = logging.StreamHandler()
    sh.setFormatter(fmt)
    fh = logging.FileHandler(os.path.join(pasta_base, "scraper.log"),
                             encoding="utf-8")
    fh.setFormatter(fmt)
    logger.addHandler(sh)
    logger.addHandler(fh)
    return logger


# ══════════════════════════════════════════════════════════════════════
# UTILITÁRIOS COMPARTILHADOS
# ══════════════════════════════════════════════════════════════════════

def slugify(texto: str, max_len: int = 80) -> str:
    """String → nome de arquivo seguro (sem acentos, sem espaços)."""
    texto = unicodedata.normalize("NFKD", texto)
    texto = texto.encode("ascii", "ignore").decode("ascii")
    texto = re.sub(r"[^\w\s-]", "", texto).strip()
    texto = re.sub(r"[\s\-]+", "_", texto)
    return texto[:max_len]


def requisitar(url: str, log: logging.Logger,
               stream: bool = False) -> requests.Response | None:
    """GET com retentativas e back-off progressivo."""
    for tentativa in range(1, MAX_RETRIES + 1):
        try:
            time.sleep(PAUSA_S)
            resp = SESSION.get(url, timeout=TIMEOUT_S, stream=stream)
            resp.raise_for_status()
            return resp
        except requests.HTTPError as e:
            if e.response.status_code == 404:
                log.warning("404 — URL inválida: %s", url)
                return None
            log.warning("HTTP %s em %s (tentativa %d/%d)",
                        e.response.status_code, url, tentativa, MAX_RETRIES)
        except (requests.Timeout, requests.ConnectionError,
                requests.RequestException) as e:
            log.warning("Erro de rede: %s (tentativa %d/%d)",
                        e, tentativa, MAX_RETRIES)
        espera = PAUSA_S * (2 ** (tentativa - 1))
        log.info("Back-off: aguardando %ds...", espera)
        time.sleep(espera)
    log.error("Falha definitiva: %s", url)
    return None


def obter_soup(url: str, log: logging.Logger) -> BeautifulSoup | None:
    resp = requisitar(url, log)
    return BeautifulSoup(resp.text, "html.parser") if resp else None


def baixar_arquivo(url: str, caminho: str, log: logging.Logger) -> bool:
    """Download binário com verificação de existência prévia."""
    if os.path.exists(caminho):
        log.info("Já existe, ignorado: %s", os.path.basename(caminho))
        return True
    resp = requisitar(url, log, stream=True)
    if resp is None:
        return False
    os.makedirs(os.path.dirname(caminho), exist_ok=True)
    with open(caminho, "wb") as fh:
        for bloco in resp.iter_content(chunk_size=8192):
            fh.write(bloco)
    log.info("Salvo: %s", caminho)
    return True


# ══════════════════════════════════════════════════════════════════════
# CSV COMPARTILHADO
# ══════════════════════════════════════════════════════════════════════

CAMPOS_CSV = [
    "numero", "ano", "titulo", "autores",
    "doi", "resumo", "url_fonte", "urls_pdf", "arquivos_salvos",
]


def inicializar_csv(caminho: str):
    if not os.path.exists(caminho):
        with open(caminho, "w", newline="", encoding="utf-8") as fh:
            csv.DictWriter(fh, fieldnames=CAMPOS_CSV).writeheader()


def registrar_csv(caminho: str, artigo: dict, arquivos: list[str]):
    linha = {k: artigo.get(k, "") for k in CAMPOS_CSV}
    linha["urls_pdf"]        = " | ".join(artigo.get("urls_pdf", {}).values())
    linha["arquivos_salvos"] = " | ".join(arquivos)
    with open(caminho, "a", newline="", encoding="utf-8") as fh:
        csv.DictWriter(fh, fieldnames=CAMPOS_CSV).writerow(linha)


# ══════════════════════════════════════════════════════════════════════
# CLASSE BASE — INTERFACE DOS ADAPTADORES
# ══════════════════════════════════════════════════════════════════════

class PlataformaBase(ABC):
    """
    Contrato que todo adaptador de plataforma deve implementar.

    Cada subclasse encapsula o conhecimento sobre a estrutura HTML
    de um site específico, expondo uma interface uniforme ao orquestrador.

    Atributos obrigatórios (definir no __init__ da subclasse)
    ──────────────────────────────────────────────────────────
      nome        : str  — identificador legível (usado em logs e pastas)
      pasta_base  : str  — pasta raiz de saída
    """

    nome:       str
    pasta_base: str

    def __init__(self):
        self.log        = configurar_log(self.pasta_base)
        self.arquivo_csv = os.path.join(self.pasta_base, "metadados.csv")

    # ── métodos abstratos ────────────────────────────────────────────

    @abstractmethod
    def coletar_fasciculos(self) -> list[dict]:
        """
        Retorna lista de dicts descrevendo cada fascículo disponível.
        Campos mínimos: {url, numero, ano}
        Campos opcionais: {volume, titulo_fasciculo, ...}
        """

    @abstractmethod
    def coletar_artigos(self, fasciculo: dict) -> list[dict]:
        """
        Dado um fascículo, retorna lista de dicts por artigo.
        Campos mínimos: {titulo, autores, urls_pdf, url_fonte, numero, ano}
        Campos opcionais: {doi, resumo}
        """

    # ── método opcional (default: no-op) ────────────────────────────

    def enriquecer_metadados(self, artigo: dict) -> dict:
        """
        Visita a página individual do artigo para extrair metadados
        não disponíveis na página do fascículo.
        Plataformas sem página de artigo podem deixar este método intacto.
        """
        return artigo

    # ── lógica de armazenamento (compartilhada, raramente sobrescrita) ─

    def pasta_fasciculo(self, artigo: dict) -> str:
        numero = artigo.get("numero", "sem_numero")
        ano    = artigo.get("ano", "sem_ano")
        return os.path.join(self.pasta_base, str(ano), f"n{numero}")

    def nome_arquivo(self, artigo: dict, lang: str, url_pdf: str) -> str:
        base = slugify(artigo.get("titulo", "")) or "artigo_sem_titulo"
        # usa extensão real da URL (normalmente .pdf)
        ext = os.path.splitext(urlparse(url_pdf).path)[-1] or ".pdf"
        sufixo = f"_{lang}" if lang not in ("direto", "xx") else ""
        return f"{base}{sufixo}{ext}"

    def baixar_pdfs_artigo(self, artigo: dict) -> list[str]:
        salvos = []
        pasta  = self.pasta_fasciculo(artigo)
        os.makedirs(pasta, exist_ok=True)
        for lang, url_pdf in artigo.get("urls_pdf", {}).items():
            caminho = os.path.join(pasta, self.nome_arquivo(artigo, lang, url_pdf))
            if baixar_arquivo(url_pdf, caminho, self.log):
                salvos.append(caminho)
        return salvos


# ══════════════════════════════════════════════════════════════════════
# ADAPTADOR 1 — SciELO Brasil
# ══════════════════════════════════════════════════════════════════════

class AdaptadorSciELO(PlataformaBase):
    """
    Adaptador para periódicos hospedados em www.scielo.br.

    Estrutura do site
    ─────────────────
    Grade  : /j/{journal_id}/grid
               └─ links /j/{journal_id}/i/YYYY.vXXnYY/
    Artigos: PIDs extraídos de /j/{journal_id}/a/{PID}/
    PDFs   : query string ?format=pdf&lang={lang}
    Meta   : metatags citation_* na página do artigo
    """

    def __init__(self, journal_id: str, langs: list[str] | None = None):
        self.journal_id = journal_id
        self.langs      = langs or ["pt", "en", "es"]
        self.base_url   = "https://www.scielo.br"
        self.grid_url   = f"{self.base_url}/j/{journal_id}/grid"
        self.nome       = f"scielo_{journal_id}"
        self.pasta_base = f"downloads_{self.nome}"
        super().__init__()

    def coletar_fasciculos(self) -> list[dict]:
        self.log.info("=== SciELO — grade: %s", self.grid_url)
        soup = obter_soup(self.grid_url, self.log)
        if soup is None:
            return []
        fasciculos = []
        padrao = re.compile(rf"/j/{self.journal_id}/i/")
        for a in soup.find_all("a", href=padrao):
            href = urljoin(self.base_url, a["href"])
            m = re.search(r"/i/(\d{4})\.v(\d+)n(\d+)", href)
            entry = {"url": href,
                     "ano":    m.group(1) if m else "?",
                     "volume": m.group(2) if m else "?",
                     "numero": m.group(3) if m else "?"}
            if entry not in fasciculos:
                fasciculos.append(entry)
        self.log.info("Fascículos encontrados: %d", len(fasciculos))
        return fasciculos

    def coletar_artigos(self, fasciculo: dict) -> list[dict]:
        soup = obter_soup(fasciculo["url"], self.log)
        if soup is None:
            return []
        padrao_pid = re.compile(rf"/j/{self.journal_id}/a/([^/?#]+)")
        por_pid: dict[str, dict] = {}
        for a in soup.find_all("a", href=True):
            href   = urljoin(self.base_url, a["href"])
            parsed = urlparse(href)
            m = padrao_pid.search(parsed.path)
            if not m:
                continue
            pid = m.group(1)
            if pid not in por_pid:
                por_pid[pid] = {
                    "pid":        pid,
                    "url_fonte":  f"{self.base_url}/j/{self.journal_id}/a/{pid}/",
                    "titulo":     "",
                    "autores":    "",
                    "doi":        "",
                    "resumo":     "",
                    "urls_pdf":   {},
                    "numero":     fasciculo.get("numero", "?"),
                    "volume":     fasciculo.get("volume", "?"),
                    "ano":        fasciculo.get("ano", "?"),
                }
            qs = parse_qs(parsed.query)
            if qs.get("format", [""])[0] == "pdf":
                lang = qs.get("lang", ["xx"])[0]
                if lang in self.langs:
                    por_pid[pid]["urls_pdf"][lang] = href
        artigos = list(por_pid.values())
        self.log.info("  v%sn%s (%s) — artigos: %d",
                      fasciculo.get("volume"), fasciculo.get("numero"),
                      fasciculo.get("ano"), len(artigos))
        return artigos

    def enriquecer_metadados(self, artigo: dict) -> dict:
        url_principal = artigo["url_fonte"]
        url_fallback  = url_principal.rstrip("/") + "/abstract/"
        soup = obter_soup(url_principal, self.log)
        if soup is None:
            soup = obter_soup(url_fallback, self.log)
        if soup is None:
            self.log.warning("Metadados indisponíveis: %s", artigo.get("pid"))
            return artigo

        # título
        el = (soup.find("h1", class_=re.compile(r"article-title"))
              or soup.find("meta", {"name": "citation_title"}))
        if el:
            artigo["titulo"] = (el.get("content") or el.get_text()).strip()

        # autores
        autores = [s.get_text(strip=True)
                   for s in soup.find_all("span", class_=re.compile(r"contrib-name|author"))
                   if s.get_text(strip=True)]
        if not autores:
            autores = [m["content"] for m in
                       soup.find_all("meta", {"name": "citation_author"})
                       if m.get("content")]
        artigo["autores"] = "; ".join(autores)

        # DOI
        meta_doi = soup.find("meta", {"name": "citation_doi"})
        if meta_doi and meta_doi.get("content"):
            artigo["doi"] = meta_doi["content"].strip()
        else:
            el_doi = soup.find("a", href=re.compile(r"doi\.org"))
            if el_doi:
                artigo["doi"] = el_doi["href"].strip()

        # resumo
        el_res = (soup.find("div", class_=re.compile(r"abstract"))
                  or soup.find("section", class_=re.compile(r"abstract")))
        if el_res:
            artigo["resumo"] = re.sub(r"\s+", " ", el_res.get_text()).strip()[:800]

        # PDFs (fallback, se não capturados na camada anterior)
        if not artigo["urls_pdf"]:
            for a in soup.find_all("a", href=re.compile(r"format=pdf")):
                href = urljoin(self.base_url, a["href"])
                qs   = parse_qs(urlparse(href).query)
                lang = qs.get("lang", ["xx"])[0]
                if lang in self.langs:
                    artigo["urls_pdf"][lang] = href

        return artigo


# ══════════════════════════════════════════════════════════════════════
# ADAPTADOR 2 — GEN (WordPress institucional)
# ══════════════════════════════════════════════════════════════════════

class AdaptadorGEN(PlataformaBase):
    """
    Adaptador para o site do GEN – Grupo de Estudos Nietzsche.
    URL base: https://gen-grupodeestudosnietzsche.net

    Estrutura do site
    ─────────────────
    Grade   : /cadernos-nietzsche/
                └─ links /portfolio/numero-{N}/
    Artigos : cada número lista <li> com texto "Título\nAUTOR" e link .pdf
    PDFs    : links diretos /wp-content/uploads/*.pdf
    Meta    : título e autor extraídos do texto do item de lista;
              sem DOI, sem resumo estruturado

    Nota sobre anos
    ───────────────
    O site GEN não expõe o ano na URL. O adaptador tenta extrair o ano
    da página do fascículo (texto da forma "YYYY" isolado) e usa "?" como
    fallback quando não encontrado.
    """

    BASE_URL  = "https://gen-grupodeestudosnietzsche.net"
    GRID_URL  = "https://gen-grupodeestudosnietzsche.net/cadernos-nietzsche/"

    def __init__(self):
        self.nome       = "gen_nietzsche"
        self.pasta_base = "downloads_gen_nietzsche"
        super().__init__()

    # ── Camada 1: grade de fascículos ───────────────────────────────

    def coletar_fasciculos(self) -> list[dict]:
        self.log.info("=== GEN — grade: %s", self.GRID_URL)
        soup = obter_soup(self.GRID_URL, self.log)
        if soup is None:
            return []

        fasciculos = []
        vistos = set()
        padrao = re.compile(r"/portfolio/numero-(\d+)/?$")

        for a in soup.find_all("a", href=padrao):
            href = urljoin(self.BASE_URL, a["href"])
            if href in vistos:
                continue
            vistos.add(href)
            m = padrao.search(href)
            numero = m.group(1) if m else "?"
            fasciculos.append({"url": href, "numero": numero, "ano": "?"})

        # ordena numericamente
        fasciculos.sort(key=lambda f: int(f["numero"])
                        if f["numero"].isdigit() else 0)
        self.log.info("Fascículos encontrados: %d", len(fasciculos))
        return fasciculos

    # ── Camada 2: artigos do fascículo ──────────────────────────────

    def coletar_artigos(self, fasciculo: dict) -> list[dict]:
        soup = obter_soup(fasciculo["url"], self.log)
        if soup is None:
            return []

        # tenta extrair ano da página (texto isolado de 4 dígitos)
        ano = fasciculo.get("ano", "?")
        if ano == "?":
            ano = self._extrair_ano(soup)

        artigos = []
        # cada artigo: <li> que contém exatamente um link .pdf
        for li in soup.find_all("li"):
            link = self._link_pdf_do_item(li)
            if link is None:
                continue
            titulo, autor = self._extrair_titulo_autor(li)
            pid = slugify(titulo)[:40] or f"artigo_{len(artigos)+1}"
            artigos.append({
                "pid":      pid,
                "titulo":   titulo,
                "autores":  autor,
                "doi":      "",
                "resumo":   "",
                "url_fonte": fasciculo["url"],
                "urls_pdf": {"direto": link},
                "numero":   fasciculo["numero"],
                "ano":      ano,
            })

        self.log.info("  Número %s (%s) — artigos: %d",
                      fasciculo["numero"], ano, len(artigos))
        return artigos

    # ── Auxiliares privados ──────────────────────────────────────────

    @staticmethod
    def _link_pdf_do_item(li: BeautifulSoup) -> str | None:
        """Retorna a URL do PDF se o <li> contiver exatamente um link .pdf."""
        links_pdf = [
            a["href"] for a in li.find_all("a", href=True)
            if a["href"].lower().endswith(".pdf")
        ]
        return links_pdf[0] if len(links_pdf) == 1 else None

    @staticmethod
    def _extrair_titulo_autor(li: BeautifulSoup) -> tuple[str, str]:
        """
        Extrai título e autor de um <li> do GEN.
        Estrutura típica:
            <a href="...pdf">Título do artigo</a>
            NOME DO AUTOR
        O texto do link é o título; o texto remanescente é o autor.
        """
        link = li.find("a")
        titulo = link.get_text(strip=True) if link else ""

        # remove texto do link para isolar o nome do autor
        texto_completo = li.get_text(separator="\n")
        linhas = [l.strip() for l in texto_completo.split("\n")
                  if l.strip() and l.strip() != titulo]
        autor = linhas[0] if linhas else ""

        return titulo, autor

    @staticmethod
    def _extrair_ano(soup: BeautifulSoup) -> str:
        """
        Heurística: procura sequência de 4 dígitos de 1900–2099
        em texto puro da página, fora de URLs.
        """
        texto = soup.get_text()
        candidatos = re.findall(r"\b(19\d{2}|20\d{2})\b", texto)
        if candidatos:
            # retorna o mais frequente
            from collections import Counter
            return Counter(candidatos).most_common(1)[0][0]
        return "?"

    def pasta_fasciculo(self, artigo: dict) -> str:
        """GEN usa número simples, sem volume."""
        numero = artigo.get("numero", "sem_numero")
        ano    = artigo.get("ano", "sem_ano")
        return os.path.join(self.pasta_base, str(ano), f"n{numero}")

    def nome_arquivo(self, artigo: dict, lang: str, url_pdf: str) -> str:
        """GEN: sem sufixo de idioma (há sempre apenas um PDF por artigo)."""
        base = slugify(artigo.get("titulo", "")) or "artigo_sem_titulo"
        ext  = os.path.splitext(urlparse(url_pdf).path)[-1] or ".pdf"
        return f"{base}{ext}"


# ══════════════════════════════════════════════════════════════════════
# ADAPTADOR 3 — OJS (Open Journal Systems) — genérico
# ══════════════════════════════════════════════════════════════════════

class AdaptadorOJS(PlataformaBase):
    """
    Adaptador genérico para qualquer periódico hospedado em OJS 3.x.

    OJS é o sistema de publicação acadêmica de código aberto mais
    utilizado no mundo (44 000+ periódicos em 148 países). Uma vez
    parametrizado com base_url e journal_slug, este adaptador funciona
    para qualquer instalação OJS sem alteração de código.

    Exemplo de uso
    ──────────────
      # Estudios Nietzsche (Universidad de Málaga):
      AdaptadorOJS("https://revistas.uma.es", "estnie")

      # Qualquer outro OJS:
      AdaptadorOJS("https://ojs.exemplo.org", "minha-revista")

    Estrutura de URLs do OJS 3.x
    ─────────────────────────────
    Arquivo : {base}/index.php/{slug}/{lang}/issue/archive
    Fascículo: {base}/index.php/{slug}/{lang}/issue/view/{issue_id}
    Artigo  : {base}/index.php/{slug}/{lang}/article/view/{article_id}
    PDF     : {base}/index.php/{slug}/{lang}/article/download/{art_id}/{galley_id}
              (nota: /article/view/{art}/{galley} serve o PDF inline no browser;
               /article/download/{art}/{galley} é a URL de download direto)

    Particularidades em relação ao SciELO e GEN
    ─────────────────────────────────────────────
    1. IDs numéricos opacos — número e ano do fascículo não estão na URL;
       são extraídos do texto da página via regex ("Núm. 22 (2022)").
    2. URL de PDF é galley viewer, não download direto — a substituição
       view→download é feita em _url_download().
    3. Metadados ricos via citation_* — DOI, título, autores e abstract
       disponíveis nas metatags da página do artigo, idêntico ao SciELO.
    4. Seções editoriais — artigos agrupados em seções (Artículos,
       Materiales, Recensiones). O adaptador coleta todas as seções.
    """

    def __init__(self,
                 base_url: str,
                 journal_slug: str,
                 lang: str = "es"):
        """
        Args
        ────
        base_url      : raiz do servidor OJS, sem barra final.
                        Ex.: "https://revistas.uma.es"
        journal_slug  : identificador da revista na URL.
                        Ex.: "estnie"
        lang          : prefixo de idioma da interface OJS.
                        Ex.: "es", "en", "pt". Padrão: "es".
                        (afeta apenas a navegação; PDFs são independentes de idioma)
        """
        self.base_url     = base_url.rstrip("/")
        self.journal_slug = journal_slug
        self.lang         = lang

        # raiz das URLs da revista: .../index.php/{slug}/{lang}
        self._raiz = f"{self.base_url}/index.php/{journal_slug}/{lang}"

        self.nome       = f"ojs_{journal_slug}"
        self.pasta_base = f"downloads_{self.nome}"
        super().__init__()

    # ── Camada 1: arquivo de fascículos ─────────────────────────────

    def coletar_fasciculos(self) -> list[dict]:
        url_arquivo = f"{self._raiz}/issue/archive"
        self.log.info("=== OJS — arquivo: %s", url_arquivo)
        soup = obter_soup(url_arquivo, self.log)
        if soup is None:
            return []

        fasciculos = []
        vistos = set()

        # OJS marca cada fascículo com <a href=".../issue/view/{id}">
        padrao_issue = re.compile(r"/issue/view/(\d+)")

        for a in soup.find_all("a", href=padrao_issue):
            href = urljoin(self.base_url, a["href"])
            m = padrao_issue.search(href)
            if not m:
                continue
            issue_id = m.group(1)
            if issue_id in vistos:
                continue
            vistos.add(issue_id)

            # extrai número e ano do texto do link ou do elemento pai
            texto = a.get_text(" ", strip=True)
            if not texto:
                # tenta o elemento próximo (sibling ou parent)
                bloco = a.find_parent() or a
                texto = bloco.get_text(" ", strip=True)

            numero = self._extrair_numero(texto)
            ano    = self._extrair_ano_texto(texto)

            fasciculos.append({
                "url":      href,
                "issue_id": issue_id,
                "numero":   numero,
                "ano":      ano,
            })

        self.log.info("Fascículos encontrados: %d", len(fasciculos))
        return fasciculos

    # ── Camada 2: artigos do fascículo ──────────────────────────────

    def coletar_artigos(self, fasciculo: dict) -> list[dict]:
        soup = obter_soup(fasciculo["url"], self.log)
        if soup is None:
            return []

        artigos = []
        vistos_art = set()

        # Na página do fascículo, cada artigo aparece como <li> com:
        #   <h3><a href=".../article/view/{id}">Título</a></h3>
        #   nome do autor (texto do li)
        #   <a href=".../article/view/{id}/{galley_id}">pdf</a>
        padrao_art    = re.compile(r"/article/view/(\d+)$")
        padrao_galley = re.compile(r"/article/view/(\d+)/(\d+)$")

        for li in soup.find_all("li"):
            # identifica link de artigo (sem galley_id)
            link_artigo = None
            for a in li.find_all("a", href=padrao_art):
                link_artigo = a
                break
            if link_artigo is None:
                continue

            href_art = urljoin(self.base_url, link_artigo["href"])
            m = padrao_art.search(href_art)
            if not m:
                continue
            art_id = m.group(1)
            if art_id in vistos_art:
                continue
            vistos_art.add(art_id)

            titulo  = link_artigo.get_text(strip=True)
            autores = self._extrair_autores_li(li, titulo)

            # coleta links de PDF (galley) presentes no mesmo <li>
            urls_pdf = {}
            for a_pdf in li.find_all("a", href=padrao_galley):
                href_pdf = urljoin(self.base_url, a_pdf["href"])
                m_g = padrao_galley.search(href_pdf)
                if m_g:
                    galley_id = m_g.group(2)
                    # converte viewer → download direto
                    url_dl = self._url_download(m_g.group(1), galley_id)
                    label  = a_pdf.get_text(strip=True).lower() or f"galley_{galley_id}"
                    urls_pdf[label] = url_dl

            artigos.append({
                "art_id":    art_id,
                "url_fonte": href_art,
                "titulo":    titulo,
                "autores":   autores,
                "doi":       "",
                "resumo":    "",
                "urls_pdf":  urls_pdf,
                "numero":    fasciculo.get("numero", "?"),
                "ano":       fasciculo.get("ano", "?"),
            })

        self.log.info("  Fascículo n.%s (%s) — artigos: %d",
                      fasciculo.get("numero"), fasciculo.get("ano"), len(artigos))
        return artigos

    # ── Camada 3: metadados detalhados (página do artigo) ────────────

    def enriquecer_metadados(self, artigo: dict) -> dict:
        """
        OJS expõe metatags citation_* completas na página do artigo:
        citation_title, citation_author (múltiplas), citation_doi,
        citation_abstract_html_url, description (= resumo).
        Estratégia idêntica ao AdaptadorSciELO.
        """
        soup = obter_soup(artigo["url_fonte"], self.log)
        if soup is None:
            self.log.warning("Metadados indisponíveis: art_id=%s", artigo.get("art_id"))
            return artigo

        # título (metatag tem precedência sobre texto do link)
        meta_titulo = soup.find("meta", {"name": "citation_title"})
        if meta_titulo and meta_titulo.get("content"):
            artigo["titulo"] = meta_titulo["content"].strip()

        # autores — múltiplas metatags citation_author
        autores = [m["content"].strip()
                   for m in soup.find_all("meta", {"name": "citation_author"})
                   if m.get("content")]
        if autores:
            artigo["autores"] = "; ".join(autores)

        # DOI
        meta_doi = soup.find("meta", {"name": "citation_doi"})
        if meta_doi and meta_doi.get("content"):
            artigo["doi"] = meta_doi["content"].strip()
        else:
            el_doi = soup.find("a", href=re.compile(r"doi\.org"))
            if el_doi:
                artigo["doi"] = el_doi["href"].strip()

        # resumo — OJS usa <meta name="description"> ou <div class="abstract">
        meta_desc = soup.find("meta", {"name": "description"})
        if meta_desc and meta_desc.get("content"):
            artigo["resumo"] = meta_desc["content"].strip()[:800]
        else:
            el_abs = soup.find(class_=re.compile(r"abstract"))
            if el_abs:
                artigo["resumo"] = re.sub(r"\s+", " ",
                                          el_abs.get_text()).strip()[:800]

        # PDFs ausentes (fallback: coleta galleys da página do artigo)
        if not artigo["urls_pdf"]:
            padrao_g = re.compile(r"/article/view/(\d+)/(\d+)$")
            for a in soup.find_all("a", href=padrao_g):
                href = urljoin(self.base_url, a["href"])
                m = padrao_g.search(href)
                if m:
                    label  = a.get_text(strip=True).lower() or "pdf"
                    url_dl = self._url_download(m.group(1), m.group(2))
                    artigo["urls_pdf"][label] = url_dl

        return artigo

    # ── Auxiliares privados ──────────────────────────────────────────

    def _url_download(self, art_id: str, galley_id: str) -> str:
        """
        Constrói a URL de download direto do PDF.
        OJS distingue:
          /article/view/{art}/{galley}     → viewer HTML (não baixa)
          /article/download/{art}/{galley} → download binário direto
        """
        return f"{self._raiz}/article/download/{art_id}/{galley_id}"

    @staticmethod
    def _extrair_numero(texto: str) -> str:
        """Extrai número do fascículo de strings como 'Núm. 22 (2022)'."""
        m = re.search(r"[Nn][uú]m\.?\s*(\d+)", texto)
        return m.group(1) if m else "?"

    @staticmethod
    def _extrair_ano_texto(texto: str) -> str:
        """Extrai ano de strings como 'Núm. 22 (2022)'."""
        m = re.search(r"\((\d{4})\)", texto)
        return m.group(1) if m else "?"

    @staticmethod
    def _extrair_autores_li(li: BeautifulSoup, titulo: str) -> str:
        """
        Extrai nomes de autores do bloco <li> do fascículo OJS.
        OJS coloca os autores como texto entre o título e o link de PDF,
        tipicamente em <span> ou como texto puro após o <h3>.
        """
        # tenta primeiro spans com classe de autor
        spans = li.find_all("span", class_=re.compile(r"author|contrib"))
        if spans:
            return "; ".join(s.get_text(strip=True) for s in spans if s.get_text(strip=True))

        # fallback: linhas de texto que não sejam o título nem "pdf"
        linhas = [
            l.strip() for l in li.get_text(separator="\n").split("\n")
            if l.strip()
            and l.strip() != titulo
            and l.strip().lower() not in ("pdf", "html", "epub", "xml")
            and not re.match(r"^\d+[-–]\d+$", l.strip())   # ignora paginação
        ]
        return linhas[0] if linhas else ""

    def nome_arquivo(self, artigo: dict, lang: str, url_pdf: str) -> str:
        """OJS: sem sufixo de idioma quando há um único galley por artigo."""
        base = slugify(artigo.get("titulo", "")) or f"art_{artigo.get('art_id', 'X')}"
        ext  = ".pdf"
        sufixo = f"_{lang}" if lang not in ("pdf", "galley_1", "xx") else ""
        return f"{base}{sufixo}{ext}"


# ══════════════════════════════════════════════════════════════════════
# ORQUESTRADOR — independente de plataforma
# ══════════════════════════════════════════════════════════════════════

def executar(plataforma: PlataformaBase,
             fasciculos_filtro: list[str] | None = None):
    """
    Executa a coleta completa para uma plataforma.

    Args
    ────
    plataforma       : instância de qualquer subclasse de PlataformaBase
    fasciculos_filtro: lista de números de fascículo a processar
                       (ex.: ["30", "31"]). None = todos.
    """
    log = plataforma.log
    inicio = datetime.now()
    log.info("══════════════════════════════════════")
    log.info("Plataforma : %s", plataforma.nome)
    log.info("Início     : %s", inicio.strftime("%Y-%m-%d %H:%M:%S"))
    if fasciculos_filtro:
        log.info("Filtro     : números %s", fasciculos_filtro)
    log.info("══════════════════════════════════════")

    os.makedirs(plataforma.pasta_base, exist_ok=True)
    inicializar_csv(plataforma.arquivo_csv)

    fasciculos = plataforma.coletar_fasciculos()
    if not fasciculos:
        log.error("Nenhum fascículo encontrado.")
        return

    if fasciculos_filtro:
        fasciculos = [f for f in fasciculos
                      if str(f.get("numero", "")) in fasciculos_filtro]
        log.info("Após filtro: %d fascículo(s) a processar", len(fasciculos))

    total_artigos = total_pdfs = total_falhas = 0

    for fasciculo in fasciculos:
        artigos = plataforma.coletar_artigos(fasciculo)

        for artigo in artigos:
            total_artigos += 1
            artigo  = plataforma.enriquecer_metadados(artigo)
            salvos  = plataforma.baixar_pdfs_artigo(artigo)
            total_pdfs   += len(salvos)
            total_falhas += len(artigo.get("urls_pdf", {})) - len(salvos)
            registrar_csv(plataforma.arquivo_csv, artigo, salvos)

    fim     = datetime.now()
    duracao = int((fim - inicio).total_seconds())
    log.info("══════════════════════════════════════")
    log.info("Concluído em %ds", duracao)
    log.info("Fascículos : %d", len(fasciculos))
    log.info("Artigos    : %d", total_artigos)
    log.info("PDFs salvos: %d", total_pdfs)
    log.info("Falhas     : %d", total_falhas)
    log.info("CSV        : %s", plataforma.arquivo_csv)
    log.info("══════════════════════════════════════")


# ══════════════════════════════════════════════════════════════════════
# EXECUÇÃO
# Descomente o bloco correspondente à plataforma desejada.
# ══════════════════════════════════════════════════════════════════════

if __name__ == "__main__":

    # ── Opção A: SciELO — periódico Cadernos Nietzsche (completo) ───
    # executar(AdaptadorSciELO(journal_id="cniet"))

    # ── Opção B: SciELO — apenas fascículos específicos ─────────────
    # executar(AdaptadorSciELO(journal_id="cniet"), fasciculos_filtro=["3", "2"])

    # ── Opção C: SciELO — outro periódico (basta trocar journal_id) ─
    # executar(AdaptadorSciELO(journal_id="trans", langs=["pt", "en"]))

    # ── Opção D: GEN — todos os números ─────────────────────────────
    # executar(AdaptadorGEN())

    # ── Opção E: GEN — apenas números selecionados ──────────────────
    # executar(AdaptadorGEN(), fasciculos_filtro=["30", "31", "32"])

    # ── Opção F: OJS — Estudios Nietzsche (UMA), todos os números ───
    executar(AdaptadorOJS("https://revistas.uma.es", "estnie"))

    # ── Opção G: OJS — Estudios Nietzsche, números específicos ──────
    # executar(AdaptadorOJS("https://revistas.uma.es", "estnie"),
    #          fasciculos_filtro=["22", "23", "24"])

    # ── Opção H: OJS — qualquer outra revista OJS ───────────────────
    # executar(AdaptadorOJS("https://ojs.exemplo.org", "minha-revista", lang="pt"))

    # ── Opção I: múltiplas plataformas sequencialmente ───────────────
    # for plataforma in [AdaptadorSciELO("cniet"), AdaptadorGEN(),
    #                    AdaptadorOJS("https://revistas.uma.es", "estnie")]:
    #     executar(plataforma)
