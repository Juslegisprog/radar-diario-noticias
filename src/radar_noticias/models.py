"""Modelos de dados do Radar Diário de Notícias."""

from __future__ import annotations

from datetime import datetime
from typing import Literal, Optional

from pydantic import BaseModel, Field


RelevanceLevel = Literal["Alta", "Média", "Baixa"]


class RawCandidate(BaseModel):
    """Candidato bruto retornado por uma fonte antes da validação da página."""

    block_ids: list[int] = Field(default_factory=list)
    title: str
    url: str
    canonical_url: Optional[str] = None
    source_name: str
    source_channel: str  # google_news_rss, direct_rss, official_web, serpapi
    is_primary_feed: bool = False
    feed_priority: int = 2
    feed_published_at: Optional[datetime] = None
    snippet: str = ""
    matched_query: str = ""
    image_url: Optional[str] = None


class VerifiedArticle(BaseModel):
    """Notícia verificada com data original de publicação dentro da janela de 48h."""

    article_id: str
    block_ids: list[int]
    title: str
    url: str
    source_name: str
    source_channel: str
    published_at: datetime
    has_exact_time: bool = True
    date_verification_method: str  # jsonld_datePublished, meta_article_published, html_time, primary_rss_verified
    excerpt: str = ""
    content: str = ""
    matched_keywords: list[str] = Field(default_factory=list)
    image_url: Optional[str] = None


class SourceAudit(BaseModel):
    """Registro de auditoria de cada fonte consultada em uma execução."""

    source_name: str
    source_channel: str
    url: str
    block_ids: list[int] = Field(default_factory=list)
    status: Literal["ok", "error", "blocked_robots", "timeout", "skipped"]
    items_found: int = 0
    error_message: Optional[str] = None
    attempts: int = 1
    checked_at: datetime


class CuratedNewsItem(BaseModel):
    """Item editorial final incluído em um bloco do relatório."""

    article_id: str = Field(description="ID exato do artigo verificado de origem.")
    title: str = Field(description="Título claro e fiel à notícia original em português.")
    published_at_str: str = Field(description="DD/MM/AAAA, HH:MM ou DD/MM/AAAA conforme verificado.")
    source_name: str = Field(description="Nome do veículo ou instituição original.")
    summary: str = Field(description="Síntese original de 3 a 6 linhas explicando o fato, envolvidos e relevância.")
    relevance: RelevanceLevel = Field(description="Alta, Média ou Baixa.")
    url: str = Field(description="URL direta exata da notícia original.")
    secondary_url: Optional[str] = Field(
        default=None,
        description="URL secundária opcional quando vários veículos cobriram o mesmo fato.",
    )
    secondary_source: Optional[str] = Field(
        default=None,
        description="Nome da fonte secundária opcional.",
    )
    image_url: Optional[str] = Field(
        default=None,
        description="URL da imagem de capa da notícia, quando disponível.",
    )


class HighlightItem(BaseModel):
    """Um dos 5 destaques do dia."""

    block_code: str
    title: str
    source_name: str
    url: str
    why_it_matters: str = Field(description="Explicação breve de por que merece atenção.")
    image_url: Optional[str] = None


class OpportunityItem(BaseModel):
    """Oportunidade ou alerta concreto identificado nas notícias."""

    category: str = Field(
        description="Categoria: Concurso/Edital, Curso/Mestrado/Evento, Ferramenta de IA, Mercado Financeiro, Viagem/Rota Aérea."
    )
    title: str
    details: str
    source_name: str
    url: str
    image_url: Optional[str] = None


class CuratedBlock(BaseModel):
    """Bloco temático curado para o relatório diário."""

    block_id: int
    code: str
    title: str
    items: list[CuratedNewsItem] = Field(default_factory=list)
    coverage_warning: Optional[str] = None


class DailyReportData(BaseModel):
    """Estrutura consolidada do relatório diário das 19h15."""

    report_date: str  # DD/MM/AAAA
    generation_time_str: str = "19h15"
    window_start_str: str  # DD/MM/AAAA às HH:MM
    window_end_str: str  # DD/MM/AAAA às HH:MM
    window_start_iso: str
    window_end_iso: str
    blocks: list[CuratedBlock]
    highlights: list[HighlightItem] = Field(default_factory=list)
    opportunities: list[OpportunityItem] = Field(default_factory=list)
    sources_consulted: int = 0
    sources_failed: int = 0
    failed_source_names: list[str] = Field(default_factory=list)
    total_candidates_checked: int = 0
    total_verified_48h: int = 0
    total_excluded_prior_days: int = 0
    llm_model_used: Optional[str] = None
