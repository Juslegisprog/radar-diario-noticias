"""Geração do Relatório Diário em Markdown (.md) e PDF (.pdf) organizado em Radar_Diario/AAAA/MM/."""

from __future__ import annotations

import html
import io
import re
from pathlib import Path

import markdown as md_lib
import pymupdf

from .config_loader import PROJECT_ROOT, TimeWindow
from .models import DailyReportData

EMPTY_BLOCK_MESSAGE = "Nenhuma notícia relevante identificada no período monitorado."


def build_output_paths(window: TimeWindow, base_dir: Path | None = None) -> tuple[Path, Path]:
    """Cria a estrutura Radar_Diario/AAAA/MM/Radar_Diario_DD-MM-AAAA.{md,pdf}."""
    root = base_dir or (PROJECT_ROOT / "Radar_Diario")
    year_dir = window.end.strftime("%Y")
    month_dir = window.end.strftime("%m")
    target_dir = root / year_dir / month_dir
    target_dir.mkdir(parents=True, exist_ok=True)
    stem = f"Radar_Diario_{window.file_date_slug}"
    return target_dir / f"{stem}.md", target_dir / f"{stem}.pdf"


def render_markdown(report: DailyReportData) -> str:
    """Renderiza o relatório no formato exato especificado nos requisitos."""
    lines: list[str] = []

    lines.append("# RADAR DIÁRIO DE NOTÍCIAS")
    lines.append("")
    lines.append(f"**Data:** {report.report_date}  ")
    lines.append(f"**Horário de geração:** {report.generation_time_str}  ")
    lines.append(f"**Período monitorado:** {report.window_start_str} até {report.window_end_str}")
    lines.append("")
    lines.append("---")
    lines.append("")

    # Os 9 blocos temáticos em seções independentes
    for block in report.blocks:
        lines.append(f"## {block.code}. {block.title}")
        lines.append("")
        if block.coverage_warning:
            lines.append(f"> **Aviso de cobertura técnica:** {block.coverage_warning}")
            lines.append("")

        if not block.items:
            lines.append(EMPTY_BLOCK_MESSAGE)
            lines.append("")
        else:
            for item in block.items:
                lines.append(f"### {item.title}")
                lines.append("")
                lines.append(f"**Data de publicação:** {item.published_at_str}  ")
                lines.append(f"**Fonte:** {item.source_name}  ")
                lines.append(f"**Resumo:** {item.summary}  ")
                lines.append(f"**Relevância:** {item.relevance}  ")
                lines.append(f"**Link:** {item.url}")
                if item.secondary_url:
                    sec_label = f" ({item.secondary_source})" if item.secondary_source else ""
                    lines.append(f"  \n**Link complementar (contextualização):** {item.secondary_url}{sec_label}")
                lines.append("")

        lines.append("---")
        lines.append("")

    # Seção final: DESTAQUES DO DIA
    lines.append("## DESTAQUES DO DIA")
    lines.append("")
    if not report.highlights:
        lines.append("Nenhuma notícia relevante identificada no período monitorado para composição de destaques.")
        lines.append("")
    else:
        for idx, h in enumerate(report.highlights[:5], start=1):
            lines.append(f"{idx}. **{h.title}** ({h.block_code} — {h.source_name})  ")
            lines.append(f"   **Por que merece atenção:** {h.why_it_matters}  ")
            lines.append(f"   **Link:** {h.url}")
            lines.append("")

    lines.append("---")
    lines.append("")

    # Seção final: OPORTUNIDADES E ALERTAS
    lines.append("## OPORTUNIDADES E ALERTAS")
    lines.append("")
    if not report.opportunities:
        lines.append("Nenhuma oportunidade ou alerta concreto identificado nas fontes monitoradas no período.")
        lines.append("")
    else:
        for op in report.opportunities:
            lines.append(f"- **[{op.category}] {op.title}**  ")
            lines.append(f"  {op.details}  ")
            lines.append(f"  *Fonte:* {op.source_name} — {op.url}")
            lines.append("")
        lines.append(
            "*Nota: Informações e recomendações relativas ao mercado financeiro apenas reportam análises publicadas pelas fontes originais e não constituem aconselhamento financeiro.*"
        )
        lines.append("")

    lines.append("---")
    lines.append("")

    # Rodapé de confiabilidade e auditoria da execução
    total_published = sum(len(b.items) for b in report.blocks)
    lines.append("## REGISTRO DE CONFIABILIDADE E EXECUÇÃO")
    lines.append("")
    lines.append(f"- **Fontes consultadas:** {report.sources_consulted}")
    lines.append(f"- **Fontes com indisponibilidade temporária:** {report.sources_failed}")
    lines.append(f"- **Candidatos avaliados:** {report.total_candidates_checked}")
    lines.append(f"- **Notícias confirmadas na janela de 48h:** {report.total_verified_48h}")
    lines.append(f"- **Notícias filtradas por já terem sido reportadas em dias anteriores:** {report.total_excluded_prior_days}")
    lines.append(f"- **Notícias consolidadas neste relatório:** {total_published}")
    if report.failed_source_names:
        sample = ", ".join(report.failed_source_names[:10])
        suffix = f" (+{len(report.failed_source_names) - 10} outras)" if len(report.failed_source_names) > 10 else ""
        lines.append(f"- **Fontes com falha registrada:** {sample}{suffix}")
    lines.append("")

    return "\n".join(lines)


PDF_CSS = """
body {
    font-family: sans-serif;
    font-size: 9.5pt;
    line-height: 1.42;
    color: #1e293b;
}
h1 {
    font-size: 18pt;
    color: #0f172a;
    border-bottom: 2px solid #1d4ed8;
    padding-bottom: 6px;
    margin-bottom: 10px;
}
h2 {
    font-size: 12.5pt;
    color: #1d4ed8;
    background-color: #eff6ff;
    padding: 5px 8px;
    margin-top: 16px;
    margin-bottom: 8px;
    border-left: 4px solid #1d4ed8;
}
h3 {
    font-size: 10.5pt;
    color: #0f172a;
    margin-top: 10px;
    margin-bottom: 4px;
}
p {
    margin-top: 3px;
    margin-bottom: 6px;
}
blockquote {
    background-color: #fffbeb;
    border-left: 3px solid #d97706;
    padding: 5px 8px;
    color: #92400e;
    margin: 6px 0;
}
ul, ol {
    margin-top: 4px;
    margin-bottom: 8px;
    padding-left: 18px;
}
li {
    margin-bottom: 5px;
}
a {
    color: #1d4ed8;
    text-decoration: underline;
    word-break: break-all;
}
hr {
    border: none;
    border-top: 1px solid #cbd5e1;
    margin: 10px 0;
}
"""


def render_pdf_from_markdown(md_text: str, pdf_path: Path, report_date: str) -> Path:
    """Converte o relatório Markdown para PDF paginado e organizado via PyMuPDF Story."""
    html_body = md_lib.markdown(md_text, extensions=["extra", "sane_lists", "nl2br"])
    # Converte URLs soltas em âncoras clicáveis no PDF
    html_body = re.sub(
        r'(?<!href=")(?<!">)(https?://[^\s<]+)',
        r'<a href="\1">\1</a>',
        html_body,
    )
    full_html = f"""<!DOCTYPE html>
<html lang="pt-BR">
<head>
<meta charset="utf-8" />
<title>Radar Diário de Notícias - {html.escape(report_date)}</title>
</head>
<body>
{html_body}
</body>
</html>
"""
    story = pymupdf.Story(html=full_html, user_css=PDF_CSS)
    mediabox = pymupdf.paper_rect("a4")
    margin = 42
    where = pymupdf.Rect(margin, margin, mediabox.width - margin, mediabox.height - margin - 14)

    buf = io.BytesIO()
    writer = pymupdf.DocumentWriter(buf)
    more = True
    while more:
        device = writer.begin_page(mediabox)
        more, _ = story.place(where)
        story.draw(device)
        writer.end_page()
    writer.close()

    # Adiciona numeração discreta de página no rodapé do PDF (em memória, evitando locks no Windows)
    doc = pymupdf.open(stream=buf.getvalue(), filetype="pdf")
    total_pages = len(doc)
    for idx, page in enumerate(doc, start=1):
        footer = f"Radar Diário de Notícias — {report_date} (19h15 BRT)   |   Página {idx} de {total_pages}"
        rect = pymupdf.Rect(margin, mediabox.height - 28, mediabox.width - margin, mediabox.height - 10)
        page.insert_textbox(
            rect,
            footer,
            fontsize=8,
            color=(0.4, 0.45, 0.52),
            align=pymupdf.TEXT_ALIGN_CENTER,
        )
    doc.save(str(pdf_path), deflate=True)
    doc.close()
    return pdf_path


def write_daily_report(
    report: DailyReportData,
    window: TimeWindow,
    base_dir: Path | None = None,
) -> tuple[Path, Path, str]:
    """Gera e salva os arquivos .md e .pdf do relatório diário."""
    md_path, pdf_path = build_output_paths(window, base_dir=base_dir)
    md_content = render_markdown(report)
    md_path.write_text(md_content, encoding="utf-8")
    render_pdf_from_markdown(md_content, pdf_path, report.report_date)
    return md_path, pdf_path, md_content
