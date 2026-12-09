"""Motor de coleta multifonte com retry, respeito a robots.txt e validação de 48h."""

from __future__ import annotations

import asyncio
import base64
import html as html_lib
import logging
import os
import re
import unicodedata
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from typing import Any
from urllib.parse import quote_plus, urljoin, urlparse

import warnings
import feedparser
import httpx
import trafilatura
from bs4 import BeautifulSoup, MarkupResemblesLocatorWarning

warnings.filterwarnings("ignore", category=MarkupResemblesLocatorWarning)

from .config_loader import BRT, TimeWindow
from .date_validator import parse_datetime_string, validate_article_publication_date
from .image_enrichment import extract_rss_image
from .models import RawCandidate, SourceAudit, VerifiedArticle
from .robots import RobotsPolicyManager
from .storage import make_hash, normalize_title, normalize_url

logger = logging.getLogger(__name__)


def _strip_accents(text: str) -> str:
    return unicodedata.normalize("NFKD", text or "").encode("ascii", "ignore").decode("ascii").lower()


def _clean_html_text(text: str) -> str:
    if not text:
        return ""
    soup = BeautifulSoup(text, "lxml")
    cleaned = soup.get_text(" ", strip=True)
    return re.sub(r"\s+", " ", html_lib.unescape(cleaned)).strip()


def _parse_feed_entry_date(entry: Any) -> datetime | None:
    """Extrai data de publicação de uma entrada RSS/Atom (evitando updated quando published existir)."""
    # Prioriza published_parsed / published em vez de updated
    for attr in ("published_parsed", "created_parsed"):
        val = entry.get(attr)
        if val:
            try:
                dt = datetime(*val[:6], tzinfo=timezone.utc).astimezone(BRT)
                return dt
            except Exception:
                pass
    for attr in ("published", "pubDate", "created", "dc_date"):
        raw = entry.get(attr)
        if raw and isinstance(raw, str):
            try:
                dt = parsedate_to_datetime(raw)
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                return dt.astimezone(BRT)
            except Exception:
                dt2, _ = parse_datetime_string(raw, assume_brt_if_naive=False)
                if dt2:
                    return dt2
    return None


def decode_google_news_url_locally(url: str) -> str | None:
    """Decodifica URLs legadas CBMi... do Google News RSS localmente (sem contornar proteções)."""
    try:
        parsed = urlparse(url)
        if "news.google.com" not in parsed.netloc.lower():
            return url
        parts = [p for p in parsed.path.split("/") if p]
        if not parts:
            return None
        token = parts[-1]
        # Formatos AU_yqL... são criptografados no servidor do Google; não decodificamos via hack
        if token.startswith("AU_yqL"):
            return None
        padded = token + "=" * (-len(token) % 4)
        decoded = base64.urlsafe_b64decode(padded)
        # Procura URL http(s) em texto UTF-8/ASCII dentro do protobuf
        match = re.search(rb"https?://[^\x00-\x20\x7f-\xff\"'<>]+", decoded)
        if match:
            candidate = match.group(0).decode("utf-8", errors="ignore").strip()
            if candidate.startswith(("http://", "https://")) and "news.google.com" not in candidate:
                return candidate
    except Exception:
        return None
    return None


class MultiSourceCollector:
    """Coleta notícias de múltiplas fontes, valida janela de 48h e extrai conteúdo limpo."""

    def __init__(self, config: dict[str, Any], window: TimeWindow):
        self.config = config
        self.window = window
        http_cfg = config.get("http", {})
        self.user_agent = http_cfg.get(
            "user_agent",
            "RadarDiarioNoticiasBot/1.0 (+https://local.radar-noticias)",
        )
        self.timeout = float(http_cfg.get("timeout_seconds", 15))
        self.max_retries = int(http_cfg.get("max_retries", 3))
        self.per_domain_delay = float(http_cfg.get("per_domain_delay_seconds", 1.0))
        self.max_concurrent = int(http_cfg.get("max_concurrent_requests", 8))

        self.robots = RobotsPolicyManager(
            user_agent=self.user_agent,
            per_domain_delay=self.per_domain_delay,
            timeout=min(self.timeout, 8.0),
        )
        self.audits: list[SourceAudit] = []
        self.blocks_by_id = {b["id"]: b for b in config["blocks"]}
        self.block_keywords_norm = {
            b["id"]: [_strip_accents(k) for k in b.get("keywords", []) if k]
            for b in config["blocks"]
        }
        self.block_priority_keywords_norm = {
            b["id"]: [_strip_accents(k) for k in b.get("priority_keywords", []) if k]
            for b in config["blocks"]
        }

    async def _get_with_retry(
        self,
        client: httpx.AsyncClient,
        url: str,
        *,
        respect_robots: bool = True,
        accept_header: str = "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    ) -> tuple[httpx.Response | None, str | None, int]:
        """Executa GET com respeito a robots.txt, rate limit por domínio e retentativas."""
        if respect_robots:
            allowed = await self.robots.can_fetch(client, url)
            if not allowed:
                return None, "blocked_robots", 0

        last_err: str | None = None
        for attempt in range(1, self.max_retries + 1):
            await self.robots.wait_for_slot(client, url)
            try:
                resp = await client.get(
                    url,
                    headers={
                        "User-Agent": self.user_agent,
                        "Accept": accept_header,
                        "Accept-Language": "pt-BR,pt;q=0.9,en-US;q=0.8,en;q=0.7",
                    },
                    timeout=self.timeout,
                    follow_redirects=True,
                )
                if resp.status_code == 200:
                    return resp, None, attempt
                if resp.status_code in (429, 500, 502, 503, 504):
                    last_err = f"HTTP {resp.status_code}"
                    if attempt < self.max_retries:
                        await asyncio.sleep(1.5 * attempt)
                        continue
                    return None, last_err, attempt
                # 401/403/404 não devem ser insistidos nem contornados
                return None, f"HTTP {resp.status_code}", attempt
            except httpx.TimeoutException:
                last_err = "timeout"
                if attempt < self.max_retries:
                    await asyncio.sleep(1.5 * attempt)
            except Exception as exc:
                last_err = f"{type(exc).__name__}: {exc}"
                if attempt < self.max_retries:
                    await asyncio.sleep(1.0 * attempt)

        return None, last_err or "unknown_error", self.max_retries

    def _match_blocks(self, text: str, candidate_blocks: list[int], strict: bool) -> tuple[list[int], list[str]]:
        """Verifica em quais blocos o texto realmente se encaixa por palavras-chave."""
        norm_text = _strip_accents(text)
        matched_blocks: list[int] = []
        matched_kws: list[str] = []

        target_ids = candidate_blocks if candidate_blocks else list(self.blocks_by_id.keys())
        for bid in target_ids:
            kws = self.block_keywords_norm.get(bid, [])
            hits = [kw for kw in kws if kw in norm_text]
            if hits:
                matched_blocks.append(bid)
                matched_kws.extend(hits)

        if not matched_blocks and not strict and candidate_blocks:
            # Para feeds 100% dedicados a um único bloco (ex.: Boi Gordo, MPMG, MacMagazine)
            if len(candidate_blocks) == 1:
                matched_blocks = list(candidate_blocks)

        return sorted(set(matched_blocks)), sorted(set(matched_kws))[:10]

    def _has_priority_match(self, text: str, block_ids: list[int]) -> bool:
        norm_text = _strip_accents(text)
        for bid in block_ids:
            pkws = self.block_priority_keywords_norm.get(bid, [])
            if any(pk in norm_text for pk in pkws):
                return True
        return False

    async def _collect_direct_rss(self, client: httpx.AsyncClient) -> list[RawCandidate]:
        feeds = self.config.get("direct_rss_feeds", [])
        candidates: list[RawCandidate] = []
        sem = asyncio.Semaphore(self.max_concurrent)

        async def fetch_one(feed_cfg: dict[str, Any]) -> None:
            async with sem:
                name = feed_cfg["name"]
                display_name = feed_cfg.get("display_name") or name
                feed_prio = int(feed_cfg.get("priority", 2))
                url = feed_cfg["url"]
                blocks = feed_cfg.get("blocks", [])
                resp, err, attempts = await self._get_with_retry(
                    client,
                    url,
                    respect_robots=False,  # Feeds RSS/Atom públicos destinados à sindicação
                    accept_header="application/rss+xml,application/atom+xml,application/xml,text/xml;q=0.9,*/*;q=0.8",
                )
                now_brt = datetime.now(BRT)
                if resp is None:
                    status = "blocked_robots" if err == "blocked_robots" else ("timeout" if err == "timeout" else "error")
                    self.audits.append(
                        SourceAudit(
                            source_name=name,
                            source_channel="direct_rss",
                            url=url,
                            block_ids=blocks,
                            status=status,
                            items_found=0,
                            error_message=err,
                            attempts=attempts,
                            checked_at=now_brt,
                        )
                    )
                    logger.warning("Falha RSS direto [%s]: %s", name, err)
                    return

                parsed = feedparser.parse(resp.content)
                found = 0
                # Pré-filtro folgado de 72h no RSS (o corte estrito de 48h ocorre na validação da página)
                prefilter_start = self.window.start - timedelta(hours=24)

                for entry in parsed.entries[:40]:
                    title = _clean_html_text(entry.get("title", ""))
                    link = (entry.get("link") or "").strip()
                    if not title or not link or not link.startswith(("http://", "https://")):
                        continue

                    pub_dt = _parse_feed_entry_date(entry)
                    if pub_dt is not None and pub_dt < prefilter_start:
                        continue

                    summary = _clean_html_text(entry.get("summary") or entry.get("description") or "")
                    # Feeds multi-bloco exigem match de keyword; feeds 1-bloco temáticos são mais permissivos
                    strict_match = len(blocks) > 1 or feed_cfg.get("source_type") in ("agencia", "regional", "nacional")
                    matched_blocks, _ = self._match_blocks(f"{title} {summary}", blocks, strict=strict_match)
                    if not matched_blocks:
                        continue

                    candidates.append(
                        RawCandidate(
                            block_ids=matched_blocks,
                            title=title,
                            url=link,
                            source_name=display_name,
                            source_channel="direct_rss",
                            is_primary_feed=True,
                            feed_priority=feed_prio,
                            feed_published_at=pub_dt,
                            snippet=summary[:500],
                            image_url=extract_rss_image(entry, link),
                        )
                    )
                    found += 1

                self.audits.append(
                    SourceAudit(
                        source_name=name,
                        source_channel="direct_rss",
                        url=url,
                        block_ids=blocks,
                        status="ok",
                        items_found=found,
                        attempts=attempts,
                        checked_at=now_brt,
                    )
                )

        await asyncio.gather(*(fetch_one(f) for f in feeds))
        return candidates

    async def _collect_google_news_rss(self, client: httpx.AsyncClient) -> list[RawCandidate]:
        candidates: list[RawCandidate] = []
        sem = asyncio.Semaphore(4)

        tasks_spec: list[tuple[int, dict[str, str]]] = []
        for block in self.config["blocks"]:
            for q_cfg in block.get("google_news_queries", []):
                tasks_spec.append((block["id"], q_cfg))

        async def fetch_query(block_id: int, q_cfg: dict[str, str]) -> None:
            async with sem:
                query = q_cfg["query"]
                hl = q_cfg.get("hl", "pt-BR")
                gl = q_cfg.get("gl", "BR")
                lang_short = hl.split("-")[0]
                ceid = f"{gl}:{lang_short}"
                # Restringe busca a 2 dias no Google News RSS
                q_encoded = quote_plus(f"{query} when:2d")
                url = f"https://news.google.com/rss/search?q={q_encoded}&hl={hl}&gl={gl}&ceid={ceid}"
                source_label = f"Google Notícias ({query[:45]})"

                resp, err, attempts = await self._get_with_retry(
                    client,
                    url,
                    respect_robots=False,  # Feed RSS público oficial do Google News
                    accept_header="application/rss+xml,application/xml,text/xml;q=0.9,*/*;q=0.8",
                )
                now_brt = datetime.now(BRT)
                if resp is None:
                    self.audits.append(
                        SourceAudit(
                            source_name=source_label,
                            source_channel="google_news_rss",
                            url=url,
                            block_ids=[block_id],
                            status="timeout" if err == "timeout" else "error",
                            items_found=0,
                            error_message=err,
                            attempts=attempts,
                            checked_at=now_brt,
                        )
                    )
                    return

                parsed = feedparser.parse(resp.content)
                found = 0
                prefilter_start = self.window.start - timedelta(hours=12)

                for entry in parsed.entries[:15]:
                    raw_title = _clean_html_text(entry.get("title", ""))
                    raw_link = (entry.get("link") or "").strip()
                    if not raw_title or not raw_link:
                        continue

                    pub_dt = _parse_feed_entry_date(entry)
                    if pub_dt is not None and pub_dt < prefilter_start:
                        continue

                    # Extrai nome do veículo do campo source ou do sufixo " - Veículo"
                    source_obj = entry.get("source")
                    vehicle = ""
                    if isinstance(source_obj, dict):
                        vehicle = _clean_html_text(source_obj.get("title", ""))
                    title = raw_title
                    if " - " in raw_title:
                        parts = raw_title.rsplit(" - ", 1)
                        if not vehicle:
                            vehicle = parts[1].strip()
                        title = parts[0].strip()

                    decoded = decode_google_news_url_locally(raw_link)
                    if not decoded:
                        # Sem URL direta decodificável de forma legítima, não enviamos link opaco sem fonte
                        continue

                    candidates.append(
                        RawCandidate(
                            block_ids=[block_id],
                            title=title,
                            url=decoded,
                            source_name=vehicle or "Fonte via Google Notícias",
                            source_channel="google_news_rss",
                            is_primary_feed=False,
                            feed_published_at=pub_dt,
                            snippet=_clean_html_text(entry.get("summary", ""))[:300],
                            matched_query=query,
                        )
                    )
                    found += 1

                self.audits.append(
                    SourceAudit(
                        source_name=source_label,
                        source_channel="google_news_rss",
                        url=url,
                        block_ids=[block_id],
                        status="ok",
                        items_found=found,
                        attempts=attempts,
                        checked_at=now_brt,
                    )
                )

        await asyncio.gather(*(fetch_query(bid, qc) for bid, qc in tasks_spec))
        return candidates

    async def _collect_serpapi_news(self, client: httpx.AsyncClient) -> list[RawCandidate]:
        """Consulta complementar via SerpAPI (Google News) quando SERPAPI_API_KEY estiver configurada."""
        api_key = os.environ.get("SERPAPI_API_KEY", "").strip()
        if not api_key:
            return []

        candidates: list[RawCandidate] = []
        sem = asyncio.Semaphore(3)

        # Usa queries marcadas com serpapi=true ou até 2 queries principais por bloco
        queries_to_run: list[tuple[int, dict[str, str]]] = []
        for block in self.config["blocks"]:
            g_queries = block.get("google_news_queries", [])
            explicit_serp = [q for q in g_queries if q.get("serpapi")]
            selected_queries = explicit_serp if explicit_serp else g_queries[:2]
            for q_cfg in selected_queries:
                queries_to_run.append((block["id"], q_cfg))

        async def fetch_serp(block_id: int, q_cfg: dict[str, str]) -> None:
            async with sem:
                query = q_cfg["query"]
                hl = q_cfg.get("hl", "pt-br").lower().split("-")[0]
                gl = q_cfg.get("gl", "br").lower()
                source_label = f"SerpAPI Google News ({query[:40]})"
                params = {
                    "engine": "google_news",
                    "q": f"{query} when:2d",
                    "gl": gl,
                    "hl": hl,
                    "api_key": api_key,
                }
                now_brt = datetime.now(BRT)
                try:
                    resp = await client.get(
                        "https://serpapi.com/search.json",
                        params=params,
                        timeout=self.timeout,
                    )
                    if resp.status_code != 200:
                        self.audits.append(
                            SourceAudit(
                                source_name=source_label,
                                source_channel="serpapi",
                                url="https://serpapi.com/search.json",
                                block_ids=[block_id],
                                status="error",
                                items_found=0,
                                error_message=f"HTTP {resp.status_code}",
                                checked_at=now_brt,
                            )
                        )
                        return

                    data = resp.json()
                    news_results = data.get("news_results", [])
                    found = 0
                    for item in news_results[:12]:
                        # SerpAPI pode devolver notícias agrupadas em "stories" ou item direto
                        sub_items = item.get("stories") if isinstance(item.get("stories"), list) else [item]
                        for sub in sub_items[:3]:
                            link = (sub.get("link") or "").strip()
                            title = (sub.get("title") or "").strip()
                            if not link or not title or "news.google.com" in link:
                                continue
                            src_info = sub.get("source")
                            if isinstance(src_info, dict):
                                src_name = (src_info.get("name") or "").strip()
                            else:
                                src_name = str(src_info or "").strip()

                            iso_date = sub.get("iso_date") or sub.get("date")
                            pub_dt = None
                            if isinstance(iso_date, str):
                                pub_dt, _ = parse_datetime_string(iso_date, assume_brt_if_naive=False)

                            candidates.append(
                                RawCandidate(
                                    block_ids=[block_id],
                                    title=title,
                                    url=link,
                                    source_name=src_name or urlparse(link).netloc,
                                    source_channel="serpapi",
                                    is_primary_feed=False,
                                    feed_published_at=pub_dt,
                                    snippet=(sub.get("snippet") or "")[:400],
                                    matched_query=query,
                                )
                            )
                            found += 1

                    self.audits.append(
                        SourceAudit(
                            source_name=source_label,
                            source_channel="serpapi",
                            url="https://serpapi.com/search.json",
                            block_ids=[block_id],
                            status="ok",
                            items_found=found,
                            checked_at=now_brt,
                        )
                    )
                except Exception as exc:
                    self.audits.append(
                        SourceAudit(
                            source_name=source_label,
                            source_channel="serpapi",
                            url="https://serpapi.com/search.json",
                            block_ids=[block_id],
                            status="error",
                            items_found=0,
                            error_message=str(exc)[:200],
                            checked_at=now_brt,
                        )
                    )

        await asyncio.gather(*(fetch_serp(bid, qc) for bid, qc in queries_to_run))
        return candidates

    async def _collect_official_web_sources(self, client: httpx.AsyncClient) -> list[RawCandidate]:
        sources = self.config.get("official_web_sources", [])
        candidates: list[RawCandidate] = []
        sem = asyncio.Semaphore(4)

        async def fetch_page(src_cfg: dict[str, Any]) -> None:
            async with sem:
                name = src_cfg["name"]
                url = src_cfg["url"]
                blocks = src_cfg.get("blocks", [])
                selector = src_cfg.get("link_selector", "a[href]")
                resp, err, attempts = await self._get_with_retry(client, url, respect_robots=True)
                now_brt = datetime.now(BRT)
                if resp is None:
                    status = "blocked_robots" if err == "blocked_robots" else ("timeout" if err == "timeout" else "error")
                    self.audits.append(
                        SourceAudit(
                            source_name=name,
                            source_channel="official_web",
                            url=url,
                            block_ids=blocks,
                            status=status,
                            items_found=0,
                            error_message=err,
                            attempts=attempts,
                            checked_at=now_brt,
                        )
                    )
                    return

                soup = BeautifulSoup(resp.text, "lxml")
                seen_links: set[str] = set()
                found = 0
                for a in soup.select(selector):
                    href = (a.get("href") or "").strip()
                    if not href or href.startswith(("#", "javascript:", "mailto:")):
                        continue
                    full_url = urljoin(url, href)
                    if full_url.rstrip("/") == url.rstrip("/"):
                        continue
                    norm_u = normalize_url(full_url)
                    if norm_u in seen_links:
                        continue
                    title = _clean_html_text(a.get_text(" ", strip=True))
                    if len(title) < 20:
                        continue
                    seen_links.add(norm_u)
                    candidates.append(
                        RawCandidate(
                            block_ids=blocks,
                            title=title[:220],
                            url=full_url,
                            source_name=name,
                            source_channel="official_web",
                            is_primary_feed=False,
                            feed_published_at=None,
                        )
                    )
                    found += 1
                    if found >= 12:
                        break

                self.audits.append(
                    SourceAudit(
                        source_name=name,
                        source_channel="official_web",
                        url=url,
                        block_ids=blocks,
                        status="ok",
                        items_found=found,
                        attempts=attempts,
                        checked_at=now_brt,
                    )
                )

        await asyncio.gather(*(fetch_page(s) for s in sources))
        return candidates

    def _dedupe_raw_candidates(self, raw_list: list[RawCandidate]) -> list[RawCandidate]:
        """Agrupa candidatos duplicados pela URL normalizada, preservando blocos e preferência por feed primário."""
        by_url: dict[str, RawCandidate] = {}
        for c in raw_list:
            norm_u = normalize_url(c.url)
            if not norm_u:
                continue
            existing = by_url.get(norm_u)
            if existing is None:
                c.canonical_url = norm_u
                by_url[norm_u] = c
            else:
                merged_blocks = sorted(set(existing.block_ids) | set(c.block_ids))
                existing.block_ids = merged_blocks
                existing.feed_priority = min(existing.feed_priority, c.feed_priority)
                if c.is_primary_feed and not existing.is_primary_feed:
                    existing.is_primary_feed = True
                    existing.source_name = c.source_name
                    if c.feed_published_at:
                        existing.feed_published_at = c.feed_published_at
                if len(c.snippet) > len(existing.snippet):
                    existing.snippet = c.snippet
        return list(by_url.values())

    async def _verify_candidate(
        self,
        client: httpx.AsyncClient,
        sem: asyncio.Semaphore,
        cand: RawCandidate,
    ) -> VerifiedArticle | None:
        """Acessa a fonte original (respeitando robots.txt), valida data original 48h e extrai texto."""
        async with sem:
            resp, err, _ = await self._get_with_retry(client, cand.url, respect_robots=True)
            html_content = resp.text if resp is not None else None
            final_url = str(resp.url) if resp is not None else cand.url

            # Evita redirects para homepages genéricas ou páginas de login/paywall sem conteúdo
            if "news.google.com" in urlparse(final_url).netloc.lower():
                return None

            date_res = validate_article_publication_date(
                html=html_content,
                url=final_url,
                feed_published_at=cand.feed_published_at,
                is_primary_feed=cand.is_primary_feed,
                window=self.window,
            )
            if date_res is None:
                return None

            # Extração limpa do texto da matéria (incluindo tabelas de trechos/tarifas em promoções de viagem)
            extracted_text = ""
            canonical_title = cand.title
            if html_content:
                try:
                    extracted_text = trafilatura.extract(
                        html_content,
                        include_comments=False,
                        include_tables=True,
                        no_fallback=False,
                    ) or ""
                    meta = trafilatura.extract_metadata(html_content)
                    if meta and meta.title and len(meta.title.strip()) > 15:
                        canonical_title = meta.title.strip()
                except Exception:
                    pass

            if not extracted_text:
                extracted_text = cand.snippet

            # Reconfirma aderência temática aos blocos com o conteúdo completo
            full_blob = f"{canonical_title} {cand.snippet} {extracted_text[:5000]}"
            matched_blocks, matched_kws = self._match_blocks(
                full_blob,
                cand.block_ids,
                strict=False,
            )
            if not matched_blocks:
                matched_blocks = cand.block_ids

            norm_u = normalize_url(final_url)
            article_id = make_hash(f"{norm_u}|{normalize_title(canonical_title)}")

            return VerifiedArticle(
                article_id=article_id,
                block_ids=matched_blocks,
                title=canonical_title[:240],
                url=final_url,
                source_name=cand.source_name,
                source_channel=cand.source_channel,
                published_at=date_res.published_at,
                has_exact_time=date_res.has_exact_time,
                date_verification_method=date_res.method,
                excerpt=(cand.snippet or extracted_text[:400]).strip(),
                content=extracted_text[:6500].strip(),
                matched_keywords=matched_kws,
                image_url=cand.image_url,
            )

    async def collect(self) -> tuple[list[VerifiedArticle], list[SourceAudit], int]:
        """Executa a coleta multifonte completa e retorna artigos verificados na janela de 48h."""
        limits = httpx.Limits(max_connections=30, max_keepalive_connections=10)
        async with httpx.AsyncClient(limits=limits, http2=False) as client:
            rss_cands, gnews_cands, serp_cands, web_cands = await asyncio.gather(
                self._collect_direct_rss(client),
                self._collect_google_news_rss(client),
                self._collect_serpapi_news(client),
                self._collect_official_web_sources(client),
            )

            all_raw = rss_cands + serp_cands + gnews_cands + web_cands
            deduped = self._dedupe_raw_candidates(all_raw)
            logger.info(
                "Candidatos coletados: RSS=%d, SerpAPI=%d, GoogleNews=%d, WebOficial=%d -> Únicos=%d",
                len(rss_cands),
                len(serp_cands),
                len(gnews_cands),
                len(web_cands),
                len(deduped),
            )

            # Limita a um teto saudável por bloco antes de visitar páginas, garantindo prioridade a feeds prioritários e matches específicos
            per_block_count: dict[int, int] = {}
            prioritized: list[RawCandidate] = []
            channel_rank = {"official_web": 0, "direct_rss": 1, "serpapi": 2, "google_news_rss": 3}
            deduped.sort(
                key=lambda c: (
                    channel_rank.get(c.source_channel, 9),
                    0 if self._has_priority_match(f"{c.title} {c.snippet}", c.block_ids) else 1,
                    c.feed_priority,
                    -(c.feed_published_at.timestamp() if c.feed_published_at else 0),
                )
            )
            for c in deduped:
                cap = 50 if (c.feed_priority == 1 or self._has_priority_match(f"{c.title} {c.snippet}", c.block_ids)) else 40
                if any(per_block_count.get(bid, 0) < cap for bid in c.block_ids):
                    prioritized.append(c)
                    for bid in c.block_ids:
                        per_block_count[bid] = per_block_count.get(bid, 0) + 1

            sem = asyncio.Semaphore(self.max_concurrent)
            results = await asyncio.gather(
                *(self._verify_candidate(client, sem, c) for c in prioritized)
            )

        verified_by_id: dict[str, VerifiedArticle] = {}
        for art in results:
            if art is None:
                continue
            # Deduplica também por URL final pós-redirect
            key = normalize_url(art.url)
            if key not in verified_by_id:
                verified_by_id[key] = art
            else:
                verified_by_id[key].block_ids = sorted(
                    set(verified_by_id[key].block_ids) | set(art.block_ids)
                )

        verified_list = sorted(
            verified_by_id.values(),
            key=lambda a: a.published_at,
            reverse=True,
        )
        logger.info("Artigos verificados dentro da janela de 48h: %d", len(verified_list))
        return verified_list, self.audits, len(deduped)
