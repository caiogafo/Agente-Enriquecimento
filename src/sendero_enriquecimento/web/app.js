const STORAGE_KEY = 'sendero_user_email';

const viewLogin = document.querySelector('#view-login');
const viewSelect = document.querySelector('#view-select');
const viewCarga = document.querySelector('#view-carga');
const userBadge = document.querySelector('#user-badge');
const userDivider = document.querySelector('#user-divider');
const logoutBtn = document.querySelector('#logout-button');
const loginForm = document.querySelector('#login-form');
const loginEmailInput = document.querySelector('#login-email');
const loginError = document.querySelector('#login-error');
const openCargaBtn = document.querySelector('#open-carga-btn');
const backToSelectBtn = document.querySelector('#back-to-select');
const formUserEmail = document.querySelector('#form-user-email');

const form = document.querySelector('#run-form');
const button = document.querySelector('#run-button');
const lawyersOnlyBtn = document.querySelector('#lawyers-only-button');
const logs = document.querySelector('#logs');
const pill = document.querySelector('#status-pill');
const progress = document.querySelector('#progress-line span');
const result = document.querySelector('#result');
let timer;

function setScreen(screen) {
  viewLogin.classList.toggle('hidden', screen !== 'login');
  viewSelect.classList.toggle('hidden', screen !== 'select');
  viewCarga.classList.toggle('hidden', screen !== 'carga');
}

function updateUserUI(email) {
  if (email) {
    userBadge.textContent = email;
    userDivider.classList.remove('hidden');
    logoutBtn.classList.remove('hidden');
    formUserEmail.value = email;
  } else {
    userBadge.textContent = 'Acesso corporativo';
    userDivider.classList.add('hidden');
    logoutBtn.classList.add('hidden');
    formUserEmail.value = '';
  }
}

loginForm.addEventListener('submit', async event => {
  event.preventDefault();
  loginError.classList.add('hidden');
  const email = (loginEmailInput.value || '').trim().toLowerCase();
  try {
    const response = await fetch('/api/auth/login', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ email }),
    });
    const data = await response.json();
    if (!response.ok) {
      loginError.textContent = data.error || 'E-mail inválido.';
      loginError.classList.remove('hidden');
      return;
    }
    localStorage.setItem(STORAGE_KEY, data.email);
    updateUserUI(data.email);
    setScreen('select');
  } catch (_) {
    loginError.textContent = 'Não foi possível validar o e-mail no servidor local.';
    loginError.classList.remove('hidden');
  }
});

logoutBtn.addEventListener('click', () => {
  localStorage.removeItem(STORAGE_KEY);
  updateUserUI('');
  loginEmailInput.value = '';
  setScreen('login');
});

openCargaBtn.addEventListener('click', () => {
  setScreen('carga');
  poll();
});

backToSelectBtn.addEventListener('click', () => {
  setScreen('select');
});

function showStatus(data) {
  const labels = {idle:'Pronto', running:'Executando', done:'Concluído', error:'Erro'};
  pill.textContent = labels[data.status] || data.status;
  pill.className = `pill ${data.status === 'idle' ? 'ready' : data.status}`;
  button.disabled = data.status === 'running';
  if (lawyersOnlyBtn) lawyersOnlyBtn.disabled = data.status === 'running';
  progress.style.width = data.status === 'running' ? '72%' : data.status === 'done' ? '100%' : '0%';
  logs.innerHTML = data.logs?.length ? data.logs.map(line => `<div>${escapeHtml(line)}</div>`).join('') : '<div class="empty">Envie uma planilha para iniciar o enriquecimento.</div>';
  if (data.error) logs.innerHTML += `<div style="color:#ff9fa3">${escapeHtml(data.error)}</div>`;
  if (data.result) {
    result.classList.remove('hidden');
    if (data.status === 'done' && data.result.documentos_pendentes) pill.textContent = 'Concluído com pendências';
    result.innerHTML = `<div class="metric"><b>${data.result.importados}</b><small>IMPORTADOS</small></div><div class="metric"><b>${data.result.documentos_confirmados ?? 0}</b><small>CPF/CNPJ CONFIRMADOS</small></div><div class="metric"><b>${data.result.documentos_pendentes ?? 0}</b><small>DOCUMENTOS PENDENTES</small></div><div class="metric"><b>${data.result.planilhas.length}</b><small>PLANILHAS</small></div><div class="output-list">${data.result.descoberta_em_andamento ? 'Resultado parcial: novas fontes não foram pesquisadas neste teste. ' : ''}Saídas: ${data.result.planilhas.map(escapeHtml).join(' · ')}</div>`;
    if (data.result.gemini) {
      const ai = data.result.gemini;
      result.innerHTML += `<div class="output-list">Gemini: ${ai.analyzed} análises concluídas (${ai.cached} reutilizadas), ${ai.proposed} propostas com evidência, ${ai.validated} validadas, ${ai.errors} erros.</div>`;
    }
    if (data.result.assertiva) {
      const as = data.result.assertiva;
      result.innerHTML += `<div class="output-list">Assertiva: ${as.cpfs_recovered} CPFs recuperados (último caso), ${as.contacts_enriched} credores com telefones/e-mails, ${as.calls} consultas (${as.cached} cache), ${as.errors} erros.</div>`;
    }
    result.innerHTML += `<div class="output-list">Evidências e revisão: ${escapeHtml(data.result.evidencias)}</div>`;
  }
}

function escapeHtml(value) { return String(value).replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c])); }

async function poll() {
  clearTimeout(timer);
  const response = await fetch('/api/status');
  const data = await response.json();
  showStatus(data);
  if (data.status === 'running') timer = setTimeout(poll, 1000);
}

form.addEventListener('submit', async event => {
  event.preventDefault();
  result.classList.add('hidden');
  const body = new FormData(form);
  let response;
  try {
    response = await fetch('/api/run', { method: 'POST', body });
  } catch (_) {
    showStatus({status:'error', logs:[], error:'Não foi possível iniciar o lote. Verifique a conexão com a interface local.'});
    return;
  }
  const data = await response.json();
  if (!response.ok) { showStatus({status:'error', logs:[], error:data.error}); return; }
  await poll();
});

if (lawyersOnlyBtn) {
  lawyersOnlyBtn.addEventListener('click', async () => {
    const campaign = (form.querySelector('input[name="campaign"]')?.value || '').trim();
    if (!campaign) {
      showStatus({status:'error', logs:[], error:'Informe o nome da campanha / falência para buscar apenas advogados.'});
      return;
    }
    result.classList.add('hidden');
    const payload = {
      campaign,
      office: form.querySelector('select[name="office"]')?.value || '',
      assignee: form.querySelector('select[name="assignee"]')?.value || '',
      user_email: formUserEmail.value || '',
    };
    let response;
    try {
      response = await fetch('/api/lawyers-only', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
      });
    } catch (_) {
      showStatus({status:'error', logs:[], error:'Não foi possível iniciar a busca de advogados.'});
      return;
    }
    const data = await response.json();
    if (!response.ok) { showStatus({status:'error', logs:[], error:data.error}); return; }
    await poll();
  });
}

const savedEmail = localStorage.getItem(STORAGE_KEY) || '';
if (savedEmail && savedEmail.endsWith('@senderoinvest.com.br')) {
  updateUserUI(savedEmail);
  setScreen('select');
} else {
  updateUserUI('');
  setScreen('login');
}
