const state = {
  report: null,
  activeTab: "destaques",
  search: "",
  relevance: "all",
};

const els = {
  title: document.getElementById("report-title"),
  meta: document.getElementById("report-meta"),
  editionSelect: document.getElementById("edition-select"),
  relevanceFilter: document.getElementById("relevance-filter"),
  searchInput: document.getElementById("search-input"),
  tabsContainer: document.getElementById("tabs-container"),
  statusBanner: document.getElementById("status-banner"),
  tabContent: document.getElementById("tab-content"),
  legalNote: document.getElementById("legal-note"),
};

function escapeHtml(str) {
  return String(str ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

function relevanceBadgeClass(rel) {
  if (rel === "Alta") return "badge-alta";
  if (rel === "Média") return "badge-media";
  return "badge-baixa";
}

function matchesFilter(text, relevance) {
  if (state.relevance !== "all" && relevance && relevance !== state.relevance) {
    return false;
  }
  if (!state.search) return true;
  return text.toLowerCase().includes(state.search.toLowerCase());
}

function renderImage(url, alt) {
  if (!url) return "";
  return `<img class="card-cover" src="${escapeHtml(url)}" alt="${escapeHtml(alt)}" loading="lazy" onerror="this.style.display='none'" />`;
}

async function loadIndex() {
  try {
    const resp = await fetch("../data/indice.json", { cache: "no-store" });
    if (!resp.ok) return;
    const data = await resp.json();
    const edicoes = data.edicoes || [];
    els.editionSelect.innerHTML = edicoes
      .map(
        (ed) =>
          `<option value="../data/${escapeHtml(ed.arquivo)}">${escapeHtml(ed.data)} (${ed.total_noticias} notícias)</option>`
      )
      .join("");
  } catch {
    els.editionSelect.innerHTML = `<option value="../data/radar_latest.json">Edição mais recente</option>`;
  }
}

async function loadReport(url = "../data/radar_latest.json") {
  try {
    const resp = await fetch(url, { cache: "no-store" });
    if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
    state.report = await resp.json();
    renderAll();
  } catch (err) {
    els.tabContent.innerHTML = `<div class="empty-state">Não foi possível carregar os dados do painel (${escapeHtml(err.message)}). Execute a raspagem ou inicie o servidor local via <code>scripts/open_painel.ps1</code>.</div>`;
  }
}

function renderAll() {
  const r = state.report;
  if (!r) return;

  els.title.textContent = r.metadados?.titulo || "RADAR DIÁRIO DE NOTÍCIAS";
  els.meta.textContent = `Edição ${r.metadados?.data || ""} · ${r.metadados?.horario_geracao || ""} · Janela: ${r.metadados?.periodo_monitorado || ""}`;
  els.legalNote.textContent = r.nota_legal_financeira || "";

  renderTabs();
  renderActiveTab();
}

function renderTabs() {
  const r = state.report;
  const tabs = [
    { id: "destaques", label: "Destaques", count: (r.destaques_do_dia || []).length },
    ...(r.blocos || []).map((b) => ({
      id: b.id,
      label: `${b.numero}. ${b.nome_curto}`,
      count: (b.noticias || []).length,
    })),
    { id: "oportunidades", label: "Oportunidades", count: (r.oportunidades_e_alertas || []).length },
    { id: "confiabilidade", label: "Confiabilidade", count: null },
  ];

  els.tabsContainer.innerHTML = tabs
    .map(
      (t) => `
      <button class="tab-btn ${state.activeTab === t.id ? "active" : ""}" data-tab="${escapeHtml(t.id)}">
        <span>${escapeHtml(t.label)}</span>
        ${t.count !== null ? `<span class="tab-count">${t.count}</span>` : ""}
      </button>`
    )
    .join("");

  els.tabsContainer.querySelectorAll(".tab-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      state.activeTab = btn.dataset.tab;
      renderTabs();
      renderActiveTab();
    });
  });
}

function renderActiveTab() {
  const r = state.report;
  els.statusBanner.classList.add("hidden");
  els.statusBanner.textContent = "";

  if (state.activeTab === "destaques") {
    const items = (r.destaques_do_dia || []).filter((d) =>
      matchesFilter(`${d.titulo} ${d.fonte} ${d.por_que_merece_atencao} ${d.bloco_origem}`)
    );
    els.tabContent.innerHTML = `
      <div class="section-header"><h2>Destaques do Dia</h2></div>
      ${
        items.length
          ? `<div class="cards-grid">${items
              .map(
                (d) => `
            <article class="card">
              ${renderImage(d.imagem_url, d.titulo)}
              <div class="card-body">
                <div class="card-top">
                  <span>${escapeHtml(d.fonte)}</span>
                  <span class="badge badge-info">${escapeHtml(d.bloco_origem)}</span>
                </div>
                <h3 class="card-title">${escapeHtml(d.titulo)}</h3>
                <p class="card-summary">${escapeHtml(d.por_que_merece_atencao)}</p>
                <div class="card-footer">
                  <a class="card-link" href="${escapeHtml(d.link)}" target="_blank" rel="noopener noreferrer">Ler notícia original →</a>
                </div>
              </div>
            </article>`
              )
              .join("")}</div>`
          : `<div class="empty-state">Nenhum destaque encontrado para o filtro atual.</div>`
      }`;
    return;
  }

  if (state.activeTab === "oportunidades") {
    const items = (r.oportunidades_e_alertas || []).filter((o) =>
      matchesFilter(`${o.titulo} ${o.fonte} ${o.resumo} ${o.categoria}`)
    );
    els.tabContent.innerHTML = `
      <div class="section-header"><h2>Oportunidades e Alertas</h2></div>
      ${
        items.length
          ? `<div class="cards-grid">${items
              .map(
                (o) => `
            <article class="card">
              ${renderImage(o.imagem_url, o.titulo)}
              <div class="card-body">
                <div class="card-top">
                  <span>${escapeHtml(o.fonte)}</span>
                  <span class="badge badge-info">${escapeHtml(o.categoria)}</span>
                </div>
                <h3 class="card-title">${escapeHtml(o.titulo)}</h3>
                <p class="card-summary">${escapeHtml(o.resumo)}</p>
                <div class="card-footer">
                  <a class="card-link" href="${escapeHtml(o.link)}" target="_blank" rel="noopener noreferrer">Acessar oportunidade →</a>
                </div>
              </div>
            </article>`
              )
              .join("")}</div>`
          : `<div class="empty-state">Nenhuma oportunidade encontrada para o filtro atual.</div>`
      }`;
    return;
  }

  if (state.activeTab === "confiabilidade") {
    const c = r.confiabilidade || {};
    const falhas = c.fontes_com_falha || [];
    els.tabContent.innerHTML = `
      <div class="section-header"><h2>Registro de Confiabilidade e Execução</h2></div>
      <div class="stats-grid">
        <div class="stat-card"><div class="stat-value">${c.fontes_consultadas ?? 0}</div><div class="stat-label">Fontes consultadas</div></div>
        <div class="stat-card"><div class="stat-value">${c.fontes_indisponiveis ?? 0}</div><div class="stat-label">Indisponibilidade temporária</div></div>
        <div class="stat-card"><div class="stat-value">${c.candidatos_avaliados ?? 0}</div><div class="stat-label">Candidatos avaliados</div></div>
        <div class="stat-card"><div class="stat-value">${c.confirmadas_48h ?? 0}</div><div class="stat-label">Confirmadas na janela 48h</div></div>
        <div class="stat-card"><div class="stat-value">${c.filtradas_repeticao ?? 0}</div><div class="stat-label">Filtradas por repetição</div></div>
        <div class="stat-card"><div class="stat-value">${c.consolidadas ?? 0}</div><div class="stat-label">Consolidadas no relatório</div></div>
      </div>
      <div class="failed-list">
        <strong>Fontes com falha registrada (${falhas.length})</strong>
        ${
          falhas.length
            ? `<ul>${falhas.map((f) => `<li>${escapeHtml(f)}</li>`).join("")}</ul>`
            : `<p class="meta-text">Nenhuma falha registrada nesta execução.</p>`
        }
      </div>`;
    return;
  }

  const block = (r.blocos || []).find((b) => b.id === state.activeTab);
  if (!block) return;

  if (block.aviso_cobertura) {
    els.statusBanner.textContent = block.aviso_cobertura;
    els.statusBanner.classList.remove("hidden");
  }

  const news = (block.noticias || []).filter((n) =>
    matchesFilter(`${n.titulo} ${n.fonte} ${n.resumo}`, n.relevancia)
  );

  els.tabContent.innerHTML = `
    <div class="section-header"><h2>BLOCO ${block.numero}. ${escapeHtml(block.nome)}</h2></div>
    ${
      news.length
        ? `<div class="cards-grid">${news
            .map(
              (n) => `
          <article class="card">
            ${renderImage(n.imagem_url, n.titulo)}
            <div class="card-body">
              <div class="card-top">
                <span>${escapeHtml(n.fonte)} · ${escapeHtml(n.data_publicacao)}</span>
                <span class="badge ${relevanceBadgeClass(n.relevancia)}">${escapeHtml(n.relevancia)}</span>
              </div>
              <h3 class="card-title">${escapeHtml(n.titulo)}</h3>
              <p class="card-summary">${escapeHtml(n.resumo)}</p>
              ${
                (n.links_complementares || []).length
                  ? `<div class="complementary-links">Complementar: ${n.links_complementares
                      .map(
                        (lc) =>
                          `<a href="${escapeHtml(lc.url)}" target="_blank" rel="noopener noreferrer">${escapeHtml(lc.fonte)}</a>`
                      )
                      .join(" · ")}</div>`
                  : ""
              }
              <div class="card-footer">
                <a class="card-link" href="${escapeHtml(n.link)}" target="_blank" rel="noopener noreferrer">Ler notícia original →</a>
              </div>
            </div>
          </article>`
            )
            .join("")}</div>`
        : `<div class="empty-state">Nenhuma notícia relevante identificada no período monitorado para este bloco/filtro.</div>`
    }`;
}

els.editionSelect.addEventListener("change", (e) => loadReport(e.target.value));
els.relevanceFilter.addEventListener("change", (e) => {
  state.relevance = e.target.value;
  renderActiveTab();
});
els.searchInput.addEventListener("input", (e) => {
  state.search = e.target.value.trim();
  renderActiveTab();
});

(async function init() {
  await loadIndex();
  await loadReport();
})();
