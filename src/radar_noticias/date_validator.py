"""Validação rigorosa da data original de publicação (janela exata de 48 horas)."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any
from urllib.parse import urlparse

from bs4 import BeautifulSoup
from dateutil import parser as date_parser

from .config_loader import BRT, TimeWindow


# Meta tags que representam EXCLUSIVAMENTE publicação original (nunca atualização/modificação)
PUBLISH_META_KEYS = {
    "article:published_time",
    "og:article:published_time",
    "og:published_time",
    "publishdate",
    "pubdate",
    "publication_date",
    "publish-date",
    "published_time",
    "dc.date.issued",
    "dc.date.created",
    "dcterms.issued",
    "dcterms.created",
    "datepublished",
    "sailthru.date",
    "cxenseparse:recs:publishtime",
    "cxenseparse:publishtime",
    "parsely-pub-date",
    "shareaholic:article_published_time",
    "cXenseParse:recs:publishtime",
    "dt_publicacao",
    "data_publicacao",
}

UPDATE_HINTS = ("update", "modif", "atualiz", "edit", "revis", "modified")

PT_MONTHS = {
    "janeiro": 1,
    "jan": 1,
    "fevereiro": 2,
    "fev": 2,
    "março": 3,
    "marco": 3,
    "mar": 3,
    "abril": 4,
    "abr": 4,
    "maio": 5,
    "mai": 5,
    "junho": 6,
    "jun": 6,
    "julho": 7,
    "jul": 7,
    "agosto": 8,
    "ago": 8,
    "setembro": 9,
    "set": 9,
    "outubro": 10,
    "out": 10,
    "novembro": 11,
    "nov": 11,
    "dezembro": 12,
    "dez": 12,
}

URL_DATE_RE = re.compile(r"/(20[12]\d)[/-](0[1-9]|1[0-2])[/-](0[1-9]|[12]\d|3[01])(?:[/-]|$)")
PT_DATE_TEXT_RE = re.compile(
    r"\b(\d{1,2})/(\d{1,2})/(20[12]\d)(?:\s*(?:às|as|-|,|•|·)?\s*(\d{1,2})[h:](\d{2}))?\b",
    re.IGNORECASE,
)
PT_EXTENSO_RE = re.compile(
    r"\b(\d{1,2})\s+de\s+([a-zç]+)\s+de\s+(20[12]\d)(?:\s*(?:às|as|-|,)?\s*(\d{1,2})[h:](\d{2}))?\b",
    re.IGNORECASE,
)


@dataclass
class VerifiedDateResult:
    published_at: datetime
    has_exact_time: bool
    method: str
    modified_at: datetime | None = None


def _has_time_component(raw: str) -> bool:
    return bool(re.search(r"([T\s]\d{1,2}:\d{2}|\b\d{1,2}h\d{2}\b)", raw))


def parse_datetime_string(raw: str, assume_brt_if_naive: bool = True) -> tuple[datetime | None, bool]:
    """Converte string de data/hora para datetime timezone-aware em BRT."""
    if not raw or not isinstance(raw, str):
        return None, False
    text = raw.strip()
    if len(text) < 8 or len(text) > 80:
        return None, False

    # Formato brasileiro explícito DD/MM/AAAA [HH:MM]
    m_br = PT_DATE_TEXT_RE.search(text)
    if m_br and not re.match(r"^20\d{2}-\d{2}-\d{2}", text):
        try:
            d, mo, y = int(m_br.group(1)), int(m_br.group(2)), int(m_br.group(3))
            if m_br.group(4) is not None:
                dt = datetime(y, mo, d, int(m_br.group(4)), int(m_br.group(5)), tzinfo=BRT)
                return dt, True
            return datetime(y, mo, d, 0, 0, tzinfo=BRT), False
        except ValueError:
            pass

    # Formato brasileiro por extenso: "22 de novembro de 2026"
    m_ext = PT_EXTENSO_RE.search(text)
    if m_ext:
        mo_name = m_ext.group(2).lower()
        if mo_name in PT_MONTHS:
            try:
                d, mo, y = int(m_ext.group(1)), PT_MONTHS[mo_name], int(m_ext.group(3))
                if m_ext.group(4) is not None:
                    dt = datetime(y, mo, d, int(m_ext.group(4)), int(m_ext.group(5)), tzinfo=BRT)
                    return dt, True
                return datetime(y, mo, d, 0, 0, tzinfo=BRT), False
            except ValueError:
                pass

    has_time = _has_time_component(text)
    try:
        dt = date_parser.parse(text, fuzzy=False)
    except Exception:
        try:
            dt = date_parser.parse(text, fuzzy=True)
        except Exception:
            return None, False

    # Sanidade de ano
    if dt.year < 2015 or dt.year > 2035:
        return None, False

    if dt.tzinfo is None:
        if assume_brt_if_naive:
            dt = dt.replace(tzinfo=BRT)
        else:
            from datetime import timezone

            dt = dt.replace(tzinfo=timezone.utc).astimezone(BRT)
    else:
        dt = dt.astimezone(BRT)

    return dt, has_time


def extract_url_date(url: str) -> date | None:
    """Extrai data de calendário explícita presente no caminho da URL, se existir."""
    try:
        path = urlparse(url).path
        m = URL_DATE_RE.search(path)
        if m:
            return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    except Exception:
        pass
    return None


def _iter_jsonld_objects(data: Any):
    if isinstance(data, dict):
        yield data
        if "@graph" in data and isinstance(data["@graph"], list):
            for item in data["@graph"]:
                yield from _iter_jsonld_objects(item)
        for key in ("mainEntity", "itemListElement", "hasPart"):
            if key in data:
                yield from _iter_jsonld_objects(data[key])
    elif isinstance(data, list):
        for item in data:
            yield from _iter_jsonld_objects(item)


def extract_publication_date_from_html(html: str, url: str) -> VerifiedDateResult | None:
    """Extrai a data ORIGINAL de publicação do HTML, rejeitando datas de mera atualização."""
    if not html:
        return None

    is_br_site = ".br" in urlparse(url).netloc.lower()
    soup = BeautifulSoup(html, "lxml")

    modified_dt: datetime | None = None

    # 1) JSON-LD: fonte mais confiável de datePublished vs dateModified
    for script in soup.find_all("script", attrs={"type": re.compile(r"ld\+json", re.I)}):
        raw_json = script.string or script.get_text()
        if not raw_json or not raw_json.strip():
            continue
        try:
            parsed = json.loads(raw_json)
        except Exception:
            continue

        for obj in _iter_jsonld_objects(parsed):
            if not isinstance(obj, dict):
                continue
            obj_type = obj.get("@type", "")
            if isinstance(obj_type, list):
                obj_type = " ".join(str(t) for t in obj_type)
            obj_type_l = str(obj_type).lower()

            if "datemodified" in {k.lower() for k in obj.keys()}:
                mod_raw = obj.get("dateModified")
                if isinstance(mod_raw, str):
                    m_dt, _ = parse_datetime_string(mod_raw, assume_brt_if_naive=is_br_site)
                    if m_dt:
                        modified_dt = m_dt

            pub_raw = obj.get("datePublished") or obj.get("dateCreated")
            if isinstance(pub_raw, str):
                # Prioriza objetos do tipo NewsArticle, Article, BlogPosting, ReportageNewsArticle, WebPage
                if not obj_type_l or any(
                    k in obj_type_l for k in ("article", "blog", "news", "report", "webpage", "posting", "press")
                ):
                    dt, has_time = parse_datetime_string(pub_raw, assume_brt_if_naive=is_br_site)
                    if dt:
                        return VerifiedDateResult(
                            published_at=dt,
                            has_exact_time=has_time,
                            method="jsonld_datePublished",
                            modified_at=modified_dt,
                        )

    # 2) Meta tags HTML de publicação original
    for meta in soup.find_all("meta"):
        key = (
            meta.get("property")
            or meta.get("name")
            or meta.get("itemprop")
            or meta.get("http-equiv")
            or ""
        ).strip().lower()
        content = (meta.get("content") or "").strip()
        if not key or not content:
            continue
        if key in ("article:modified_time", "og:updated_time", "datemodified"):
            m_dt, _ = parse_datetime_string(content, assume_brt_if_naive=is_br_site)
            if m_dt:
                modified_dt = m_dt
            continue
        if key in PUBLISH_META_KEYS:
            dt, has_time = parse_datetime_string(content, assume_brt_if_naive=is_br_site)
            if dt:
                return VerifiedDateResult(
                    published_at=dt,
                    has_exact_time=has_time,
                    method=f"meta_{key}",
                    modified_at=modified_dt,
                )

    # 3) Tag <time itemprop="datePublished"> explícita
    for t in soup.find_all("time"):
        itemprop = (t.get("itemprop") or "").lower()
        if "published" in itemprop or "created" in itemprop:
            val = t.get("datetime") or t.get_text(" ", strip=True)
            dt, has_time = parse_datetime_string(val, assume_brt_if_naive=is_br_site)
            if dt:
                return VerifiedDateResult(
                    published_at=dt,
                    has_exact_time=has_time,
                    method="html_time_itemprop",
                    modified_at=modified_dt,
                )

    # 4) Primeira tag <time datetime="..."> que NÃO seja de atualização/modificação
    for t in soup.find_all("time"):
        attrs_blob = " ".join(
            [
                str(t.get("class") or ""),
                str(t.get("id") or ""),
                str(t.get("itemprop") or ""),
                t.get_text(" ", strip=True)[:60],
            ]
        ).lower()
        if any(h in attrs_blob for h in UPDATE_HINTS):
            continue
        val = t.get("datetime") or t.get_text(" ", strip=True)
        dt, has_time = parse_datetime_string(val, assume_brt_if_naive=is_br_site)
        if dt:
            return VerifiedDateResult(
                published_at=dt,
                has_exact_time=has_time,
                method="html_time",
                modified_at=modified_dt,
            )

    return None


def is_within_48h_window(
    pub_dt: datetime,
    has_exact_time: bool,
    window: TimeWindow,
) -> bool:
    """Aplica o filtro rigoroso de 48h anteriores às 19h15 (America/Sao_Paulo)."""
    pub_brt = pub_dt.astimezone(BRT)

    # Não aceitar datas futuras além de 10 minutos de tolerância de relógio da fonte
    if pub_brt > window.end + timedelta(minutes=10):
        return False

    if has_exact_time:
        return window.start <= pub_brt <= (window.end + timedelta(minutes=10))

    # Sem horário exato (somente data DD/MM/AAAA):
    # Só podemos confirmar com certeza dentro das 48h se o dia for estritamente posterior
    # ao dia de início da janela (window.start.date()) e <= window.end.date().
    # Se for igual a window.start.date(), não dá para provar que foi após 19h15 -> rejeita!
    pub_d = pub_brt.date()
    return window.start.date() < pub_d <= window.end.date()


def validate_article_publication_date(
    *,
    html: str | None,
    url: str,
    feed_published_at: datetime | None,
    is_primary_feed: bool,
    window: TimeWindow,
) -> VerifiedDateResult | None:
    """
    Valida a data original de publicação combinando HTML da fonte, URL e feed primário.
    Retorna VerifiedDateResult somente se a data original for CONFIRMADA dentro das 48h.
    """
    # 1) Verificação de data explícita na URL (impede notícias antigas re-publicadas/atualizadas)
    url_date = extract_url_date(url)
    if url_date is not None:
        # Margem de 1 dia apenas para fusos UTC+ vs BRT na fronteira da meia-noite
        if url_date < (window.start.date() - timedelta(days=1)):
            return None

    # 2) Preferência absoluta: data original verificada diretamente no HTML da página fonte
    if html:
        html_result = extract_publication_date_from_html(html, url)
        if html_result is not None:
            # Se a página expôs data original, ela é a verdade absoluta —
            # se for anterior à janela, REJEITA imediatamente (mesmo se o feed disse que é nova!)
            if is_within_48h_window(html_result.published_at, html_result.has_exact_time, window):
                # Checagem extra contra URL muito antiga
                if url_date and (html_result.published_at.date() - url_date).days > 2:
                    return None
                return html_result
            return None

    # 3) Fallback ESTRITO: apenas quando veio de RSS oficial/direto da própria fonte primária
    # com timestamp completo (ex.: site bloqueou scraping HTML ou usa JS pesado sem JSON-LD),
    # e a URL não contradiz a data.
    if is_primary_feed and feed_published_at is not None:
        feed_brt = feed_published_at.astimezone(BRT)
        if is_within_48h_window(feed_brt, True, window):
            if url_date and (feed_brt.date() - url_date).days > 2:
                return None
            return VerifiedDateResult(
                published_at=feed_brt,
                has_exact_time=True,
                method="primary_rss_verified",
            )

    # 4) Sem confirmação confiável da data original -> NÃO incluir!
    return None
