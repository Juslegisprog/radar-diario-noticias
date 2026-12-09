"""Persistência em SQLite para deduplicação entre dias, histórico de execuções e falhas."""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import unicodedata
from datetime import datetime, timedelta
from pathlib import Path
from typing import Iterable
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

from .config_loader import BRT, PROJECT_ROOT
from .models import SourceAudit, VerifiedArticle


DEFAULT_DB_PATH = PROJECT_ROOT / "data" / "radar.db"
STAGING_DIR = PROJECT_ROOT / "data" / "staging"

TRACKING_PARAMS = {
    "utm_source",
    "utm_medium",
    "utm_campaign",
    "utm_term",
    "utm_content",
    "fbclid",
    "gclid",
    "ocid",
    "ref",
    "ref_src",
    "s",
    "mc_cid",
    "mc_eid",
}


def normalize_url(url: str) -> str:
    """Normaliza URL removendo parâmetros de rastreamento, fragmentos e barras finais."""
    try:
        parsed = urlparse(url.strip())
        scheme = (parsed.scheme or "https").lower()
        netloc = parsed.netloc.lower()
        if netloc.startswith("www."):
            netloc = netloc[4:]
        path = re.sub(r"/+$", "", parsed.path or "")
        query_pairs = [
            (k, v)
            for k, v in parse_qsl(parsed.query, keep_blank_values=False)
            if k.lower() not in TRACKING_PARAMS and not k.lower().startswith("utm_")
        ]
        query = urlencode(sorted(query_pairs))
        return urlunparse((scheme, netloc, path, "", query, ""))
    except Exception:
        return url.strip()


def normalize_title(title: str) -> str:
    """Normaliza título para comparação de duplicidade (sem acentos, pontuação ou caixa)."""
    text = unicodedata.normalize("NFKD", title or "").encode("ascii", "ignore").decode("ascii")
    text = text.lower()
    text = re.sub(r"[^a-z0-9\s]", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text


def make_hash(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:24]


class RadarStorage:
    """Gerencia SQLite (dedup entre dias, execuções, auditoria de fontes) e staging diário."""

    def __init__(self, db_path: Path | None = None):
        self.db_path = db_path or DEFAULT_DB_PATH
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        STAGING_DIR.mkdir(parents=True, exist_ok=True)
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS runs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    run_type TEXT NOT NULL,
                    report_date TEXT NOT NULL,
                    started_at TEXT NOT NULL,
                    finished_at TEXT,
                    status TEXT NOT NULL,
                    window_start TEXT NOT NULL,
                    window_end TEXT NOT NULL,
                    candidates_checked INTEGER DEFAULT 0,
                    verified_count INTEGER DEFAULT 0,
                    published_count INTEGER DEFAULT 0,
                    sources_ok INTEGER DEFAULT 0,
                    sources_failed INTEGER DEFAULT 0,
                    report_md_path TEXT,
                    report_pdf_path TEXT,
                    notes TEXT
                );

                CREATE TABLE IF NOT EXISTS published_articles (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    url_hash TEXT NOT NULL,
                    title_hash TEXT NOT NULL,
                    canonical_url TEXT NOT NULL,
                    normalized_title TEXT NOT NULL,
                    original_title TEXT NOT NULL,
                    source_name TEXT NOT NULL,
                    block_id INTEGER NOT NULL,
                    published_at TEXT NOT NULL,
                    reported_date TEXT NOT NULL,
                    recorded_at TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_pub_url_hash ON published_articles(url_hash);
                CREATE INDEX IF NOT EXISTS idx_pub_title_hash ON published_articles(title_hash);
                CREATE INDEX IF NOT EXISTS idx_pub_reported_date ON published_articles(reported_date);

                CREATE TABLE IF NOT EXISTS source_audits (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    run_id INTEGER NOT NULL,
                    source_name TEXT NOT NULL,
                    source_channel TEXT NOT NULL,
                    url TEXT NOT NULL,
                    block_ids TEXT NOT NULL,
                    status TEXT NOT NULL,
                    items_found INTEGER DEFAULT 0,
                    attempts INTEGER DEFAULT 1,
                    error_message TEXT,
                    checked_at TEXT NOT NULL,
                    FOREIGN KEY(run_id) REFERENCES runs(id)
                );
                """
            )

    def start_run(self, run_type: str, report_date: str, window_start: datetime, window_end: datetime) -> int:
        now = datetime.now(BRT).isoformat()
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO runs (run_type, report_date, started_at, status, window_start, window_end)
                VALUES (?, ?, ?, 'running', ?, ?)
                """,
                (run_type, report_date, now, window_start.isoformat(), window_end.isoformat()),
            )
            return int(cur.lastrowid)

    def finish_run(
        self,
        run_id: int,
        status: str,
        *,
        candidates_checked: int = 0,
        verified_count: int = 0,
        published_count: int = 0,
        sources_ok: int = 0,
        sources_failed: int = 0,
        report_md_path: str | None = None,
        report_pdf_path: str | None = None,
        notes: str | None = None,
    ) -> None:
        now = datetime.now(BRT).isoformat()
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE runs
                SET finished_at = ?, status = ?, candidates_checked = ?, verified_count = ?,
                    published_count = ?, sources_ok = ?, sources_failed = ?,
                    report_md_path = ?, report_pdf_path = ?, notes = ?
                WHERE id = ?
                """,
                (
                    now,
                    status,
                    candidates_checked,
                    verified_count,
                    published_count,
                    sources_ok,
                    sources_failed,
                    report_md_path,
                    report_pdf_path,
                    notes,
                    run_id,
                ),
            )

    def save_source_audits(self, run_id: int, audits: Iterable[SourceAudit]) -> None:
        rows = [
            (
                run_id,
                a.source_name,
                a.source_channel,
                a.url,
                json.dumps(a.block_ids),
                a.status,
                a.items_found,
                a.attempts,
                a.error_message,
                a.checked_at.isoformat(),
            )
            for a in audits
        ]
        with self._connect() as conn:
            conn.executemany(
                """
                INSERT INTO source_audits
                (run_id, source_name, source_channel, url, block_ids, status, items_found, attempts, error_message, checked_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                rows,
            )

    def get_recently_published_keys(self, exclude_report_date: str, lookback_days: int = 7) -> tuple[set[str], set[str], list[str]]:
        """Retorna hashes de URLs, hashes de títulos e títulos normalizados já reportados em dias anteriores."""
        cutoff = (datetime.now(BRT) - timedelta(days=lookback_days)).isoformat()
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT url_hash, title_hash, normalized_title
                FROM published_articles
                WHERE recorded_at >= ? AND reported_date != ?
                """,
                (cutoff, exclude_report_date),
            ).fetchall()
        url_hashes = {r["url_hash"] for r in rows}
        title_hashes = {r["title_hash"] for r in rows}
        norm_titles = [r["normalized_title"] for r in rows]
        return url_hashes, title_hashes, norm_titles

    def record_published_articles(
        self,
        report_date: str,
        articles: list[tuple[int, str, str, str, str]],  # (block_id, title, url, source_name, published_at_str)
    ) -> None:
        """Grava notícias entregues no relatório do dia para evitar repetição em dias consecutivos."""
        now = datetime.now(BRT).isoformat()
        with self._connect() as conn:
            # Permite re-geração idempotente no mesmo dia sem duplicar registros daquele dia
            conn.execute("DELETE FROM published_articles WHERE reported_date = ?", (report_date,))
            rows = []
            for block_id, title, url, source_name, pub_str in articles:
                norm_u = normalize_url(url)
                norm_t = normalize_title(title)
                rows.append(
                    (
                        make_hash(norm_u),
                        make_hash(norm_t),
                        norm_u,
                        norm_t,
                        title,
                        source_name,
                        block_id,
                        pub_str,
                        report_date,
                        now,
                    )
                )
            conn.executemany(
                """
                INSERT INTO published_articles
                (url_hash, title_hash, canonical_url, normalized_title, original_title, source_name, block_id, published_at, reported_date, recorded_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                rows,
            )

    def staging_path(self, iso_date: str) -> Path:
        return STAGING_DIR / f"staging_{iso_date}.json"

    def save_staging(
        self,
        iso_date: str,
        *,
        window_start: datetime,
        window_end: datetime,
        candidates_checked: int,
        articles: list[VerifiedArticle],
        audits: list[SourceAudit],
    ) -> Path:
        path = self.staging_path(iso_date)
        payload = {
            "iso_date": iso_date,
            "collected_at": datetime.now(BRT).isoformat(),
            "window_start": window_start.isoformat(),
            "window_end": window_end.isoformat(),
            "candidates_checked": candidates_checked,
            "articles": [a.model_dump(mode="json") for a in articles],
            "audits": [a.model_dump(mode="json") for a in audits],
        }
        path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        return path

    def load_staging(self, iso_date: str) -> dict | None:
        path = self.staging_path(iso_date)
        if not path.exists():
            return None
        data = json.loads(path.read_text(encoding="utf-8"))
        data["articles"] = [VerifiedArticle.model_validate(a) for a in data.get("articles", [])]
        data["audits"] = [SourceAudit.model_validate(a) for a in data.get("audits", [])]
        return data

    def get_last_run(self, run_type: str | None = None) -> dict | None:
        with self._connect() as conn:
            if run_type:
                row = conn.execute(
                    "SELECT * FROM runs WHERE run_type = ? ORDER BY id DESC LIMIT 1", (run_type,)
                ).fetchone()
            else:
                row = conn.execute("SELECT * FROM runs ORDER BY id DESC LIMIT 1").fetchone()
        return dict(row) if row else None
