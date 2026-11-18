#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "$0")"

if [[ -f ".env" ]]; then
  set -a
  # shellcheck disable=SC1091
  source ".env"
  set +a
fi

# O AgentScope usa Ollama local quando configurado. O caminho não é obrigatório
# para as demais operações, mas permite abrir a GUI e executar o agente sem
# instalar nada globalmente.
export PATH="/home/caio-gafo/.local/bin:$PATH"

if [[ -x ".venv/bin/python" ]]; then
  PYTHON=".venv/bin/python"
else
  PYTHON="$(command -v python3)"
fi

export PYTHONPATH="$PWD/src${PYTHONPATH:+:$PYTHONPATH}"

if [[ "$#" -eq 0 ]]; then
  exec "$PYTHON" -m sendero_enriquecimento.cli --help
fi

exec "$PYTHON" -m sendero_enriquecimento.cli "$@"
