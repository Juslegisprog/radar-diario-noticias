"""Exportador da camada de dados em JSON para o painel interativo do Radar Diário."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .config_loader import PROJECT_ROOT, TimeWindow
from .models import DailyReportData

_BLOCK_META: dict[int, tuple[str, str]] = {
    1: ("seguranca-publica", "Segurança"),
    2: ("ministerio-publico-direito", "Direito & MP"),
    3: ("inteligencia-artificial", "IA"),
    4: ("tecnologia-software", "Tecnologia"),
    5: ("investimentos-financas", "Finanças"),
    6: ("economia-agro", "Economia & Agro"),
    7: ("concursos-educacao", "Concursos & Edu"),
    8: ("turismo-viagens", "Turismo & Viagens"),
    9: ("minas-gerais-regional", "Minas Gerais"),
}


def build_panel_payload(report: DailyReportData) -> dict[str, Any]:
    """Constrói o dicionário JSON seguindo exatamente o contrato de dados do painel."""
    destaques = [
        {
            "id": f"destaque-{idx}",
            "titulo": hl.title,
            "bloco_origem": hl.block_code,
            "fonte": hl.source_name,
            "por_que_merece_atencao": hl.why_it_matters,
            "link": hl.url,
            "imagem_url": hl.image_url,
        }
        for idx, hl in enumerate(report.highlights, start=1)
    ]

    blocos = []
    for block in report.blocks:
        slug, short_name = _BLOCK_META.get(
            block.block_id, (f"bloco-{block.block_id}", block.title[:20])
        )
        noticias = []
        for n_idx, item in enumerate(block.items, start=1):
            links_comp = []
            if item.secondary_url and item.secondary_source:
                links_comp.append({"fonte": item.secondary_source, "url": item.secondary_url})
            elif item.secondary_url:
                links_comp.append({"fonte": "Fonte complementar", "url": item.secondary_url})

            noticias.append(
                {
                    "id": f"b{block.block_id}-n{n_idx}",
                    "titulo": item.title,
                    "data_publicacao": item.published_at_str,
                    "fonte": item.source_name,
                    "resumo": item.summary,
                    "relevancia": item.relevance,
                    "link": item.url,
                    "links_complementares": links_comp,
                    "imagem_url": item.image_url,
                }
            )

        blocos.append(
            {
                "id": slug,
                "numero": block.block_id,
                "nome": block.title,
                "nome_curto": short_name,
                "aviso_cobertura": block.coverage_warning,
                "noticias": noticias,
            }
        )

    oportunidades = [
        {
            "id": f"op-{idx}",
            "categoria": op.category,
            "titulo": op.title,
            "resumo": op.details,
            "fonte": op.source_name,
            "link": op.url,
            "imagem_url": op.image_url,
        }
        for idx, op in enumerate(report.opportunities, start=1)
    ]

    return {
        "metadados": {
            "titulo": "RADAR DIÁRIO DE NOTÍCIAS",
            "data": report.report_date,
            "horario_geracao": report.generation_time_str,
            "periodo_monitorado": f"{report.window_start_str} (BRT) até {report.window_end_str} (BRT)",
        },
        "destaques_do_dia": destaques,
        "blocos": blocos,
        "oportunidades_e_alertas": oportunidades,
        "nota_legal_financeira": (
            "Informações e recomendações relativas ao mercado financeiro apenas reportam "
            "análises publicadas pelas fontes originais e não constituem aconselhamento financeiro."
        ),
        "confiabilidade": {
            "fontes_consultadas": report.sources_consulted,
            "fontes_indisponiveis": report.sources_failed,
            "candidatos_avaliados": report.total_candidates_checked,
            "confirmadas_48h": report.total_verified_48h,
            "filtradas_repeticao": report.total_excluded_prior_days,
            "consolidadas": sum(len(b.items) for b in report.blocks),
            "fontes_com_falha": report.failed_source_names,
        },
    }


def write_panel_json_files(
    report: DailyReportData,
    window: TimeWindow,
    data_dir: Path | None = None,
) -> tuple[Path, Path, Path]:
    """Grava radar_latest.json, historico/radar_YYYY-MM-DD.json e indice.json."""
    base_dir = data_dir or (PROJECT_ROOT / "data")
    historico_dir = base_dir / "historico"
    base_dir.mkdir(parents=True, exist_ok=True)
    historico_dir.mkdir(parents=True, exist_ok=True)

    payload = build_panel_payload(report)
    serialized = json.dumps(payload, ensure_ascii=False, indent=2)

    latest_path = base_dir / "radar_latest.json"
    history_path = historico_dir / f"radar_{window.iso_date}.json"

    latest_path.write_text(serialized, encoding="utf-8")
    history_path.write_text(serialized, encoding="utf-8")

    # Atualiza data/indice.json com todas as edições disponíveis no histórico
    edicoes: list[dict[str, Any]] = []
    for file_path in sorted(historico_dir.glob("radar_*.json"), reverse=True):
        iso_date = file_path.stem.replace("radar_", "")
        display_date = iso_date
        total_noticias = 0
        try:
            content = json.loads(file_path.read_text(encoding="utf-8"))
            display_date = content.get("metadados", {}).get("data", iso_date)
            total_noticias = content.get("confiabilidade", {}).get("consolidadas", 0)
        except Exception:
            pass
        edicoes.append(
            {
                "data_iso": iso_date,
                "data": display_date,
                "arquivo": f"historico/{file_path.name}",
                "total_noticias": total_noticias,
            }
        )

    index_path = base_dir / "indice.json"
    index_payload = {"edicoes": edicoes}
    index_path.write_text(
        json.dumps(index_payload, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    return latest_path, history_path, index_path
