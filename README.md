# Radar Diário de Notícias

Sistema automatizado de monitoramento diário de notícias na internet baseado nos 50 alertas do PDF `Alertas_do_Google.pdf`, organizado em 9 blocos temáticos, com janela temporal estrita de 48 horas anteriores às 19h15 (horário de Brasília — `America/Sao_Paulo`).

## Arquitetura

- **`config/topics.yaml`**: definição dos 9 blocos temáticos, alertas monitorados (incluindo promoções de viagens saindo de Confins/CNF e viagens/roteiros de carro a partir de Belo Horizonte/MG no Bloco 8), queries do Google Notícias/SerpAPI, feeds RSS diretos (agências, governo, portais especializados em Direito, IA, Tecnologia, Mercado Financeiro, Agropecuária, Concursos e Aviação/Turismo/Promoções) e páginas institucionais oficiais (MPMG, PMMG, Anthropic, Fórum Brasileiro de Segurança Pública).
- **`src/radar_noticias/collector.py`**: motor de coleta assíncrono multifonte (RSS direto, Google Notícias RSS, SerpAPI complementar quando `SERPAPI_API_KEY` estiver configurada e scraping leve oficial) com respeito a `robots.txt` (`robots.py`), rate limit por domínio e retentativas automáticas (`max_retries=3`).
- **`src/radar_noticias/date_validator.py`**: validação rigorosa da **data original de publicação** diretamente no HTML da página fonte (JSON-LD `datePublished`, meta `article:published_time`, `<time>`), rejeitando notícias antigas apenas atualizadas recentemente e descartando itens sem data confirmável.
- **`src/radar_noticias/storage.py`**: banco SQLite (`data/radar.db`) para controle de execuções, auditoria de fontes/falhas e deduplicação entre dias consecutivos (janela de 7 dias), além de staging diário (`data/staging/`).
- **`src/radar_noticias/curator.py`**: deduplicação entre dias, consolidação de cobertura múltipla sobre o mesmo fato, classificação (`Alta`, `Média`, `Baixa`), resumos originais de 3 a 6 linhas em pt-BR, **DESTAQUES DO DIA** (top 5) e **OPORTUNIDADES E ALERTAS** usando o SDK `google-genai` (`Interactions API`, `gemini-4-hydrogen` com fallback `gemini-3.5-flash-lite` e fallback determinístico), com trava anti-alucinação que preserva 100% dos links, fontes e datas verificados.
- **`src/radar_noticias/reporter.py`**: gera os relatórios diários em Markdown (`.md`) e PDF paginado (`.pdf`, via PyMuPDF) em `Radar_Diario/AAAA/MM/Radar_Diario_DD-MM-AAAA.{md,pdf}`.
- **`src/radar_noticias/notifier.py`**: envia notificação nativa do Windows (Toast) quando o relatório das 19h15 é concluído.

## Agendamentos Persistentes (Windows Task Scheduler)

Configurados via `scripts/setup_scheduler.ps1` (fuso `America/Sao_Paulo`, execução diária incluindo sábados, domingos e feriados, independentemente do Antigravity e persistente após reinicializações):

1. **`RadarDiarioNoticias_Coleta_18h00`**: executa `scripts/run_collect_18h.ps1` todos os dias às **18h00**.
2. **`RadarDiarioNoticias_Entrega_19h15`**: executa `scripts/run_publish_19h15.ps1` todos os dias às **19h15** (com coleta de contingência automática caso o computador estivesse desligado às 18h00).

## Execução Manual e Validação

```powershell
$env:PYTHONPATH = ".\src"

# Apenas coleta das 18h00
.\.venv\Scripts\python.exe -m radar_noticias.cli collect

# Apenas publicação das 19h15
.\.venv\Scripts\python.exe -m radar_noticias.cli publish

# Pipeline completo (coleta + publicação)
.\.venv\Scripts\python.exe -m radar_noticias.cli run-all

# Auditoria de blocos, datas (48h) e links do relatório
.\.venv\Scripts\python.exe -m radar_noticias.cli validate
```
