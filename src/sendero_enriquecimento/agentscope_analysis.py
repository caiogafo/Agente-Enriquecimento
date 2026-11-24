from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any, Callable

from .enrichment import is_valid_cpf_cnpj
from .gemini import MODELS as GEMINI_MODELS, load_project_env


SYSTEM_PROMPT = """Você é o Analista de Cessões Trabalhistas da Sendero Invest.
Analise somente as evidências fornecidas. Não invente motivos, valores, datas ou
partes. Diferencie fato comprovado, indício e informação ausente. Explique quem
cedeu, quem recebeu o crédito, o motivo somente quando o documento disser isso,
e se existe evidência de pagamento anterior. Cite sempre as páginas."""


def _specialist_snapshot(record: dict[str, Any]) -> dict[str, Any]:
    """Consolida os especialistas determinísticos antes da análise semântica."""
    candidates = [
        str(value) for value in record.get("cpf_cnpj_candidates", [])
        if is_valid_cpf_cnpj(str(value))
    ]
    confirmed = record.get("cpf_cnpj_confirmed")
    if confirmed and is_valid_cpf_cnpj(str(confirmed)):
        candidates = [str(confirmed)]
    lawyers = [str(value) for value in record.get("lawyers", []) if value]
    if record.get("lawyers_initial"):
        lawyers.append(str(record["lawyers_initial"]))
    return {
        "cpf_cnpj": {"value": candidates[0] if len(candidates) == 1 else None, "candidates": list(dict.fromkeys(candidates))},
        "classe": record.get("class"),
        "estrategia_processual": record.get("process_strategy"),
        "tipo_pagamento": record.get("payment_type") or record.get("modality"),
        "valores": {
            "qgc": record.get("qgc_value"),
            "a_receber": record.get("receivable_value"),
            "proposta": record.get("proposal_restitution") or record.get("proposal_labor"),
        },
        "advogados": list(dict.fromkeys(lawyers)),
    }


def _analysis_evidence(record: dict[str, Any]) -> list[dict[str, Any]]:
    """Prioriza poucos trechos relevantes para manter a análise responsiva.

    A fila continua preservando todas as evidências. Aqui reduzimos apenas o
    contexto enviado ao modelo, que antes podia conter 12 trechos longos por
    credor e tornava cada chamada excessivamente lenta.
    """
    evidence = list(record.get("evidence", []))
    terms = ("cess", "ced", "cession", "transfer", "pagamento", "recebimento")
    priority = [
        item for item in evidence
        if any(term in str(item.get("snippet") or "").casefold() for term in terms)
    ]
    selected: list[dict[str, Any]] = []
    seen: set[tuple[Any, Any]] = set()
    for item in priority + evidence:
        key = (item.get("page"), item.get("snippet"))
        if key in seen:
            continue
        seen.add(key)
        selected.append(item)
        if len(selected) >= 6:
            break
    return selected


def _has_cession_evidence(record: dict[str, Any]) -> bool:
    return bool(record.get("reference_assignment") or record.get("assignment_evidence"))


def _resolved_provider_and_model() -> tuple[str, str]:
    load_project_env()
    default_provider = (
        "gemini"
        if os.getenv("GEMINI_ENABLED", "true").strip().lower() in {"1", "true", "yes", "on"}
        and os.getenv("GEMINI_API_KEY", "").strip()
        else "ollama"
    )
    provider = os.getenv("AGENTSCOPE_PROVIDER", default_provider).strip().casefold()
    if provider == "gemini":
        model_name = os.getenv("AGENTSCOPE_MODEL") or os.getenv("GEMINI_MODEL", "gemini-4-carbon")
        if model_name not in GEMINI_MODELS:
            model_name = os.getenv("GEMINI_MODEL", "gemini-4-carbon")
        return provider, model_name
    return provider, os.getenv("AGENTSCOPE_MODEL", "qwen2.5:14b")


def _make_model():
    provider, model_name = _resolved_provider_and_model()
    if provider == "gemini":
        from pydantic import SecretStr
        from agentscope.credential import GeminiCredential
        from agentscope.model import GeminiChatModel

        api_key = os.getenv("GEMINI_API_KEY", "").strip()
        if not api_key:
            raise ValueError("GEMINI_API_KEY não configurada")
        return GeminiChatModel(
            credential=GeminiCredential(api_key=SecretStr(api_key)),
            model=model_name,
            parameters=GeminiChatModel.Parameters(
                max_tokens=int(os.getenv("AGENTSCOPE_MAX_TOKENS", "2048")),
                temperature=0.1,
            ),
            stream=False,
        )
    if provider == "ollama":
        from agentscope.credential import OllamaCredential
        from agentscope.model import OllamaChatModel

        return OllamaChatModel(
            credential=OllamaCredential(host=os.getenv("OLLAMA_HOST")),
            model=model_name,
            parameters=OllamaChatModel.Parameters(
                max_tokens=int(os.getenv("AGENTSCOPE_MAX_TOKENS", "320")),
                thinking_enable=False,
                temperature=0.1,
            ),
            stream=False,
            context_size=int(os.getenv("AGENTSCOPE_CONTEXT_SIZE", "8192")),
        )
    if provider == "openai":
        from pydantic import SecretStr
        from agentscope.credential import OpenAICredential
        from agentscope.model import OpenAIChatModel

        api_key = os.getenv("OPENAI_API_KEY")
        if not api_key:
            raise ValueError("OPENAI_API_KEY não configurada")
        return OpenAIChatModel(
            credential=OpenAICredential(api_key=SecretStr(api_key)),
            model=model_name,
            stream=False,
        )
    raise ValueError("AGENTSCOPE_PROVIDER deve ser 'gemini', 'ollama' ou 'openai'")


def _response_text(response: Any) -> str:
    content = getattr(response, "content", response)
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(
            item.get("text", "") if isinstance(item, dict) else str(item)
            for item in content
        ).strip()
    return str(content)


async def _run(
    records: list[dict[str, Any]],
    progress_callback: Callable[[int, int, str], None] | None = None,
) -> list[dict[str, Any]]:
    from agentscope.agent import Agent
    from agentscope.message import Msg

    agent = Agent(
        name="analista_cessoes_trabalhistas",
        system_prompt=SYSTEM_PROMPT,
        model=_make_model(),
    )
    analyses = []
    for index, record in enumerate(records):
        context = {
            "credor": record.get("creditor_name"),
            "classe": record.get("class"),
            "especialistas": _specialist_snapshot(record),
            "referencia": {
                "cessao": record.get("reference_assignment"),
                "observacao": record.get("reference_observation"),
                "paginas": record.get("reference_pages"),
            },
            "evidencias": [
                {
                    "pagina": item.get("page"),
                    "trecho": str(item.get("snippet") or "")[:700],
                }
                for item in _analysis_evidence(record)
            ],
        }
        prompt = "Analise este registro em português:\n" + json.dumps(
            context, ensure_ascii=False, indent=2
        )
        response = await agent.reply(
            Msg(
                name="user",
                role="user",
                content=[{"type": "text", "text": prompt}],
            )
        )
        analyses.append({
            "target_id": record.get("target_id"),
            "creditor_name": record.get("creditor_name"),
            "analysis": _response_text(response),
            "specialists": _specialist_snapshot(record),
        })
        if progress_callback:
            progress_callback(index + 1, len(records), str(record.get("creditor_name") or ""))
    return analyses


def _run_hermes_agent(prompt: str) -> str:
    """Executa uma análise única pelo Hermes Agent em modo estruturado.

    O Hermes recebe somente o texto/evidências já selecionados pelo crawler;
    não é usado para navegar no servidor nem para executar comandos do fluxo.
    """
    executable = shutil.which("hermes")
    if not executable:
        raise ValueError("Hermes Agent não encontrado no PATH")
    completed = subprocess.run(
        [
            executable,
            "chat",
            "--oneshot",
            "--quiet",
            "--format",
            "stream-json",
            "--safe-mode",
            "--ignore-user-config",
            "--ignore-rules",
            "--model",
            os.getenv("HERMES_MODEL", "qwen3.5:4b"),
            "-q",
            prompt,
        ],
        capture_output=True,
        text=True,
        timeout=600,
        check=False,
    )
    events = []
    for line in completed.stdout.splitlines():
        try:
            events.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    result_events = [event for event in events if event.get("type") == "result"]
    if completed.returncode != 0:
        detail = completed.stderr.strip() or (result_events[-1].get("error") if result_events else "")
        raise ValueError(f"Hermes Agent falhou: {detail or 'erro sem detalhes'}")
    if not result_events:
        raise ValueError("Hermes Agent não retornou um evento de resultado estruturado")
    return str(result_events[-1].get("text") or "").strip()


async def _run_hermes(
    records: list[dict[str, Any]],
    progress_callback: Callable[[int, int, str], None] | None = None,
) -> list[dict[str, Any]]:
    analyses = []
    for index, record in enumerate(records):
        context = {
            "credor": record.get("creditor_name"),
            "classe": record.get("class"),
            "especialistas": _specialist_snapshot(record),
            "referencia": {
                "cessao": record.get("reference_assignment"),
                "observacao": record.get("reference_observation"),
                "paginas": record.get("reference_pages"),
            },
            "evidencias": [
                {
                    "pagina": item.get("page"),
                    "trecho": str(item.get("snippet") or "")[:700],
                }
                for item in _analysis_evidence(record)
            ],
        }
        prompt = SYSTEM_PROMPT + "\n\nAnalise este registro em português:\n" + json.dumps(
            context, ensure_ascii=False, indent=2
        )
        text = await asyncio.to_thread(_run_hermes_agent, prompt)
        analyses.append({
            "target_id": record.get("target_id"),
            "creditor_name": record.get("creditor_name"),
            "analysis": text,
            "specialists": _specialist_snapshot(record),
        })
        if progress_callback:
            progress_callback(index + 1, len(records), str(record.get("creditor_name") or ""))
    return analyses


def analyze_cessions_with_agentscope(
    queue_json: Path,
    output_json: Path,
    creditor_names: list[str] | None = None,
    progress_callback: Callable[[int, int, str], None] | None = None,
) -> dict[str, Any]:
    if not queue_json.is_file():
        raise ValueError(f"Fila não encontrada: {queue_json}")
    payload = json.loads(queue_json.read_text(encoding="utf-8"))
    wanted = {name.casefold() for name in (creditor_names or [])}
    records = [
        record for record in payload.get("records", [])
        if not wanted or str(record.get("creditor_name", "")).casefold() in wanted
    ]
    if not records:
        raise ValueError("Nenhum credor solicitado foi encontrado na fila")
    explicit_selection = bool(creditor_names)
    records_for_model = (
        records
        if explicit_selection
        else [record for record in records if _has_cession_evidence(record)]
    )
    provider, model_name = _resolved_provider_and_model()
    result = {
        "provider": provider,
        "model": model_name,
        "records": len(records),
        "records_sent_to_model": len(records_for_model),
        "records_without_cession_evidence": len(records) - len(records_for_model),
        "analyses": (
            asyncio.run(
                _run_hermes(records_for_model, progress_callback)
                if provider == "hermes_agent"
                else _run(records_for_model, progress_callback)
            )
            if records_for_model
            else []
        ),
    }
    output_json.parent.mkdir(parents=True, exist_ok=True)
    output_json.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    return result


def write_fast_review_analysis(
    queue_json: Path,
    output_json: Path,
    creditor_names: list[str] | None = None,
) -> dict[str, Any]:
    """Gera revisão baseada nas evidências, sem inferência LLM."""
    payload = json.loads(queue_json.read_text(encoding="utf-8"))
    wanted = {name.casefold() for name in (creditor_names or [])}
    records = [
        record for record in payload.get("records", [])
        if not wanted or str(record.get("creditor_name", "")).casefold() in wanted
    ]
    analyses = []
    for record in records:
        pages = sorted({str(item.get("page")) for item in record.get("evidence", []) if item.get("page")})
        analyses.append({
            "target_id": record.get("target_id"),
            "creditor_name": record.get("creditor_name"),
            "analysis": (
                "Modo rápido: evidências localizadas nas páginas "
                f"{', '.join(pages) if pages else 'não identificadas'}. "
                "Revisão humana necessária; nenhuma conclusão foi inferida pelo modelo."
            ),
            "specialists": _specialist_snapshot(record),
        })
    result = {
        "provider": "evidence_only",
        "model": None,
        "records": len(records),
        "records_sent_to_model": 0,
        "records_without_cession_evidence": 0,
        "analyses": analyses,
    }
    output_json.parent.mkdir(parents=True, exist_ok=True)
    output_json.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    return result
