"""CLI principal do Radar Diário de Notícias (collect 18h00, publish 19h15, run-all, validate)."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import re
import sys
from datetime import datetime
from pathlib import Path

import httpx

from .collector import MultiSourceCollector
from .config_loader import BRT, PROJECT_ROOT, TimeWindow, compute_report_window, load_config
from .curator import EditorialCurator
from .date_validator import is_within_48h_window, parse_datetime_string
from .image_enrichment import enrich_report_images
from .json_exporter import write_panel_json_files
from .notifier import send_windows_toast
from .reporter import write_daily_report
from .storage import RadarStorage


def _configure_logging(phase: str, iso_date: str) -> Path:
    logs_dir = PROJECT_ROOT / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    log_file = logs_dir / f"radar_{iso_date}_{phase}.log"
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        handlers=[
            logging.FileHandler(log_file, encoding="utf-8"),
            logging.StreamHandler(sys.stdout),
        ],
        force=True,
    )
    # Reduz verbosidade de libs HTTP
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    logging.getLogger("trafilatura").setLevel(logging.WARNING)
    return log_file


def _parse_reference_time(ref_str: str | None) -> datetime | None:
    if not ref_str:
        return None
    dt = datetime.fromisoformat(ref_str)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=BRT)
    return dt.astimezone(BRT)


async def run_collect(config: dict, window: TimeWindow, storage: RadarStorage) -> dict:
    logger = logging.getLogger("radar.collect")
    logger.info(
        "Iniciando coleta das 18h00 | Data do relatório: %s | Janela: %s -> %s",
        window.report_date_str,
        window.start_display,
        window.end_display,
    )
    run_id = storage.start_run("collect", window.report_date_str, window.start, window.end)
    try:
        collector = MultiSourceCollector(config=config, window=window)
        verified_articles, audits, candidates_checked = await collector.collect()
        staging_file = storage.save_staging(
            window.iso_date,
            window_start=window.start,
            window_end=window.end,
            candidates_checked=candidates_checked,
            articles=verified_articles,
            audits=audits,
        )
        storage.save_source_audits(run_id, audits)
        sources_ok = sum(1 for a in audits if a.status == "ok")
        sources_failed = sum(1 for a in audits if a.status in ("error", "timeout"))
        storage.finish_run(
            run_id,
            "completed",
            candidates_checked=candidates_checked,
            verified_count=len(verified_articles),
            sources_ok=sources_ok,
            sources_failed=sources_failed,
            notes=f"Staging salvo em {staging_file}",
        )
        logger.info(
            "Coleta concluída com sucesso: %d artigos verificados na janela de 48h (%d fontes OK, %d falhas).",
            len(verified_articles),
            sources_ok,
            sources_failed,
        )
        return {
            "status": "completed",
            "staging_file": str(staging_file),
            "candidates_checked": candidates_checked,
            "verified_count": len(verified_articles),
            "sources_ok": sources_ok,
            "sources_failed": sources_failed,
        }
    except Exception as exc:
        logger.exception("Erro fatal na coleta: %s", exc)
        storage.finish_run(run_id, "failed", notes=str(exc))
        raise


async def run_publish(
    config: dict,
    window: TimeWindow,
    storage: RadarStorage,
    *,
    notify: bool = True,
    allow_fallback_collect: bool = True,
) -> dict:
    logger = logging.getLogger("radar.publish")
    logger.info(
        "Iniciando geração e entrega do relatório das 19h15 | Data: %s | Janela: %s -> %s",
        window.report_date_str,
        window.start_display,
        window.end_display,
    )
    run_id = storage.start_run("publish", window.report_date_str, window.start, window.end)
    try:
        staging = storage.load_staging(window.iso_date)
        if staging is None:
            if allow_fallback_collect:
                logger.warning("Staging das 18h00 não encontrado para %s. Executando coleta de contingência...", window.iso_date)
                await run_collect(config, window, storage)
                staging = storage.load_staging(window.iso_date)
            if staging is None:
                raise RuntimeError(f"Staging não disponível para {window.iso_date}.")

        verified_articles = staging["articles"]
        audits = staging["audits"]
        candidates_checked = int(staging.get("candidates_checked", 0))

        # Revalidação rigorosa da janela de 48h na hora do fechamento das 19h15
        strict_articles = [
            a
            for a in verified_articles
            if is_within_48h_window(a.published_at, a.has_exact_time, window)
        ]

        curator = EditorialCurator(config=config)
        report_data = curator.build_report(
            window=window,
            verified_articles=strict_articles,
            audits=audits,
            candidates_checked=candidates_checked,
            storage=storage,
        )

        # Enriquece imagens de capa (RSS -> OpenGraph/Twitter Card) sem interromper em falhas
        report_data = await enrich_report_images(report_data, strict_articles)

        md_path, pdf_path, _ = write_daily_report(report_data, window=window)
        latest_json, history_json, index_json = write_panel_json_files(report_data, window=window)

        # Persiste notícias entregues para evitar duplicidade em dias consecutivos
        delivered_rows = []
        for b in report_data.blocks:
            for item in b.items:
                delivered_rows.append(
                    (b.block_id, item.title, item.url, item.source_name, item.published_at_str)
                )
        storage.record_published_articles(window.report_date_str, delivered_rows)

        sources_ok = sum(1 for a in audits if a.status == "ok")
        sources_failed = sum(1 for a in audits if a.status in ("error", "timeout"))
        storage.finish_run(
            run_id,
            "completed",
            candidates_checked=candidates_checked,
            verified_count=len(strict_articles),
            published_count=len(delivered_rows),
            sources_ok=sources_ok,
            sources_failed=sources_failed,
            report_md_path=str(md_path),
            report_pdf_path=str(pdf_path),
            notes=f"Modelo curadoria: {report_data.llm_model_used}",
        )

        notified = False
        if notify:
            notified = send_windows_toast(
                title=f"Radar Diário de Notícias — {window.report_date_str}",
                message=f"Relatório das 19h15 pronto ({len(delivered_rows)} notícias nos 9 blocos, janela 48h).",
                report_path=pdf_path,
            )

        logger.info(
            "Relatório entregue com sucesso! MD=%s | PDF=%s | Notícias=%d | Toast=%s",
            md_path,
            pdf_path,
            len(delivered_rows),
            notified,
        )
        return {
            "status": "completed",
            "report_date": window.report_date_str,
            "md_path": str(md_path),
            "pdf_path": str(pdf_path),
            "published_count": len(delivered_rows),
            "verified_48h_count": len(strict_articles),
            "sources_consulted": len(audits),
            "sources_failed": sources_failed,
            "llm_model_used": report_data.llm_model_used,
            "notified": notified,
        }
    except Exception as exc:
        logger.exception("Erro fatal na publicação: %s", exc)
        storage.finish_run(run_id, "failed", notes=str(exc))
        raise


async def run_validate(md_path: Path, window: TimeWindow) -> dict:
    """Audita um relatório .md gerado: 9 blocos, filtro de 48h em todas as datas e teste de links."""
    content = md_path.read_text(encoding="utf-8")

    # 1) Conferir os 9 blocos
    missing_blocks = []
    for i in range(1, 10):
        if f"## BLOCO {i}." not in content:
            missing_blocks.append(i)

    has_highlights = "## DESTAQUES DO DIA" in content
    has_opportunities = "## OPORTUNIDADES E ALERTAS" in content

    # 2) Conferir todas as datas de publicação listadas no relatório
    date_matches = re.findall(r"\*\*Data de publicação:\*\*\s*([^\n]+)", content)
    date_violations = []
    for raw_d in date_matches:
        dt, has_time = parse_datetime_string(raw_d.strip(), assume_brt_if_naive=True)
        if dt is None or not is_within_48h_window(dt, has_time, window):
            date_violations.append(raw_d.strip())

    # 3) Testar links diretos
    link_matches = re.findall(r"\*\*Link(?: complementar \(contextualização\))?:\*\*\s*(https?://[^\s]+)", content)
    unique_links = sorted(set(link_matches))
    links_ok = 0
    links_warn: list[dict] = []

    async with httpx.AsyncClient(timeout=12.0, follow_redirects=True) as client:
        sem = asyncio.Semaphore(8)

        async def check_link(u: str) -> None:
            nonlocal links_ok
            async with sem:
                headers = {"User-Agent": "RadarDiarioNoticiasBot/1.0"}
                try:
                    resp = await client.head(u, headers=headers)
                    if resp.status_code >= 400:
                        resp = await client.get(u, headers=headers)
                    if 200 <= resp.status_code < 400:
                        links_ok += 1
                    else:
                        links_warn.append({"url": u, "status": resp.status_code})
                except Exception as exc:
                    links_warn.append({"url": u, "error": str(exc)[:120]})

        await asyncio.gather(*(check_link(u) for u in unique_links))

    pdf_path = md_path.with_suffix(".pdf")
    result = {
        "md_exists": md_path.exists(),
        "pdf_exists": pdf_path.exists(),
        "pdf_size_bytes": pdf_path.stat().st_size if pdf_path.exists() else 0,
        "all_9_blocks_present": len(missing_blocks) == 0,
        "missing_blocks": missing_blocks,
        "has_highlights_section": has_highlights,
        "has_opportunities_section": has_opportunities,
        "total_dates_checked": len(date_matches),
        "date_violations_outside_48h": date_violations,
        "total_unique_links": len(unique_links),
        "links_http_ok": links_ok,
        "links_warnings": links_warn,
    }
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description="Radar Diário de Notícias - Automação 18h00 / 19h15 (BRT)")
    parser.add_argument(
        "command",
        choices=["collect", "publish", "run-all", "validate"],
        help="Rotina a executar.",
    )
    parser.add_argument(
        "--reference-time",
        default=None,
        help="Timestamp ISO opcional para testes (ex: 2026-11-22T19:15:00-03:00).",
    )
    parser.add_argument(
        "--no-notify",
        action="store_true",
        help="Desativa notificação Toast do Windows nesta execução.",
    )
    parser.add_argument(
        "--report-md",
        default=None,
        help="Caminho do arquivo .md para o comando validate.",
    )
    args = parser.parse_args()

    config = load_config()
    ref_dt = _parse_reference_time(args.reference_time)
    window = compute_report_window(
        reference_dt=ref_dt,
        report_hour=int(config.get("report_hour", 19)),
        report_minute=int(config.get("report_minute", 15)),
        window_hours=int(config.get("window_hours", 48)),
        tz_name=config.get("timezone", "America/Sao_Paulo"),
    )
    storage = RadarStorage()

    if args.command == "collect":
        _configure_logging("collect", window.iso_date)
        res = asyncio.run(run_collect(config, window, storage))
        print(json.dumps(res, ensure_ascii=False, indent=2))
    elif args.command == "publish":
        _configure_logging("publish", window.iso_date)
        res = asyncio.run(run_publish(config, window, storage, notify=not args.no_notify))
        print(json.dumps(res, ensure_ascii=False, indent=2))
    elif args.command == "run-all":
        _configure_logging("run_all", window.iso_date)
        c_res = asyncio.run(run_collect(config, window, storage))
        p_res = asyncio.run(run_publish(config, window, storage, notify=not args.no_notify, allow_fallback_collect=False))
        print(json.dumps({"collect": c_res, "publish": p_res}, ensure_ascii=False, indent=2))
    elif args.command == "validate":
        md_path = Path(args.report_md) if args.report_md else (
            PROJECT_ROOT / "Radar_Diario" / window.end.strftime("%Y") / window.end.strftime("%m") / f"Radar_Diario_{window.file_date_slug}.md"
        )
        res = asyncio.run(run_validate(md_path, window))
        print(json.dumps(res, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
