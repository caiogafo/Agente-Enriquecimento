# Agente de Enriquecimento — Sendero Invest

MVP para transformar planilhas de alvos em planilhas de enriquecimento com dados extraídos de processos e documentos autorizados.

## Escopo inicial

- Ler planilhas de alvos (`.xlsx`);
- separar créditos por classe;
- trabalhar sobre uma pasta de documentos montada somente para leitura;
- preservar evidências da origem de cada informação;
- gerar uma saída para revisão humana;
- não alterar arquivos do compartilhamento;
- não acessar e-mail ou e-SAJ automaticamente nesta primeira etapa.

## Fluxo previsto

1. Importar a planilha da campanha.
2. Identificar a falência, o processo e a classe.
3. Localizar os documentos já indexados no Painel Sendero.
4. Extrair informações e evidências.
5. Separar resultados confiáveis, ausentes e pendentes de revisão.
6. Gerar as planilhas finais de restituição e trabalhista.

As planilhas de carga são sempre cópias novas dos arquivos finais aprovados por
classe quando eles existem. O gerador preenche os campos automatizados
(campanha, falência, credor, classe, modalidade, valor QGC, valor a receber e
proposta calculada) e mantém campos sem evidência em branco. `PA Fechamento`,
`PA Responsável`, `Escritório` e `Cessionária` são campos manuais e não são
alterados. Os valores são gravados como números, com o estilo monetário da
planilha, para serem exibidos em reais. A original nunca é sobrescrita.

## Desenvolvimento

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -e .
sendero-enriquecimento inspect-workbook caminho/para/alvos.xlsx
```

Para vincular a fila ao processo e à falência, informe também a ficha do processo:

```bash
sendero-enriquecimento import-targets \
  caminho/para/alvos.xlsx \
  --campaign "BANCO CREFISUL" \
  --case-sheet caminho/para/"BANCO CREFISUL - FICHA DO PROCESSO.xlsx" \
  --output-dir data/working/banco-crefisul
```

O acesso ao SMB deve ser montado pelo sistema operacional e exposto ao futuro container como somente leitura. Credenciais, tokens e dados reais não devem ser versionados. A pasta `ENRIQUECIMENTO/APROVADAS` pode fornecer CPF/CNPJ, advogado/OAB e referências de cessão, desde que o arquivo não seja uma planilha de carga ou de atualização. Esses arquivos de carga/atualização não são usados como fonte de busca.

Para buscar em uma rede de documentos grande, informe o número do processo. O filtro é aplicado ao caminho antes da abertura dos arquivos:

```bash
sendero-enriquecimento search-documents \
  /mnt/painel-sendero \
  "Primo Rossi" \
  --process-number 0129114-18.2002.8.26.0100
```

Para gerar uma cópia por classe a partir da fila:

```bash
sendero-enriquecimento create-load-workbooks \
  --template caminho/para/"(XXXXXXXXXX- XXXXXXXXXX)PLANILHA DE CARGA ou ATUALIZAÇÃO.xlsx" \
  --queue data/working/banco-crefisul/fila.json \
  --campaign "BANCO CREFISUL" \
  --output-dir data/outputs/banco-crefisul
```

O comando cria arquivos no padrão `(CAMPANHA - CLASSE) PLANILHA DE CARGA
DD_MM_AAAA.xlsx` e recusa substituir um arquivo já existente.

Antes de preencher dados identificados no processo, a busca por credor pode ser
executada e salva em uma nova fila enriquecida:

```bash
sendero-enriquecimento enrich-queue \
  /mnt/painel-sendero/"02 - OCR e Indexação/BANCO CREFISUL" \
  data/working/banco-crefisul-com-ficha/fila.json \
  --output data/working/banco-crefisul-com-ficha/fila-enriquecida.json
```

Essa etapa é somente leitura no Painel Sendero. Cada registro recebe páginas e
trechos encontrados, ou fica marcado para revisão quando não há resultado.

Para pesquisar o Painel inteiro sem misturar falências, use a busca por campanha:

```bash
sendero-enriquecimento enrich-queue-from-panel \
  /mnt/painel-sendero \
  data/working/banco-crefisul-com-ficha/fila.json \
  --output data/working/banco-crefisul-com-ficha/fila-enriquecida.json
```

O comando só percorre subpastas cujo nome seja igual ao nome da campanha da fila
nas raízes autorizadas do Painel Sendero e do compartilhamento `Originação`.
Quando existir uma planilha com `Advogados` e `Cessoes` no nome dentro dessas
fontes, ela é procurada automaticamente no servidor. CPFs/CNPJs só entram na
carga quando passam a validação dos dígitos verificadores. O campo de escritório
fica vazio; `OBS` recebe somente advogados e OABs.

O agente escolhido no AgentScope é o `Agent` da versão instalada 2.0.11,
configurado como `analista_cessoes_trabalhistas`. O padrão usa Ollama local
com `qwen2.5:14b`; OpenAI só é usado se `AGENTSCOPE_PROVIDER=openai` for
configurado junto com `OPENAI_API_KEY`.

## Interface gráfica

### Interface web local

A interface principal também pode ser aberta no navegador integrado. Ela executa
o mesmo pipeline do projeto, mas permite enviar a planilha, escolher o agente e
acompanhar as quatro etapas em tempo real:

```bash
./abrir_app.sh web
```

Depois, abra `http://127.0.0.1:8765`. A aplicação fica restrita ao computador
local, grava os uploads em `data/uploads` e mantém a GUI Tkinter abaixo disponível
como alternativa.

Para abrir o fluxo visual no Linux, a partir da pasta do projeto:

```bash
./abrir_app.sh gui
```

A interface permite selecionar somente a planilha de alvos e, opcionalmente, a
ficha do processo. O Painel Sendero, a template e as pastas técnicas são
configurados automaticamente. As etapas aparecem em ordem: importar alvos,
buscar documentos, analisar cessões com AgentScope e gerar as planilhas de
carga. Tudo é iniciado pelo botão `Executar enriquecimento`. O agente é
escolhido em um menu fechado, com `AgentScope + Qwen 3.5 — 4B`, `AgentScope +
Qwen 2.5 — 3B`, `AgentScope + Hermes 3 — 3B` ou `Hermes Agent + Qwen 3.5 —
4B`, sem digitação livre. O
Hermes Agent é chamado em modo não interativo e recebe somente as evidências já
selecionadas pelo crawler interno.

### Serviço oficial AgentScope

O projeto também possui um backend compatível com a Web UI oficial do
AgentScope. Ele usa Redis para sessões, mantém os workspaces isolados em
`data/agentscope-workspaces` e registra os especialistas CPF/CNPJ, classe,
estratégia processual, tipo de pagamento, valores e advogados/OAB para o
supervisor.

Com Redis local disponível, inicie:

```bash
sendero-enriquecimento agent-service --host 127.0.0.1 --port 8000
```

Na Web UI oficial, informe `http://127.0.0.1:8000` como Server URL. As origens
permitidas por padrão são somente `localhost:5173` e `127.0.0.1:5173`; altere
`SENDERO_AGENT_CORS_ORIGINS` apenas quando houver uma origem local adicional.

### Mapa geral de fontes na interface web

O botão `Executar enriquecimento` usa um catálogo compartilhado em
`data/working/mapa-fontes.sqlite`, independente da campanha. Primeiro relê as
linhas ou páginas dos arquivos originais já localizados. Para credores novos,
pesquisa as fontes aprendidas em outras campanhas e depois os compartilhamentos
montados do servidor 10.100.0.3. Novas evidências alimentam o catálogo; não é
necessário cadastrar cada falência no código. Semelhança de nomes recupera
candidatos, mas não confirma sozinha a identidade.

O catálogo armazena nomes e localizações, sem copiar CPF/CNPJ ou trechos como
resposta definitiva. A evidência é relida e validada em cada execução. Os dois
arquivos finais Crefisul explicitamente proibidos continuam excluídos.

Uma trava compartilhada evita varreduras gerais simultâneas. Se outra descoberta
estiver em andamento, a execução automática aguarda e retoma sem ação manual.
A opção desmarcada por padrão `Teste rápido: somente fontes já mapeadas` permite
testar a geração sem iniciar nem aguardar a descoberta, com pendências explícitas.
O resultado separa CPF/CNPJ confirmados de documentos pendentes; localizar o nome
num arquivo não equivale a localizar seu documento. Documentos ausentes,
ilegíveis ou com identidade ambígua continuam pendentes, sem inventar números.

### Gemini no enriquecimento web

Configure a chave e as opções Gemini no `.env` local. Com `GEMINI_ENABLED=true`
e chave configurada, a aplicação usa Carbon (ou Hydrogen como alternativa) nas
pendências. Isso autoriza enviar ao Google nomes, documentos presentes nos
trechos, referências de origem e trechos de evidências encontrados no SMB; não
envia arquivos inteiros. A chave nunca aparece na interface, cache ou logs.

A IA analisa somente pendências com evidências e tem limite configurável de
análises (`GEMINI_MAX_CALLS_PER_RUN`, 5 por padrão). Cada análise pode ter uma chamada alternativa
ao Hydrogen se Carbon retornar indisponibilidade ou falta de permissão.
Erros de cota, autenticação ou rede interrompem novas análises pagas naquele
lote; a geração dos resultados disponíveis continua. O cache em
`data/working/<campanha>/gemini-cache` evita cobrar novamente por evidências
idênticas nas próximas execuções, sem guardar a chave. Mudar as evidências,
modelo ou credor invalida a reutilização daquela resposta.

Cada proposta precisa citar um trecho literal de uma fonte permitida. O código
valida o número e a associação ao credor; nomes apenas semelhantes, conflitos
ou recortes de documentos de terceiros continuam para revisão humana. As
propostas e referências ficam em `fila-enriquecida-servidor.json`. A IA não
preenche os campos manuais e não altera a regra de OBS. Imagens e páginas
digitalizadas sem texto ainda precisam de uma etapa própria de OCR; essa
integração processa trechos textuais já encontrados.
