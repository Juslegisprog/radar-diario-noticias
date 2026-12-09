"""Curadoria editorial, deduplicação inter-dias e consolidação via Gemini Interactions API."""

from __future__ import annotations

import json
import logging
import os
import re
import time
import unicodedata
from difflib import SequenceMatcher
from typing import Any, Literal, Optional

from google import genai
from pydantic import BaseModel, Field

from .config_loader import BRT, TimeWindow
from .models import (
    CuratedBlock,
    CuratedNewsItem,
    DailyReportData,
    HighlightItem,
    OpportunityItem,
    SourceAudit,
    VerifiedArticle,
)
from .storage import RadarStorage, make_hash, normalize_title, normalize_url

logger = logging.getLogger(__name__)


# ---- Schemas Pydantic para Structured Output da Interactions API ----

class _LLMBlockItem(BaseModel):
    article_id: str = Field(description="ID exato do artigo principal verificado.")
    secondary_article_id: Optional[str] = Field(
        default=None,
        description="ID exato de um segundo artigo verificado caso vários veículos tenham coberto o mesmo fato.",
    )
    title_pt: str = Field(
        description="Título objetivo e fiel em português (se o original estiver em inglês, traduza fielmente sem sensacionalismo)."
    )
    summary: str = Field(
        description="Síntese original em português do Brasil com 3 a 6 linhas (aprox. 280 a 600 caracteres), explicando o que aconteceu, os envolvidos e por que é relevante. Baseie-se APENAS no conteúdo fornecido; não invente dados."
    )
    relevance: Literal["Alta", "Média", "Baixa"] = Field(
        description="Nível de relevância editorial conforme os critérios do bloco."
    )


class _LLMBlockResponse(BaseModel):
    selected_items: list[_LLMBlockItem] = Field(
        default_factory=list,
        description="Lista consolidada e deduplicada de notícias realmente relevantes para o bloco, ordenadas de Alta para Baixa relevância.",
    )


class _LLMHighlight(BaseModel):
    article_id: str = Field(description="ID exato de um dos artigos selecionados no relatório.")
    why_it_matters: str = Field(description="Explicação objetiva (2 a 3 frases) de por que merece atenção hoje.")


class _LLMOpportunity(BaseModel):
    article_id: str = Field(description="ID exato do artigo verificado que origina a oportunidade ou alerta.")
    category: Literal[
        "Concurso / Edital",
        "Curso / Mestrado / Evento",
        "Ferramenta de IA",
        "Mercado Financeiro",
        "Viagem / Rota Aérea",
        "Alerta Institucional / Legislativo",
    ]
    title: str = Field(description="Título curto da oportunidade ou alerta concreto.")
    details: str = Field(
        description="Resumo objetivo (1 a 3 frases) da oportunidade concreta. Para mercado financeiro, apenas reporte a análise/recomendação publicada sem dar aconselhamento financeiro."
    )


class _LLMSynthesisResponse(BaseModel):
    highlights: list[_LLMHighlight] = Field(
        default_factory=list,
        description="Exatamente até 5 notícias mais relevantes entre todos os blocos.",
    )
    opportunities: list[_LLMOpportunity] = Field(
        default_factory=list,
        description="Oportunidades e alertas concretos identificados exclusivamente nos artigos fornecidos.",
    )


def _format_pub_date(article: VerifiedArticle) -> str:
    dt = article.published_at.astimezone(BRT)
    if article.has_exact_time:
        return dt.strftime("%d/%m/%Y, %H:%M")
    return dt.strftime("%d/%m/%Y")


def _title_similarity(t1: str, t2: str) -> float:
    return SequenceMatcher(None, t1, t2).ratio()


def filter_previously_published(
    articles: list[VerifiedArticle],
    storage: RadarStorage,
    report_date_str: str,
) -> tuple[list[VerifiedArticle], int]:
    """Remove notícias já entregues nos relatórios dos últimos 7 dias (evita duplicidade entre dias)."""
    prev_urls, prev_title_hashes, prev_norm_titles = storage.get_recently_published_keys(
        exclude_report_date=report_date_str,
        lookback_days=7,
    )
    kept: list[VerifiedArticle] = []
    excluded = 0
    for art in articles:
        u_hash = make_hash(normalize_url(art.url))
        norm_t = normalize_title(art.title)
        t_hash = make_hash(norm_t)
        if u_hash in prev_urls or t_hash in prev_title_hashes:
            excluded += 1
            continue
        if any(_title_similarity(norm_t, old_t) >= 0.82 for old_t in prev_norm_titles):
            excluded += 1
            continue
        kept.append(art)
    return kept, excluded


def _dedupe_similar_in_block(articles: list[VerifiedArticle]) -> list[VerifiedArticle]:
    """Pré-deduplicação leve dentro do bloco por similaridade alta de título."""
    selected: list[VerifiedArticle] = []
    seen_norm: list[str] = []
    for art in articles:
        nt = normalize_title(art.title)
        if any(_title_similarity(nt, s) >= 0.80 for s in seen_norm):
            continue
        selected.append(art)
        seen_norm.append(nt)
    return selected


def _deterministic_summary(article: VerifiedArticle) -> str:
    """Fallback seguro caso a API do Gemini não esteja disponível: gera síntese limpa sem inventar nada."""
    raw = (article.content or article.excerpt or "").strip()
    raw = re.sub(r"\s+", " ", raw)
    if not raw:
        return (
            f"Notícia publicada por {article.source_name} sobre {article.title}. "
            "Consulte o link direto da fonte original para leitura integral do comunicado ou reportagem."
        )
    # Pega 2 a 4 sentenças iniciais (aprox. 320-480 caracteres) sem copiar a matéria inteira
    sentences = re.split(r"(?<=[.!?])\s+", raw)
    buf = []
    total = 0
    for s in sentences:
        if len(s) < 25:
            continue
        buf.append(s)
        total += len(s)
        if total >= 320 or len(buf) >= 3:
            break
    summary = " ".join(buf).strip()
    if len(summary) > 540:
        summary = summary[:537].rsplit(" ", 1)[0] + "..."
    return summary or raw[:400]


def _strip_accents_lower(text: str) -> str:
    return unicodedata.normalize("NFKD", text or "").encode("ascii", "ignore").decode("ascii").lower()


def _has_block_priority_signal(article: VerifiedArticle, block_cfg: dict[str, Any]) -> bool:
    """Verifica se o artigo contém termos prioritários definidos no bloco (ex.: Confins/CNF, BH, carro/MG)."""
    pkws = [_strip_accents_lower(k) for k in block_cfg.get("priority_keywords", []) if k]
    if not pkws:
        return False
    blob = _strip_accents_lower(f"{article.title} {article.excerpt} {article.content}")
    return any(pk in blob for pk in pkws)


def _build_llm_body_excerpt(article: VerifiedArticle, block_cfg: dict[str, Any]) -> str:
    """Monta excerto factual preservando o início da matéria + trechos literais onde termos prioritários ocorrem."""
    content = (article.content or "").strip()
    if not content:
        return (article.excerpt or "")[:600]
    if len(content) <= 1500:
        return content

    lead = content[:1300]
    pkws = [_strip_accents_lower(k) for k in block_cfg.get("priority_keywords", []) if k]
    if not pkws:
        return content[:1500]

    tail_norm = _strip_accents_lower(content)
    extra_windows: list[tuple[int, int]] = []
    for pk in pkws:
        pos = tail_norm.find(pk, 1250)
        if pos == -1:
            continue
        start = max(1250, pos - 120)
        end = min(len(content), pos + 240)
        if any(not (end < s or start > e) for s, e in extra_windows):
            continue
        extra_windows.append((start, end))
        if len(extra_windows) >= 2:
            break

    if not extra_windows:
        return content[:1500]

    snippets = [content[s:e].strip() for s, e in sorted(extra_windows)]
    return lead + "\n[... trechos adicionais da matéria ...]\n" + "\n...\n".join(snippets)


def _deterministic_relevance(article: VerifiedArticle, block_cfg: dict[str, Any]) -> Literal["Alta", "Média", "Baixa"]:
    blob = f"{article.title} {article.excerpt} {article.content[:2500]}".lower()
    high_signals = [
        "pmmg",
        "mpmg",
        "ministério público",
        "nova lei",
        "sancionada",
        "aprovada",
        "edital",
        "concurso",
        "mestrado",
        "anthropic",
        "claude",
        "gemini",
        "perplexity",
        "notebooklm",
        "cxse3",
        "carteira recomendada",
        "ações recomendadas",
        "fundos imobiliários",
        "qatar airways",
        "tailândia",
        "vietnã",
        "nova rota",
        "confins",
        "cnf",
        "saindo de belo horizonte",
        "saindo de bh",
        "aluguel de carro",
        "viagem de carro",
        "hotel fazenda",
        "tauá",
        "dores do indaiá",
        "fórum brasileiro de segurança",
    ]
    if any(sig in blob for sig in high_signals):
        return "Alta"
    if len(article.matched_keywords) >= 2:
        return "Média"
    return "Baixa"


class EditorialCurator:
    """Curadoria com Gemini Interactions API (com circuit breaker por modelo) + validação anti-alucinação."""

    def __init__(self, config: dict[str, Any]):
        self.config = config
        llm_cfg = config.get("llm", {})
        self.model_order: list[str] = []
        for key, default in (
            ("primary_model", "gemini-3.5-flash-lite"),
            ("fallback_model", "gemini-4-argon"),
            ("tertiary_model", "gemini-4-hydrogen"),
        ):
            m = llm_cfg.get(key, default)
            if m and m not in self.model_order:
                self.model_order.append(m)
        self.max_for_llm = int(llm_cfg.get("max_articles_per_block_for_llm", 20))
        self.max_output_per_block = int(llm_cfg.get("max_output_articles_per_block", 10))
        self.inter_call_delay = float(llm_cfg.get("inter_call_delay_seconds", 1.5))
        self.api_key = os.environ.get("GEMINI_API_KEY", "").strip()
        self.client = genai.Client(api_key=self.api_key) if self.api_key else None
        self.model_used: str | None = None
        self._degraded_models: set[str] = set()
        self._last_call_ts: float = 0.0

    def _call_structured_llm(self, prompt: str, system_instruction: str, schema_cls: type[BaseModel]) -> Any | None:
        if self.client is None:
            return None

        # Prioriza modelos saudáveis primeiro; degradados ficam por último
        healthy = [m for m in self.model_order if m not in self._degraded_models]
        degraded = [m for m in self.model_order if m in self._degraded_models]
        models_to_try = healthy + degraded

        for model_name in models_to_try:
            elapsed = time.monotonic() - self._last_call_ts
            if self._last_call_ts > 0 and elapsed < self.inter_call_delay:
                time.sleep(self.inter_call_delay - elapsed)
            self._last_call_ts = time.monotonic()

            try:
                interaction = self.client.interactions.create(
                    model=model_name,
                    input=prompt,
                    system_instruction=system_instruction,
                    response_format={
                        "type": "text",
                        "mime_type": "application/json",
                        "schema": schema_cls.model_json_schema(),
                    },
                    store=False,
                )
                text = interaction.output_text
                if text:
                    self.model_used = model_name
                    self._degraded_models.discard(model_name)
                    return schema_cls.model_validate_json(text)
            except Exception as exc:
                err_str = str(exc)
                logger.warning("Falha na curadoria Gemini (%s): %s", model_name, err_str[:220])
                if any(code in err_str for code in ("503", "429", "service_unavailable", "RESOURCE_EXHAUSTED")):
                    self._degraded_models.add(model_name)
        return None

    def _curate_block(
        self,
        block_cfg: dict[str, Any],
        candidates: list[VerifiedArticle],
        coverage_warning: str | None,
    ) -> CuratedBlock:
        block_id = block_cfg["id"]
        code = block_cfg["code"]
        title = block_cfg["title"]

        if not candidates:
            return CuratedBlock(
                block_id=block_id,
                code=code,
                title=title,
                items=[],
                coverage_warning=coverage_warning,
            )

        # Prioriza candidatos aderentes às palavras-chave prioritárias do bloco antes de cortar para o LLM
        ordered_candidates = sorted(
            candidates,
            key=lambda a: (
                0 if _has_block_priority_signal(a, block_cfg) else 1,
                -a.published_at.timestamp(),
            ),
        )
        trimmed = ordered_candidates[: self.max_for_llm]
        by_id = {a.article_id: a for a in trimmed}

        # Prepara payload compacto e estritamente factual para o curador Gemini
        articles_payload = [
            {
                "article_id": a.article_id,
                "title": a.title,
                "source_name": a.source_name,
                "published_at": _format_pub_date(a),
                "url": a.url,
                "excerpt_and_body": _build_llm_body_excerpt(a, block_cfg),
            }
            for a in trimmed
        ]

        block_extra_guidance = ""
        if block_id == 8:
            block_extra_guidance = (
                "CRITÉRIO ESPECÍFICO DO BLOCO 8: Selecione com prioridade promoções de viagens, pacotes e passagens aéreas "
                "com embarque/saída em Confins (CNF) ou Belo Horizonte (inclusive campanhas promocionais de companhias aéreas "
                "quando houver trechos saindo de BH/CNF mencionados na matéria), além de promoções de hospedagem (resorts, "
                "pousadas, hotéis-fazenda), aluguel de veículos e viagens/roteiros para deslocamento de carro a partir de "
                "Belo Horizonte/MG. Também selecione notícias relevantes sobre novas rotas aéreas, Qatar Airways, Tailândia, "
                "Vietnã e dicas para viajar sozinho. Quando a matéria trouxer tarifas ou detalhes específicos de Belo Horizonte/CNF "
                "ou acesso rodoviário a partir de BH/MG, destaque esses dados objetivos no resumo (sem jamais inventar valores ou trechos).\n\n"
            )

        system_instruction = (
            "Você é um editor-chefe de inteligência de notícias em português do Brasil (pt-BR). "
            "Sua missão é analisar APENAS os artigos verificados fornecidos, eliminar duplicatas sobre o mesmo fato "
            "(consolidando na fonte mais primária/confiável e usando secondary_article_id apenas se houver um segundo veículo complementar), "
            "descartar ruído irrelevante para o bloco, classificar a relevância (Alta, Média ou Baixa) e redigir resumos originais "
            "objetivos de 3 a 6 linhas em pt-BR. "
            "REGRAS INVIOLÁVEIS: "
            "1) Nunca invente fatos, números, datas, nomes ou links. "
            "2) Referencie APENAS article_id que existam na lista fornecida. "
            "3) Não copie integralmente o texto; produza síntese original explicando o que aconteceu, os envolvidos e por que importa. "
            "4) Para finanças/investimentos, apenas reporte as análises e recomendações publicadas pelas fontes, sem dar aconselhamento financeiro."
        )

        prompt = (
            f"BLOCO TEMÁTICO: {code} - {title}\n"
            f"FOCO PRIORITÁRIO: {block_cfg.get('priority_focus', '')}\n"
            f"ALERTAS MONITORADOS: {', '.join(block_cfg.get('pdf_alerts', []))}\n"
            f"LIMITE MÁXIMO DE ITENS CONSOLIDADOS: {self.max_output_per_block}\n\n"
            f"{block_extra_guidance}"
            "Analise os artigos verificados (todos já confirmados na janela de 48 horas) abaixo. "
            f"Busque selecionar o máximo de notícias relevantes e distintas possível (idealmente entre 10 e {self.max_output_per_block} itens por bloco quando houver volume suficiente nos artigos verificados, incluindo notícias de relevância Alta, Média e Baixa que sejam úteis para o tema). "
            "Descarte apenas duplicatas sobre o mesmo fato ou ruído sem relação com este bloco.\n\n"
            f"ARTIGOS VERIFICADOS:\n{json.dumps(articles_payload, ensure_ascii=False, indent=2)}"
        )

        llm_res: _LLMBlockResponse | None = self._call_structured_llm(
            prompt=prompt,
            system_instruction=system_instruction,
            schema_cls=_LLMBlockResponse,
        )

        curated_items: list[CuratedNewsItem] = []
        used_ids: set[str] = set()

        if llm_res is not None:
            for item in llm_res.selected_items:
                src_art = by_id.get(item.article_id)
                if src_art is None or src_art.article_id in used_ids:
                    continue
                used_ids.add(src_art.article_id)

                sec_url = None
                sec_src = None
                if item.secondary_article_id and item.secondary_article_id != item.article_id:
                    sec_art = by_id.get(item.secondary_article_id)
                    if sec_art is not None and sec_art.article_id not in used_ids:
                        sec_url = sec_art.url
                        sec_src = sec_art.source_name
                        used_ids.add(sec_art.article_id)

                # Anti-alucinação: URL, data de publicação e fonte vêm SEMPRE do artigo verificado!
                curated_items.append(
                    CuratedNewsItem(
                        article_id=src_art.article_id,
                        title=item.title_pt.strip() or src_art.title,
                        published_at_str=_format_pub_date(src_art),
                        source_name=src_art.source_name,
                        summary=re.sub(r"\s+", " ", item.summary).strip(),
                        relevance=item.relevance,
                        url=src_art.url,
                        secondary_url=sec_url,
                        secondary_source=sec_src,
                    )
                )
        else:
            # Fallback determinístico seguro (nunca inventa dados)
            deduped = _dedupe_similar_in_block(trimmed)[: self.max_output_per_block]
            for art in deduped:
                curated_items.append(
                    CuratedNewsItem(
                        article_id=art.article_id,
                        title=art.title,
                        published_at_str=_format_pub_date(art),
                        source_name=art.source_name,
                        summary=_deterministic_summary(art),
                        relevance=_deterministic_relevance(art, block_cfg),
                        url=art.url,
                    )
                )

        # Garante ordenação estrita: Alta -> Média -> Baixa (preservando ordem de recência dentro do nível)
        rank_map = {"Alta": 0, "Média": 1, "Baixa": 2}
        curated_items.sort(
            key=lambda it: (
                rank_map.get(it.relevance, 3),
                -(by_id[it.article_id].published_at.timestamp() if it.article_id in by_id else 0),
            )
        )

        return CuratedBlock(
            block_id=block_id,
            code=code,
            title=title,
            items=curated_items[: self.max_output_per_block],
            coverage_warning=coverage_warning,
        )

    def _curate_highlights_and_opportunities(
        self,
        blocks: list[CuratedBlock],
    ) -> tuple[list[HighlightItem], list[OpportunityItem]]:
        all_items: list[tuple[str, CuratedNewsItem]] = []
        by_id: dict[str, tuple[str, CuratedNewsItem]] = {}
        for b in blocks:
            for it in b.items:
                if it.article_id not in by_id:
                    all_items.append((b.code, it))
                    by_id[it.article_id] = (b.code, it)

        if not all_items:
            return [], []

        payload = [
            {
                "article_id": it.article_id,
                "block": code,
                "title": it.title,
                "relevance": it.relevance,
                "source_name": it.source_name,
                "published_at": it.published_at_str,
                "summary": it.summary,
            }
            for code, it in all_items
        ]

        system_instruction = (
            "Você é um editor executivo de inteligência de notícias em pt-BR. "
            "A partir EXCLUSIVAMENTE das notícias já curadas nos 9 blocos abaixo, produza: "
            "1) DESTAQUES DO DIA: exatamente 5 notícias (ou todas, se houver menos de 5) mais impactantes do dia, "
            "explicando brevemente por que merecem atenção prioritária. "
            "2) OPORTUNIDADES E ALERTAS: identifique oportunidades concretas (inscrições de cursos/congressos/mestrados, "
            "editais de concursos públicos, novas ferramentas de IA para testar, análises/recomendações de investimentos publicadas pelas fontes, "
            "promoções de passagens/viagens saindo de Confins (CNF)/BH, promoções de hospedagem/aluguel de carro/roteiros de carro a partir de Belo Horizonte/MG "
            "ou novas rotas aéreas relevantes). "
            "Nunca transforme recomendações financeiras em aconselhamento pessoal; apenas reporte o que foi publicado. "
            "Use EXCLUSIVAMENTE article_id presentes na lista fornecida."
        )

        prompt = (
            "Selecione os 5 DESTAQUES DO DIA e as OPORTUNIDADES E ALERTAS concretos a partir destas notícias:\n\n"
            f"{json.dumps(payload, ensure_ascii=False, indent=2)}"
        )

        llm_res: _LLMSynthesisResponse | None = self._call_structured_llm(
            prompt=prompt,
            system_instruction=system_instruction,
            schema_cls=_LLMSynthesisResponse,
        )

        highlights: list[HighlightItem] = []
        opportunities: list[OpportunityItem] = []

        if llm_res is not None:
            seen_h: set[str] = set()
            for h in llm_res.highlights:
                pair = by_id.get(h.article_id)
                if pair is None or h.article_id in seen_h:
                    continue
                seen_h.add(h.article_id)
                b_code, item = pair
                highlights.append(
                    HighlightItem(
                        block_code=b_code,
                        title=item.title,
                        source_name=item.source_name,
                        url=item.url,
                        why_it_matters=re.sub(r"\s+", " ", h.why_it_matters).strip(),
                    )
                )
                if len(highlights) >= 5:
                    break

            for op in llm_res.opportunities[:8]:
                pair = by_id.get(op.article_id)
                if pair is None:
                    continue
                _, item = pair
                opportunities.append(
                    OpportunityItem(
                        category=op.category,
                        title=op.title.strip(),
                        details=re.sub(r"\s+", " ", op.details).strip(),
                        source_name=item.source_name,
                        url=item.url,
                    )
                )

        # Completa até 5 destaques de forma determinística caso o LLM tenha retornado menos ou falhado
        if len(highlights) < min(5, len(all_items)):
            existing_urls = {h.url for h in highlights}
            rank_map = {"Alta": 0, "Média": 1, "Baixa": 2}
            sorted_all = sorted(all_items, key=lambda x: rank_map.get(x[1].relevance, 3))
            for b_code, item in sorted_all:
                if item.url in existing_urls:
                    continue
                highlights.append(
                    HighlightItem(
                        block_code=b_code,
                        title=item.title,
                        source_name=item.source_name,
                        url=item.url,
                        why_it_matters=item.summary[:240],
                    )
                )
                existing_urls.add(item.url)
                if len(highlights) >= 5:
                    break

        return highlights, opportunities

    def build_report(
        self,
        *,
        window: TimeWindow,
        verified_articles: list[VerifiedArticle],
        audits: list[SourceAudit],
        candidates_checked: int,
        storage: RadarStorage,
    ) -> DailyReportData:
        """Executa deduplicação inter-dias, curadoria dos 9 blocos e consolidação executiva."""
        fresh_articles, excluded_prior = filter_previously_published(
            verified_articles,
            storage=storage,
            report_date_str=window.report_date_str,
        )

        # Mapeia falhas por bloco para informar honestamente quando a cobertura foi prejudicada
        audits_by_block: dict[int, list[SourceAudit]] = {b["id"]: [] for b in self.config["blocks"]}
        for a in audits:
            for bid in a.block_ids:
                if bid in audits_by_block:
                    audits_by_block[bid].append(a)

        # Distribui artigos por bloco (se um artigo casou com vários blocos, entra preferencialmente no primeiro mais específico)
        articles_by_block: dict[int, list[VerifiedArticle]] = {b["id"]: [] for b in self.config["blocks"]}
        for art in fresh_articles:
            if not art.block_ids:
                continue
            primary_bid = art.block_ids[0]
            articles_by_block[primary_bid].append(art)

        curated_blocks: list[CuratedBlock] = []
        for block_cfg in self.config["blocks"]:
            bid = block_cfg["id"]
            b_audits = audits_by_block.get(bid, [])
            b_failed = [a for a in b_audits if a.status in ("error", "timeout")]
            b_total = len(b_audits)
            warning = None
            if b_failed and b_total > 0 and (len(b_failed) >= 3 or len(b_failed) / b_total >= 0.35):
                failed_names = ", ".join(sorted({a.source_name for a in b_failed})[:5])
                warning = (
                    f"Atenção técnica: {len(b_failed)} de {b_total} fontes consultadas para este bloco "
                    f"apresentaram indisponibilidade temporária ({failed_names}), o que pode ter reduzido parcialmente a cobertura."
                )

            block_res = self._curate_block(
                block_cfg=block_cfg,
                candidates=articles_by_block.get(bid, []),
                coverage_warning=warning,
            )
            curated_blocks.append(block_res)

        highlights, opportunities = self._curate_highlights_and_opportunities(curated_blocks)

        failed_sources = [a for a in audits if a.status in ("error", "timeout")]
        failed_names_unique = sorted({a.source_name for a in failed_sources})

        return DailyReportData(
            report_date=window.report_date_str,
            generation_time_str="19h15",
            window_start_str=window.start_display,
            window_end_str=window.end_display,
            window_start_iso=window.start.isoformat(),
            window_end_iso=window.end.isoformat(),
            blocks=curated_blocks,
            highlights=highlights,
            opportunities=opportunities,
            sources_consulted=len(audits),
            sources_failed=len(failed_sources),
            failed_source_names=failed_names_unique,
            total_candidates_checked=candidates_checked,
            total_verified_48h=len(verified_articles),
            total_excluded_prior_days=excluded_prior,
            llm_model_used=self.model_used or "fallback-deterministico",
        )
