"""Serviço oficial AgentScope para o pipeline Sendero.

Esta camada fornece o contrato de serviço consumido pela Web UI oficial do
AgentScope. O pipeline de planilhas continua no módulo Sendero e será exposto
por ferramentas controladas nas próximas etapas; aqui ficam a aplicação,
sessões, isolamento de workspace e os tipos de especialistas disponíveis ao
supervisor.
"""

from __future__ import annotations

import asyncio
import json
import os
import threading
import uuid
from datetime import date
from pathlib import Path
from typing import Any

import uvicorn
from fastapi.middleware import Middleware
from fastapi.middleware.cors import CORSMiddleware

from agentscope.app import SubAgentTemplate, create_app
from agentscope.app.message_bus import InMemoryMessageBus
from agentscope.app.storage import RedisStorage
from agentscope.app.workspace_manager import LocalWorkspaceManager
from agentscope.tool import FunctionTool
from agentscope.permission import PermissionBehavior, PermissionDecision

from .enrichment import enrich_queue_from_panel
from .gemini import MODELS as GEMINI_MODELS, build_reviewer_from_env, load_project_env, test_connection
from .importer import import_targets, slug
from .outputs import create_load_workbooks
from .document_search import EXCLUDED_SEARCH_FILENAMES, is_excluded_search_file


PROJECT_ROOT = Path(__file__).resolve().parents[2]
load_project_env(PROJECT_ROOT)
WORKSPACE_ROOT = PROJECT_ROOT / "data" / "agentscope-workspaces"
WORKING_ROOT = PROJECT_ROOT / "data" / "working"
OUTPUT_ROOT = PROJECT_ROOT / "data" / "outputs"
SMB_GVFS_ROOT = Path(f"/run/user/{os.getuid()}/gvfs/smb-share:server=10.100.0.3")
PANEL_ROOT = Path(
    f"/run/user/{os.getuid()}/gvfs/smb-share:server=10.100.0.3,share=ferramentas/PAINEL SENDERO"
)
APPROVED_ROOT = Path(
    f"/run/user/{os.getuid()}/gvfs/smb-share:server=10.100.0.3,share=originacao/3. TECNOLOGIA E ENRIQUECIMENTO/ORIGINAÇÃO 5.0/ENRIQUECIMENTO/APROVADAS"
)
TEMPLATE_NAME = "(XXXXXXXXXX- XXXXXXXXXX)PLANILHA DE CARGA ou ATUALIZAÇÃO.xlsx"

_JOBS: dict[str, dict[str, Any]] = {}
_JOBS_LOCK = threading.Lock()


def _safe_path(raw: str, *, allow_approved: bool = True, search_only: bool = False) -> Path:
    """Resolve paths accepted by tools; search paths are strictly restricted to SMB 10.100.0.3."""
    path = Path(raw).expanduser().resolve()
    if is_excluded_search_file(path):
        raise ValueError("Arquivo proibido não pode ser usado como fonte de busca/importação")
    smb_shares = [p.resolve() for p in Path(f"/run/user/{os.getuid()}/gvfs").glob("smb-share:server=10.100.0.3,share=*") if p.is_dir()]
    allowed = list(smb_shares)
    if not search_only:
        allowed.append((PROJECT_ROOT / "data").resolve())
    if not any(path == root or root in path.parents for root in allowed):
        raise ValueError("Caminho fora das áreas autorizadas do Sendero")
    if not allow_approved and (path == APPROVED_ROOT or APPROVED_ROOT in path.parents):
        raise ValueError("APROVADAS não pode ser usada neste contexto")
    return path


def _approved_templates(campaign: str) -> dict[str, Path]:
    result: dict[str, Path] = {}
    folder = APPROVED_ROOT / campaign
    if not folder.is_dir():
        return result
    for path in folder.glob("*.xlsx"):
        name = path.name.casefold()
        if "planilha de carga" not in name or path.name.startswith("~$"):
            continue
        if "restitui" in name:
            result["RESTITUIÇÃO"] = path
        elif "trabalh" in name:
            result["TRABALHISTA"] = path
    return result


def _default_template() -> Path:
    candidates = [
        Path(
            f"/run/user/{os.getuid()}/gvfs/smb-share:server=10.100.0.3,share=originacao"
        ) / "3. TECNOLOGIA E ENRIQUECIMENTO/ORIGINAÇÃO 5.0/ENRIQUECIMENTO/TEMPLATES" / TEMPLATE_NAME,
        Path.home() / "Documentos" / TEMPLATE_NAME,
    ]
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return candidates[0]


def _job_snapshot(job_id: str) -> dict[str, Any]:
    with _JOBS_LOCK:
        job = _JOBS.get(job_id)
        if not job:
            raise ValueError(f"Job não encontrado: {job_id}")
        return dict(job)


def _start_job(label: str, work) -> str:
    job_id = uuid.uuid4().hex[:12]
    with _JOBS_LOCK:
        _JOBS[job_id] = {"job_id": job_id, "label": label, "status": "running", "logs": []}

    def runner() -> None:
        try:
            result = work(lambda message: _append_job_log(job_id, message))
            with _JOBS_LOCK:
                _JOBS[job_id].update(status="completed", result=result)
        except Exception as error:
            with _JOBS_LOCK:
                _JOBS[job_id].update(status="failed", error=str(error))

    threading.Thread(target=runner, name=f"sendero-job-{job_id}", daemon=True).start()
    return job_id


def _append_job_log(job_id: str, message: str) -> None:
    with _JOBS_LOCK:
        _JOBS[job_id]["logs"].append(message)


def _run_pipeline(source_path: str, campaign: str, max_results: int, log, map_only: bool = False,
                  case_sheet_path: str | None = None, identity_reviewer=None,
                  include_analitico: bool = False, enable_web_search: bool = False,
                  enable_assertiva: bool = False, bankrupt_city: str = "",
                  office: str = "", assignee: str = "") -> dict[str, Any]:
    source = _safe_path(source_path)
    campaign_slug = slug(campaign).lower() or "campanha"
    queue_dir = WORKING_ROOT / campaign_slug
    output_dir = OUTPUT_ROOT / campaign_slug
    log("1/3 Importando alvos")
    imported = import_targets(source, queue_dir, campaign,
                              case_sheet=_safe_path(case_sheet_path) if case_sheet_path else None)
    log(f"1/3 Importação concluída: {imported['records_imported']} registros")
    log("2/3 Buscando evidências no Painel Sendero e na Originação")
    enriched = enrich_queue_from_panel(
        PANEL_ROOT,
        queue_dir / "fila.json",
        queue_dir / "fila-enriquecida-servidor.json",
        max_results=max_results,
        progress=log,
        map_only=map_only,
        identity_reviewer=identity_reviewer,
        include_analitico=include_analitico,
        enable_web_search=enable_web_search,
        enable_assertiva=enable_assertiva,
        bankrupt_city=bankrupt_city,
    )
    log(f"2/3 Busca concluída: {enriched['counts'].get('LOCALIZADO', 0)} localizados")
    log(f"2/3 CPF/CNPJ confirmados: {enriched['confirmed_identities']}; pendentes: {enriched['pending_identities']}")
    if identity_reviewer:
        log(f"Gemini: {identity_reviewer.calls} análises solicitadas; {identity_reviewer.stats['proposed']} propostas com evidência; {identity_reviewer.stats['errors']} erros")
    template = _default_template()
    if not template.is_file():
        raise ValueError(f"Template estrutural não encontrada: {template}")
    log("3/3 Gerando cópias novas das planilhas de carga")
    manifest = create_load_workbooks(
        template,
        queue_dir / "fila-enriquecida-servidor.json",
        output_dir,
        campaign,
        output_date=date.today(),
        office=office,
        assignee=assignee,
    )
    log(f"3/3 Geração concluída: {len(manifest['outputs'])} planilhas")
    return {"import": imported, "enrichment": enriched, "workbooks": manifest}


async def _sendero_tools(user_id: str, agent_id: str, session_id: str) -> list[FunctionTool]:
    async def iniciar_pipeline(source_path: str, campaign: str, max_results: int = 100) -> dict[str, Any]:
        """Inicia importação, busca de evidências permitidas no SMB e geração das planilhas finais."""
        if max_results < 1 or max_results > 1000:
            raise ValueError("max_results deve estar entre 1 e 1000")
        reviewer = build_reviewer_from_env()
        job_id = _start_job(
            "pipeline_sendero",
            lambda log: _run_pipeline(source_path, campaign, max_results, log, identity_reviewer=reviewer),
        )
        return {"job_id": job_id, "status": "running", "message": "Pipeline iniciado; use consultar_status_sendero."}

    async def testar_gemini_sendero(model: str | None = None) -> dict[str, Any]:
        """Testa a conectividade e permissão do modelo Gemini configurado no .env sem expor a chave."""
        load_project_env(PROJECT_ROOT)
        api_key = os.getenv("GEMINI_API_KEY", "").strip()
        if not api_key:
            return {"status": "missing_key", "message": "GEMINI_API_KEY não configurada no .env."}
        selected = (model or os.getenv("GEMINI_MODEL", GEMINI_MODELS[0])).strip()
        allow_fallback = os.getenv("GEMINI_FALLBACK_ENABLED", "true").strip().lower() in {"1", "true", "yes", "on"}
        fallback_raw = os.getenv("GEMINI_FALLBACK_MODEL", "").strip()
        fallback_models = tuple(x.strip() for x in fallback_raw.split(",") if x.strip()) if fallback_raw else None
        return await asyncio.to_thread(test_connection, api_key, selected, allow_fallback, fallback_models)

    async def consultar_status_sendero(job_id: str) -> dict[str, Any]:
        """Consulta status, logs e resultado de um job Sendero iniciado pela sessão."""
        return _job_snapshot(job_id)

    async def listar_fontes_sendero(campaign: str = "BANCO CREFISUL") -> dict[str, Any]:
        """Lista fontes e mapa de localizações, sem executar nova varredura."""
        from .source_map import import_maps, source_files
        map_path = WORKING_ROOT / 'mapa-fontes.sqlite'
        import_maps(map_path, WORKING_ROOT)
        return {
            "panel_root": str(PANEL_ROOT),
            "approved_templates_root": str(APPROVED_ROOT),
            "approved_is_search_source": True,
            "excluded_search_files": sorted(EXCLUDED_SEARCH_FILENAMES),
            "working_root": str(WORKING_ROOT),
            "output_root": str(OUTPUT_ROOT),
            "identity_source_map": str(map_path),
            "scope": 'geral; compartilhado entre todas as campanhas',
            "priority_sources": [str(path) for path in source_files(map_path)],
        }

    async def consultar_fontes_identidade_sendero(creditor_name: str, campaign: str = "BANCO CREFISUL") -> dict[str, Any]:
        """Localiza arquivo/aba/célula ou página OCR para direcionar a leitura original.

        Não confirma identidade por semelhança nem copia CPF do mapa.
        """
        from .source_map import import_maps, locations
        database = WORKING_ROOT / 'mapa-fontes.sqlite'
        import_maps(database, WORKING_ROOT)
        routes = locations(database, creditor_name, slug(campaign).lower())
        for route in routes:
            indexed = Path(route['file']).suffix.casefold() == '.sqlite'
            route['index_page' if indexed else 'row'] = route['page']
            if indexed:
                route['sql_table'] = 'paginas'
        return {"status": "localizado" if routes else "sem_localizador_confirmado",
                "requires_original_read": True,
                "locations": routes}

    permission = PermissionDecision(
        behavior=PermissionBehavior.ALLOW,
        message="Ferramenta interna controlada do pipeline Sendero.",
    )
    return [
        FunctionTool(iniciar_pipeline, name="iniciar_pipeline_sendero", is_concurrency_safe=False, permission=permission),
        FunctionTool(consultar_status_sendero, name="consultar_status_sendero", is_read_only=True, permission=permission),
        FunctionTool(listar_fontes_sendero, name="listar_fontes_sendero", is_read_only=True, permission=permission),
        FunctionTool(consultar_fontes_identidade_sendero, name="consultar_fontes_identidade_sendero", is_read_only=True, permission=permission),
        FunctionTool(testar_gemini_sendero, name="testar_gemini_sendero", is_read_only=True, permission=permission),
    ]


SPECIALIST_TEMPLATES = [
    SubAgentTemplate(
        type="cpf_cnpj",
        description="Valida e reconcilia CPF/CNPJ usando somente evidências permitidas.",
        system_prompt_template=(
            "Você é o especialista CPF/CNPJ da equipe {team_name}. "
            "Trabalhe apenas com os documentos fornecidos, valide os dígitos "
            "e informe a origem de cada identificador. Nunca invente dados."
            " Primeiro consulte consultar_fontes_identidade_sendero para localizar "
            "arquivo, aba, célula ou página do índice. Releia a origem antes de "
            "confirmar o CPF/CNPJ. Nome aproximado é pista de pesquisa, não confirmação."
        ),
    ),
    SubAgentTemplate(
        type="classe",
        description="Identifica e normaliza a classe do crédito.",
        system_prompt_template=(
            "Você é o especialista de classe da equipe {team_name}. "
            "Classifique somente com base nas evidências fornecidas e marque "
            "qualquer incerteza."
        ),
    ),
    SubAgentTemplate(
        type="estrategia_processual",
        description="Determina a estratégia processual documentada.",
        system_prompt_template=(
            "Você é o especialista de estratégia processual da equipe {team_name}. "
            "Diferencie homologação, procuração e ausência de informação; cite a evidência."
        ),
    ),
    SubAgentTemplate(
        type="tipo_pagamento",
        description="Identifica o tipo de pagamento documentado.",
        system_prompt_template=(
            "Você é o especialista de tipo de pagamento da equipe {team_name}. "
            "Não deduza modalidade sem documento e registre a fonte."
        ),
    ),
    SubAgentTemplate(
        type="valores",
        description="Extrai e confere valores monetários sem alterar precisão.",
        system_prompt_template=(
            "Você é o especialista de valores da equipe {team_name}. "
            "Extraia valores com moeda, campo, página e precisão original."
        ),
    ),
    SubAgentTemplate(
        type="advogados_oab",
        description="Localiza advogados e OABs com evidência documental.",
        system_prompt_template=(
            "Você é o especialista de advogados e OAB da equipe {team_name}. "
            "Só retorne nome e OAB quando houver evidência; caso contrário deixe ausente."
        ),
    ),
]


def _cors_origins() -> list[str]:
    raw = os.getenv(
        "SENDERO_AGENT_CORS_ORIGINS",
        "http://localhost:5173,http://127.0.0.1:5173",
    )
    return [origin.strip() for origin in raw.split(",") if origin.strip()]


def create_sendero_app():
    """Cria a aplicação compatível com a UI oficial do AgentScope."""
    redis = RedisStorage(
        host=os.getenv("AGENTSCOPE_REDIS_HOST", "localhost"),
        port=int(os.getenv("AGENTSCOPE_REDIS_PORT", "6379")),
        db=int(os.getenv("AGENTSCOPE_REDIS_DB", "0")),
        password=os.getenv("AGENTSCOPE_REDIS_PASSWORD") or None,
    )
    return create_app(
        storage=redis,
        message_bus=InMemoryMessageBus(),
        workspace_manager=LocalWorkspaceManager(
            basedir=str(WORKSPACE_ROOT),
        ),
        custom_subagent_templates=SPECIALIST_TEMPLATES,
        extra_agent_tools=_sendero_tools,
        extra_middlewares=[
            Middleware(
                CORSMiddleware,
                allow_origins=_cors_origins(),
                allow_credentials=True,
                allow_methods=["*"],
                allow_headers=["*"],
            ),
        ],
        title="Sendero AgentScope",
    )


app = create_sendero_app()


def main(host: str = "127.0.0.1", port: int = 8000) -> None:
    """Inicia o serviço HTTP consumido pela Web UI oficial."""
    uvicorn.run(app, host=host, port=port)


if __name__ == "__main__":
    main(
        os.getenv("SENDERO_AGENT_HOST", "127.0.0.1"),
        int(os.getenv("SENDERO_AGENT_PORT", "8000")),
    )
