"""Testes unitários do filtro rigoroso de 48h, rejeição de atualizações antigas e configuração."""

from datetime import datetime
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from radar_noticias.config_loader import BRT, compute_report_window, load_config
from radar_noticias.curator import _build_llm_body_excerpt, _has_block_priority_signal
from radar_noticias.date_validator import validate_article_publication_date
from radar_noticias.models import DailyReportData, VerifiedArticle


def test_config_has_9_blocks():
    cfg = load_config()
    assert len(cfg["blocks"]) == 9
    assert [b["id"] for b in cfg["blocks"]] == list(range(1, 10))


def test_48h_window_validation():
    w = compute_report_window(datetime(2026, 11, 22, 19, 15, tzinfo=BRT))
    assert w.start == datetime(2026, 11, 20, 19, 15, tzinfo=BRT)
    assert w.end == datetime(2026, 11, 22, 19, 15, tzinfo=BRT)

    # 1) Publicada dentro da janela (JSON-LD ou meta) -> APROVADA
    html_ok = '<meta property="article:published_time" content="2026-11-21T10:30:00-03:00">'
    res_ok = validate_article_publication_date(
        html=html_ok,
        url="https://exemplo.com.br/2026/11/21/noticia",
        feed_published_at=None,
        is_primary_feed=False,
        window=w,
    )
    assert res_ok is not None
    assert res_ok.has_exact_time is True

    # 2) Notícia antiga atualizada nas últimas 48h -> REJEITADA
    html_old_modified = (
        '<script type="application/ld+json">'
        '{"@type":"NewsArticle","datePublished":"2026-11-18T10:00:00-03:00","dateModified":"2026-11-22T12:00:00-03:00"}'
        "</script>"
    )
    res_old = validate_article_publication_date(
        html=html_old_modified,
        url="https://exemplo.com.br/noticia-antiga",
        feed_published_at=datetime(2026, 11, 22, 12, 0, tzinfo=BRT),
        is_primary_feed=True,
        window=w,
    )
    assert res_old is None

    # 3) Publicada 5 minutos ANTES da abertura da janela (20/11 às 19:10) -> REJEITADA
    html_before = '<meta property="article:published_time" content="2026-11-20T19:10:00-03:00">'
    res_before = validate_article_publication_date(
        html=html_before,
        url="https://exemplo.com.br/antes-janela",
        feed_published_at=None,
        is_primary_feed=False,
        window=w,
    )
    assert res_before is None

    # 4) Sem data confirmável em agregador (não primário) -> REJEITADA
    html_nodate = "<html><body><h1>Sem data no HTML</h1></body></html>"
    res_nodate = validate_article_publication_date(
        html=html_nodate,
        url="https://exemplo.com.br/sem-data",
        feed_published_at=datetime(2026, 11, 22, 14, 0, tzinfo=BRT),
        is_primary_feed=False,
        window=w,
    )
    assert res_nodate is None

    # 5) Data antiga na URL mesmo que HTML tente mascarar -> REJEITADA
    res_old_url = validate_article_publication_date(
        html=html_ok,
        url="https://exemplo.com.br/2025/04/10/materia-requentada",
        feed_published_at=None,
        is_primary_feed=False,
        window=w,
    )
    assert res_old_url is None


def test_block_8_cnf_and_bh_car_travel_config():
    cfg = load_config()
    b8 = next(b for b in cfg["blocks"] if b["id"] == 8)
    assert b8["code"] == "BLOCO 8"
    assert b8["title"] == "TURISMO, VIAGENS E AVIAÇÃO"

    focus = b8["priority_focus"].lower()
    assert "confins" in focus and "cnf" in focus
    assert "carro" in focus and "belo horizonte" in focus

    pkws = [k.lower() for k in b8.get("priority_keywords", [])]
    for expected in ("confins", "cnf", "belo horizonte", "minas gerais", "de carro", "aluguel de carro", "pousada", "resort"):
        assert expected in pkws

    b8_feeds = [f for f in cfg.get("direct_rss_feeds", []) if 8 in f.get("blocks", [])]
    assert len(b8_feeds) >= 10

    # Testa preservação de trechos relevantes após 1.300 caracteres em matérias longas de promoções
    long_intro = "Promoção nacional de passagens aéreas com tarifas reduzidas em diversas rotas. " * 25
    route_table = "Trechos promocionais: Belo Horizonte (CNF) para Fortaleza a partir de R$ 399 ida e volta."
    art = VerifiedArticle(
        article_id="test_b8_cnf",
        block_ids=[8],
        title="Promoção de passagens nacionais",
        url="https://exemplo.com.br/promocao-voos",
        source_name="Melhores Destinos",
        source_channel="direct_rss",
        published_at=datetime(2026, 11, 29, 14, 0, tzinfo=BRT),
        has_exact_time=True,
        date_verification_method="jsonld_datePublished",
        excerpt="Promoção de passagens",
        content=long_intro + route_table,
    )
    assert _has_block_priority_signal(art, b8) is True
    excerpt_for_llm = _build_llm_body_excerpt(art, b8)
    assert "Belo Horizonte (CNF)" in excerpt_for_llm


if __name__ == "__main__":
    test_config_has_9_blocks()
    test_48h_window_validation()
    test_block_8_cnf_and_bh_car_travel_config()
    print("ALL_UNIT_TESTS_PASSED")
