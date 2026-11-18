const form = document.querySelector('#run-form');
const model = document.querySelector('#model');
const button = document.querySelector('#run-button');
const logs = document.querySelector('#logs');
const pill = document.querySelector('#status-pill');
const progress = document.querySelector('#progress-line span');
const result = document.querySelector('#result');
let timer;

async function loadConfig() {
  const response = await fetch('/api/config');
  const config = await response.json();
  model.replaceChildren(...config.models.map(name => new Option(name, name)));
  document.querySelector('#panel-path').textContent = config.panel;
  document.querySelector('#template-path').textContent = config.template;
}

function showStatus(data) {
  const labels = {idle:'Pronto', running:'Executando', done:'Concluído', error:'Erro'};
  pill.textContent = labels[data.status] || data.status;
  pill.className = `pill ${data.status === 'idle' ? 'ready' : data.status}`;
  button.disabled = data.status === 'running';
  progress.style.width = data.status === 'running' ? '72%' : data.status === 'done' ? '100%' : '0%';
  logs.innerHTML = data.logs?.length ? data.logs.map(line => `<div>${escapeHtml(line)}</div>`).join('') : '<div class="empty">Envie uma planilha para iniciar o enriquecimento.</div>';
  if (data.error) logs.innerHTML += `<div style="color:#ff9fa3">${escapeHtml(data.error)}</div>`;
  if (data.result) {
    result.classList.remove('hidden');
    result.innerHTML = `<div class="metric"><b>${data.result.importados}</b><small>IMPORTADOS</small></div><div class="metric"><b>${data.result.localizados}</b><small>LOCALIZADOS</small></div><div class="metric"><b>${data.result.analisados}</b><small>ANALISADOS</small></div><div class="metric"><b>${data.result.planilhas.length}</b><small>PLANILHAS</small></div><div class="output-list">Saídas: ${data.result.planilhas.map(escapeHtml).join(' · ')}</div>`;
  }
}

function escapeHtml(value) { return String(value).replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c])); }

async function poll() {
  const response = await fetch('/api/status');
  const data = await response.json();
  showStatus(data);
  if (data.status === 'running') timer = setTimeout(poll, 1000);
}

form.addEventListener('submit', async event => {
  event.preventDefault();
  result.classList.add('hidden');
  const response = await fetch('/api/run', { method: 'POST', body: new FormData(form) });
  const data = await response.json();
  if (!response.ok) { showStatus({status:'error', logs:[], error:data.error}); return; }
  await poll();
});

loadConfig().catch(error => showStatus({status:'error', logs:[], error:`Não foi possível carregar a configuração: ${error}`}));
poll();
