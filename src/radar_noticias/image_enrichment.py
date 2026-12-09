"""Enriquecimento assíncrono de imagens de capa para o Radar Diário de Notícias."""

from __future__ import annotations

import asyncio
import logging
import re
from typing import Any, Optional
from urllib.parse import urljoin, urlparse

import httpx
from bs4 import BeautifulSoup

from .models import DailyReportData, VerifiedArticle

logger = logging.getLogger("radar_noticias.images")

_BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)

_INVALID_IMAGE_PATTERNS = re.compile(
    r"(favicon|\.ico(\?|$)|\.svg(\?|$)|1x1|pixel|spacer|blank\.gif|beacon|"
    r"tracking|placeholder|default[-_]?image|no[-_]?image|logo[-_]?default|"
    r"share[-_]?default|og[-_]?default)",
    re.IGNORECASE,
)


def clean_image_url(raw_url: Optional[str], page_url: str = "") -> Optional[str]:
    """Normaliza e valida uma URL de imagem, descartando pixels, favicons e SVGs."""
    if not raw_url or not isinstance(raw_url, str):
        return None
    candidate = raw_url.strip()
    if not candidate or candidate.startswith(("data:", "javascript:", "mailto:")):
        return None
    if page_url:
        candidate = urljoin(page_url, candidate)
    parsed = urlparse(candidate)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return None
    if _INVALID_IMAGE_PATTERNS.search(candidate):
        return None
    return candidate


def extract_rss_image(entry: Any, base_url: str = "") -> Optional[str]:
    """Extrai imagem de capa de um item RSS/Atom (media:content, media:thumbnail, enclosure)."""
    # 1. media:content
    media_content = getattr(entry, "media_content", None) or (
        entry.get("media_content") if isinstance(entry, dict) else None
    )
    if isinstance(media_content, list):
        for media in media_content:
            if not isinstance(media, dict):
                continue
            mtype = str(media.get("type", "")).lower()
            medium = str(media.get("medium", "")).lower()
            if mtype.startswith("image/") or medium == "image" or not mtype:
                cleaned = clean_image_url(media.get("url"), base_url)
                if cleaned:
                    return cleaned

    # 2. media:thumbnail
    media_thumb = getattr(entry, "media_thumbnail", None) or (
        entry.get("media_thumbnail") if isinstance(entry, dict) else None
    )
    if isinstance(media_thumb, list):
        for thumb in media_thumb:
            if isinstance(thumb, dict):
                cleaned = clean_image_url(thumb.get("url"), base_url)
                if cleaned:
                    return cleaned

    # 3. enclosure com MIME type de imagem
    enclosures = getattr(entry, "enclosures", None) or (
        entry.get("enclosures") if isinstance(entry, dict) else None
    )
    if isinstance(enclosures, list):
        for enc in enclosures:
            if not isinstance(enc, dict):
                continue
            etype = str(enc.get("type", "")).lower()
            if etype.startswith("image/"):
                cleaned = clean_image_url(enc.get("href") or enc.get("url"), base_url)
                if cleaned:
                    return cleaned

    return None


def _extract_meta_image_from_html(html_head: str, page_url: str) -> Optional[str]:
    """Extrai og:image:secure_url, og:image ou twitter:image do HTML."""
    soup = BeautifulSoup(html_head, "html.parser")
    selectors = [
        ("meta", {"property": "og:image:secure_url"}),
        ("meta", {"property": "og:image"}),
        ("meta", {"name": "twitter:image"}),
        ("meta", {"property": "twitter:image"}),
    ]
    for tag_name, attrs in selectors:
        tag = soup.find(tag_name, attrs=attrs)
        if tag and tag.get("content"):
            cleaned = clean_image_url(str(tag["content"]), page_url)
            if cleaned:
                return cleaned
    return None


async def _fetch_og_image(
    client: httpx.AsyncClient,
    url: str,
    semaphore: asyncio.Semaphore,
) -> Optional[str]:
    """Faz GET leve lendo apenas o <head> (quando possível) com timeout de 5s."""
    async with semaphore:
        try:
            async with client.stream("GET", url, follow_redirects=True) as resp:
                if resp.status_code >= 400:
                    return None
                content_type = resp.headers.get("content-type", "").lower()
                if "html" not in content_type and "xml" not in content_type:
                    return None
                chunks: list[bytes] = []
                total_bytes = 0
                max_bytes = 131072  # 128 KB suficientes para o <head>
                async for chunk in resp.aiter_bytes(chunk_size=8192):
                    chunks.append(chunk)
                    total_bytes += len(chunk)
                    if b"</head>" in chunk.lower() or total_bytes >= max_bytes:
                        break
                html_text = b"".join(chunks).decode("utf-8", errors="ignore")
                return _extract_meta_image_from_html(html_text, str(resp.url))
        except Exception:
            return None


async def enrich_report_images(
    report_data: DailyReportData,
    verified_articles: list[VerifiedArticle],
    *,
    max_concurrency: int = 10,
) -> DailyReportData:
    """Popula imagem_url em notícias, destaques e oportunidades sem interromper em falhas."""
    rss_by_id: dict[str, str] = {}
    rss_by_url: dict[str, str] = {}
    for art in verified_articles:
        if art.image_url:
            cleaned = clean_image_url(art.image_url, art.url)
            if cleaned:
                rss_by_id[art.article_id] = cleaned
                rss_by_url[art.url] = cleaned

    urls_to_fetch: set[str] = set()

    for block in report_data.blocks:
        for item in block.items:
            img = item.image_url or rss_by_id.get(item.article_id) or rss_by_url.get(item.url)
            if img:
                item.image_url = img
            else:
                urls_to_fetch.add(item.url)

    for hl in report_data.highlights:
        img = hl.image_url or rss_by_url.get(hl.url)
        if img:
            hl.image_url = img
        else:
            urls_to_fetch.add(hl.url)

    for op in report_data.opportunities:
        img = op.image_url or rss_by_url.get(op.url)
        if img:
            op.image_url = img
        else:
            urls_to_fetch.add(op.url)

    if not urls_to_fetch:
        return report_data

    semaphore = asyncio.Semaphore(max_concurrency)
    fetched: dict[str, Optional[str]] = {}
    timeout = httpx.Timeout(5.0, connect=3.0)
    headers = {"User-Agent": _BROWSER_UA, "Accept": "text/html,application/xhtml+xml"}

    try:
        async with httpx.AsyncClient(timeout=timeout, headers=headers) as client:
            tasks = {
                url: asyncio.create_task(_fetch_og_image(client, url, semaphore))
                for url in urls_to_fetch
            }
            for url, task in tasks.items():
                try:
                    fetched[url] = await task
                except Exception:
                    fetched[url] = None
    except Exception as exc:
        logger.warning("Falha geral no enriquecimento de imagens (ignorado): %s", exc)

    for block in report_data.blocks:
        for item in block.items:
            if not item.image_url:
                item.image_url = fetched.get(item.url)

    for hl in report_data.highlights:
        if not hl.image_url:
            hl.image_url = fetched.get(hl.url)

    for op in report_data.opportunities:
        if not op.image_url:
            op.image_url = fetched.get(op.url)

    return report_data
