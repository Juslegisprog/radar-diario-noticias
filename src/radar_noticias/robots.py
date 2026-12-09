"""Verificador respeitoso de robots.txt e controle de cadência por domínio."""

from __future__ import annotations

import asyncio
import logging
import time
from urllib.parse import urlparse
from urllib.robotparser import RobotFileParser

import httpx

logger = logging.getLogger(__name__)


class RobotsPolicyManager:
    """Gerencia cache de robots.txt e rate limiting educado por domínio."""

    def __init__(self, user_agent: str, per_domain_delay: float = 1.0, timeout: float = 8.0):
        self.user_agent = user_agent
        self.per_domain_delay = per_domain_delay
        self.timeout = timeout
        self._parsers: dict[str, RobotFileParser | None] = {}
        self._domain_locks: dict[str, asyncio.Lock] = {}
        self._last_request_ts: dict[str, float] = {}
        self._fetch_locks: dict[str, asyncio.Lock] = {}

    def _origin_key(self, url: str) -> tuple[str, str]:
        parsed = urlparse(url)
        scheme = parsed.scheme or "https"
        netloc = parsed.netloc.lower()
        return f"{scheme}://{netloc}", netloc

    async def _load_robots(self, client: httpx.AsyncClient, origin: str) -> RobotFileParser | None:
        if origin in self._parsers:
            return self._parsers[origin]

        lock = self._fetch_locks.setdefault(origin, asyncio.Lock())
        async with lock:
            if origin in self._parsers:
                return self._parsers[origin]

            robots_url = f"{origin}/robots.txt"
            parser = RobotFileParser()
            parser.set_url(robots_url)
            try:
                resp = await client.get(
                    robots_url,
                    headers={"User-Agent": self.user_agent},
                    timeout=self.timeout,
                    follow_redirects=True,
                )
                if resp.status_code == 200 and resp.text:
                    # Evita tentar parsear páginas HTML de erro disfarçadas de 200
                    snippet = resp.text.lstrip()[:200].lower()
                    if "<html" in snippet or "<!doctype" in snippet:
                        self._parsers[origin] = None
                    else:
                        parser.parse(resp.text.splitlines())
                        self._parsers[origin] = parser
                elif resp.status_code in (401, 403):
                    # Se o próprio robots.txt negar acesso, respeita de forma conservadora
                    parser.parse(["User-agent: *", "Disallow: /"])
                    self._parsers[origin] = parser
                else:
                    # 404 ou sem robots.txt -> permitido com moderação
                    self._parsers[origin] = None
            except Exception as exc:
                logger.debug("Não foi possível ler robots.txt de %s: %s", origin, exc)
                self._parsers[origin] = None

            return self._parsers[origin]

    async def can_fetch(self, client: httpx.AsyncClient, url: str) -> bool:
        origin, _ = self._origin_key(url)
        parser = await self._load_robots(client, origin)
        if parser is None:
            return True
        try:
            return parser.can_fetch(self.user_agent, url) and parser.can_fetch("*", url)
        except Exception:
            return True

    async def wait_for_slot(self, client: httpx.AsyncClient, url: str) -> None:
        origin, netloc = self._origin_key(url)
        parser = await self._load_robots(client, origin)
        delay = self.per_domain_delay
        if parser is not None:
            try:
                crawl_delay = parser.crawl_delay(self.user_agent) or parser.crawl_delay("*")
                if crawl_delay is not None:
                    delay = max(delay, min(float(crawl_delay), 5.0))
            except Exception:
                pass

        lock = self._domain_locks.setdefault(netloc, asyncio.Lock())
        async with lock:
            last_ts = self._last_request_ts.get(netloc, 0.0)
            elapsed = time.monotonic() - last_ts
            if elapsed < delay:
                await asyncio.sleep(delay - elapsed)
            self._last_request_ts[netloc] = time.monotonic()
