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

O acesso ao SMB deve ser montado pelo sistema operacional e exposto ao futuro container como somente leitura. Credenciais, tokens e dados reais não devem ser versionados.

Para buscar em uma rede de documentos grande, informe o número do processo. O filtro é aplicado ao caminho antes da abertura dos arquivos:

```bash
sendero-enriquecimento search-documents \
  /mnt/painel-sendero \
  "Primo Rossi" \
  --process-number 0129114-18.2002.8.26.0100
```
