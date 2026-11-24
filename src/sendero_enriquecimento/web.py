from __future__ import annotations

import json
import mimetypes
import os
import re
import threading
import uuid
from datetime import datetime
from email.parser import BytesParser
from email.policy import default
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from .agentscope_analysis import analyze_cessions_with_agentscope, write_fast_review_analysis
from .enrichment import enrich_queue_from_panel
from .gemini import build_reviewer_from_env, load_project_env, test_connection
from .importer import import_targets, slug
from .outputs import create_load_workbooks


PANEL_RELATIVE = "ferramentas/PAINEL SENDERO"
TEMPLATE_NAME = "(XXXXXXXXXX- XXXXXXXXXX)PLANILHA DE CARGA ou ATUALIZAÇÃO.xlsx"
APPROVED_RELATIVE = "originacao/3. TECNOLOGIA E ENRIQUECIMENTO/ORIGINAÇÃO 5.0/ENRIQUECIMENTO/APROVADAS"
WEB_DIR = Path(__file__).resolve().parent / "web"
PROJECT_DIR = Path(__file__).resolve().parents[2]


load_project_env(PROJECT_DIR)


def _gvfs_share(share: str) -> Path:
    return Path(f"/run/user/{os.getuid()}/gvfs/smb-share:server=10.100.0.3,share={share}")


def _default_panel() -> Path:
    return _gvfs_share(PANEL_RELATIVE)


def _default_template() -> Path:
    candidates = [
        _gvfs_share("originacao")
        / "3. TECNOLOGIA E ENRIQUECIMENTO/ORIGINAÇÃO 5.0/ENRIQUECIMENTO/TEMPLATES"
        / TEMPLATE_NAME,
        Path.home() / "Documentos" / TEMPLATE_NAME,
    ]
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return candidates[0]


def _approved_templates(campaign: str) -> dict[str, Path]:
    """Retorna somente os arquivos finais aprovados usados como templates.

    Esses arquivos são copiados como ponto de partida, mas nunca entram na
    busca de documentos/evidências do enriquecimento.
    """
    approved = _gvfs_share(APPROVED_RELATIVE) / campaign
    if not approved.is_dir():
        return {}
    result: dict[str, Path] = {}
    for path in approved.glob("*.xlsx"):
        if path.name.startswith("~$") or "PLANILHA DE CARGA" not in path.name.upper():
            continue
        stem = path.stem.casefold()
        if "restitui" in stem:
            result["RESTITUIÇÃO"] = path
        elif "trabalh" in stem:
            result["TRABALHISTA"] = path
    return result


MODEL_OPTIONS = {
    "AgentScope + Qwen 3.5 — 4B": ("ollama", "qwen3.5:4b"),
    "AgentScope + Qwen 2.5 — 3B": ("ollama", "qwen2.5:3b"),
    "AgentScope + Hermes 3 — 3B": ("ollama", "hermes3:3b"),
    "Hermes Agent + Qwen 3.5 — 4B": ("hermes_agent", "qwen3.5:4b"),
}


class Job:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.status = "idle"
        self.logs: list[str] = []
        self.result: dict | None = None
        self.error: str | None = None

    def log(self, message: str) -> None:
        with self.lock:
            self.logs.append(f"{datetime.now().strftime('%H:%M:%S')}  {message}")


JOB = Job()


def _save_upload(part, upload_dir: Path) -> Path | None:
    filename = Path(part.get_filename() or "").name
    if not filename:
        return None
    if Path(filename).suffix.lower() not in {".xlsx", ".xls"}:
        raise ValueError("Envie somente arquivos Excel (.xlsx ou .xls).")
    upload_dir.mkdir(parents=True, exist_ok=True)
    destination = upload_dir / filename
    destination.write_bytes(part.get_payload(decode=True) or b"")
    return destination


def _pipeline(fields: dict[str, str], target: Path, case_sheet: Path | None) -> None:
    # A UI web não deve disparar uma inferência local por credor. O serviço
    # oficial AgentScope já expõe o pipeline controlado, que valida as fontes,
    # busca evidências e gera as cópias finais sem sobrecarregar o computador.
    from .agent_service import _run_pipeline

    campaign = fields.get("campaign", "").strip()
    if not campaign:
        raise ValueError("Informe o nome da campanha.")
    try:
        max_results = max(1, int(fields.get("max_results", "100")))
    except ValueError as error:
        raise ValueError("O máximo de evidências deve ser um número inteiro.") from error

    def progress(message: str) -> None:
        JOB.log(message)

    include_analitico = str(fields.get("include_analitico", "")).strip().lower() in {"1", "true", "on", "yes"}
    enable_web_search = str(fields.get("enable_web_search", "")).strip().lower() in {"1", "true", "on", "yes"}
    enable_assertiva = str(fields.get("enable_assertiva", "")).strip().lower() in {"1", "true", "on", "yes"}
    bankrupt_city = str(fields.get("bankrupt_city", "")).strip()
    office = str(fields.get("office", "")).strip()
    assignee = str(fields.get("assignee", "")).strip()
    user_email = str(fields.get("user_email", "")).strip()
    if user_email:
        progress(f"Operador identificado: {user_email}")
    progress("1/3 Importando alvos da campanha…")
    reviewer = build_reviewer_from_env()
    if reviewer:
        progress(
            f"Agente Gemini ativo: {reviewer.model} (limite: {reviewer.max_calls} chamadas) | "
            f"Analítico: {'SIM' if include_analitico else 'NÃO'} | "
            f"Google Search PJ: {'SIM' if enable_web_search else 'NÃO'} | "
            f"Assertiva: {'SIM' if enable_assertiva else 'NÃO'}"
        )
    else:
        progress("Agente Gemini desativado ou sem chave no .env; rodando apenas busca determinística.")
    pipeline = _run_pipeline(str(target), campaign, max_results, progress,
                             map_only=False,
                             case_sheet_path=str(case_sheet) if case_sheet else None,
                             identity_reviewer=reviewer,
                             include_analitico=include_analitico,
                             enable_web_search=enable_web_search,
                             enable_assertiva=enable_assertiva,
                             bankrupt_city=bankrupt_city,
                             office=office,
                             assignee=assignee)
    import_summary = pipeline["import"]
    enrich_summary = pipeline["enrichment"]
    workbook_summary = pipeline["workbooks"]
    JOB.result = {
        "importados": import_summary.get("records_imported", 0),
        "localizados": enrich_summary.get("counts", {}).get("LOCALIZADO", 0),
        "analisados": enrich_summary.get("records", 0),
        "documentos_confirmados": enrich_summary.get('confirmed_identities', 0),
        "documentos_pendentes": enrich_summary.get('pending_identities', 0),
        "descoberta_em_andamento": enrich_summary.get('discovery_deferred', False),
        "planilhas": [str(path) for path in workbook_summary.get("outputs", [])],
        "gemini": enrich_summary.get('gemini'),
        "assertiva": enrich_summary.get('assertiva'),
        "evidencias": str(Path(enrich_summary['source_queue']).parent / 'fila-enriquecida-servidor.json'),
    }


def _start_job(fields: dict[str, str], target: Path, case_sheet: Path | None) -> None:
    with JOB.lock:
        if JOB.status == "running":
            raise RuntimeError("Já existe um enriquecimento em andamento.")
        JOB.status = "running"
        JOB.logs = []
        JOB.result = None
        JOB.error = None
    JOB.log("Enriquecimento completo iniciado")

    def worker() -> None:
        try:
            _pipeline(fields, target, case_sheet)
            with JOB.lock:
                JOB.status = "done"
            JOB.log('Geração concluída; consulte os documentos pendentes no resultado')
        except Exception as error:  # mantém o erro visível na UI
            with JOB.lock:
                JOB.status = "error"
                JOB.error = str(error)
            JOB.log(f"ERRO: {error}")

    threading.Thread(target=worker, daemon=True).start()


def _start_lawyers_only_job(fields: dict[str, str]) -> None:
    campaign = str(fields.get("campaign") or "").strip()
    if not campaign:
        raise ValueError("Informe o nome da campanha.")
    with JOB.lock:
        if JOB.status == "running":
            raise RuntimeError("Já existe uma execução em andamento.")
        JOB.status = "running"
        JOB.logs = []
        JOB.result = None
        JOB.error = None
    JOB.log(f"Busca rápida de advogados iniciada para: {campaign}")

    def worker() -> None:
        try:
            from datetime import date
            from .agent_service import OUTPUT_ROOT, WORKING_ROOT, _default_template
            from .enrichment import _load_polo_lawyers, _name_key
            from .smb_mount import ensure_smb_shares_mounted

            user_email = str(fields.get("user_email") or "").strip()
            if user_email:
                JOB.log(f"Operador identificado: {user_email}")
            office = str(fields.get("office") or "").strip()
            assignee = str(fields.get("assignee") or "").strip()

            campaign_slug = slug(campaign).lower() or "campanha"
            queue_file = WORKING_ROOT / campaign_slug / "fila-enriquecida-servidor.json"
            if not queue_file.is_file():
                raise ValueError(
                    f"Nenhuma fila enriquecida encontrada para '{campaign}'. "
                    "Execute o enriquecimento completo uma vez primeiro."
                )

            smb_roots = ensure_smb_shares_mounted(progress=JOB.log)
            if not smb_roots:
                raise ValueError("Nenhum compartilhamento do servidor SMB montado.")

            JOB.log("1/2 Lendo advogados e OABs nos relatórios de polo da campanha no SMB…")
            by_doc, by_name = _load_polo_lawyers(smb_roots, {campaign})
            JOB.log(f"Fontes de polo indexadas: {len(by_doc)} documentos e {len(by_name)} nomes.")

            def _loose_key(text: str) -> str:
                return " ".join(w for w in _name_key(text).split() if w not in {"de", "da", "do", "das", "dos"})

            by_loose_name: dict[str, list[str]] = {}
            for k, vals in by_name.items():
                lk = _loose_key(k)
                bucket = by_loose_name.setdefault(lk, [])
                for v in vals:
                    if v not in bucket:
                        bucket.append(v)

            payload = json.loads(queue_file.read_text(encoding="utf-8"))
            records = payload.get("records", [])
            updated_count = 0
            for record in records:
                creditor = str(record.get("creditor_name") or "").strip()
                entries: list[str] = list(record.get("polo_lawyers") or [])
                lookup_docs = [re.sub(r"\D", "", str(record.get("cpf_cnpj_confirmed") or ""))]
                lookup_names = [creditor]
                for m in record.get("identity_members") or []:
                    if m.get("cpf_cnpj_confirmed"):
                        lookup_docs.append(re.sub(r"\D", "", str(m["cpf_cnpj_confirmed"])))
                    if m.get("creditor_name"):
                        lookup_names.append(str(m["creditor_name"]))
                for d_key in lookup_docs:
                    for e in by_doc.get(d_key, []):
                        if e not in entries:
                            entries.append(e)
                for n_raw in lookup_names:
                    for e in by_name.get(_name_key(n_raw), []) + by_loose_name.get(_loose_key(n_raw), []):
                        if e not in entries:
                            entries.append(e)
                if entries:
                    record["polo_lawyers"] = entries
                    updated_count += 1

            queue_file.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            JOB.log(f"Advogados atualizados em {updated_count}/{len(records)} credores.")

            template = _default_template()
            if not template.is_file():
                raise ValueError(f"Template estrutural não encontrada: {template}")
            output_dir = OUTPUT_ROOT / campaign_slug
            JOB.log("2/2 Gerando novas planilhas de carga com advogados atualizados…")
            manifest = create_load_workbooks(
                template,
                queue_file,
                output_dir,
                campaign,
                output_date=date.today(),
                office=office,
                assignee=assignee,
            )
            confirmed = sum(bool(r.get("cpf_cnpj_confirmed") or r.get("member_documents_complete")) for r in records)
            JOB.result = {
                "importados": len(records),
                "localizados": len(records),
                "analisados": len(records),
                "documentos_confirmados": confirmed,
                "documentos_pendentes": len(records) - confirmed,
                "descoberta_em_andamento": False,
                "planilhas": [str(path) for path in manifest.get("outputs", [])],
                "gemini": payload.get("summary", {}).get("gemini"),
                "assertiva": payload.get("summary", {}).get("assertiva"),
                "evidencias": str(queue_file),
            }
            with JOB.lock:
                JOB.status = "done"
            JOB.log("Busca de advogados e geração concluídas.")
        except Exception as error:
            with JOB.lock:
                JOB.status = "error"
                JOB.error = str(error)
            JOB.log(f"ERRO: {error}")

    threading.Thread(target=worker, daemon=True).start()


class Handler(BaseHTTPRequestHandler):
    server_version = "SenderoAgentScope/1.0"

    def _send(self, status: int, body: bytes, content_type: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, status: int, payload: dict) -> None:
        self._send(status, json.dumps(payload, ensure_ascii=False).encode(), "application/json; charset=utf-8")

    def do_GET(self) -> None:  # noqa: N802
        path = urlparse(self.path).path
        if path == "/api/config":
            self._json(
                HTTPStatus.OK,
                {
                    "search_roots": [str(path) for path in Path(f"/run/user/{os.getuid()}/gvfs").glob("smb-share:server=10.100.0.3,share=*") if path.is_dir()],
                    "gemini_enabled": os.getenv("GEMINI_ENABLED", "true").strip().lower() in {"1", "true", "yes", "on"},
                    "gemini_configured": bool(os.getenv("GEMINI_API_KEY", "").strip()),
                    "gemini_model": os.getenv("GEMINI_MODEL", "gemini-4-carbon"),
                    "gemini_fallback": os.getenv("GEMINI_FALLBACK_MODEL", "gemini-4-neon,gemini-4-argon"),
                },
            )
            return
        if path == "/api/gemini-test":
            api_key = os.getenv("GEMINI_API_KEY", "").strip()
            if not api_key:
                self._json(HTTPStatus.BAD_REQUEST, {"error": "GEMINI_API_KEY não configurada no .env."})
                return
            try:
                model = os.getenv("GEMINI_MODEL", "gemini-4-carbon").strip()
                allow_fb = os.getenv("GEMINI_FALLBACK_ENABLED", "true").strip().lower() in {"1", "true", "yes", "on"}
                fb_raw = os.getenv("GEMINI_FALLBACK_MODEL", "").strip()
                fb = tuple(x.strip() for x in fb_raw.split(",") if x.strip()) if fb_raw else None
                res = test_connection(api_key, model, allow_fb, fb)
                self._json(HTTPStatus.OK, res)
            except ValueError as error:
                self._json(HTTPStatus.BAD_REQUEST, {"error": str(error)})
            return
        if path == "/api/status":
            with JOB.lock:
                self._json(
                    HTTPStatus.OK,
                    {
                        "status": JOB.status,
                        "logs": list(JOB.logs),
                        "result": JOB.result,
                        "error": JOB.error,
                    },
                )
            return
        asset = "index.html" if path in {"/", ""} else path.removeprefix("/")
        if "/" in asset or asset not in {"index.html", "app.js", "styles.css"}:
            self._send(HTTPStatus.NOT_FOUND, b"Not found", "text/plain; charset=utf-8")
            return
        file_path = WEB_DIR / asset
        if not file_path.is_file():
            self._send(HTTPStatus.NOT_FOUND, b"Not found", "text/plain; charset=utf-8")
            return
        self._send(HTTPStatus.OK, file_path.read_bytes(), mimetypes.guess_type(file_path.name)[0] or "application/octet-stream")

    def do_POST(self) -> None:  # noqa: N802
        route = urlparse(self.path).path
        if route == "/api/auth/login":
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length)
            try:
                body = json.loads(raw.decode("utf-8") or "{}")
            except (UnicodeDecodeError, ValueError):
                self._json(HTTPStatus.BAD_REQUEST, {"error": "Payload JSON inválido."})
                return
            email = str(body.get("email") or "").strip().lower()
            if not email:
                self._json(HTTPStatus.BAD_REQUEST, {"error": "Informe o seu e-mail corporativo."})
                return
            if not email.endswith("@senderoinvest.com.br"):
                self._json(HTTPStatus.BAD_REQUEST, {"error": "Use um e-mail corporativo @senderoinvest.com.br."})
                self._json(HTTPStatus.BAD_REQUEST, {"error": "Acesso não autorizado. Verifique o e-mail informado."})
                return
            local_part = email.split("@", 1)[0]
            if not re.fullmatch(r"[a-z][a-z0-9-]{1,30}\.[a-z][a-z0-9.-]{1,40}", local_part) or ".." in local_part:
                self._json(
                    HTTPStatus.BAD_REQUEST,
                    {"error": "E-mail inválido. Use o padrão nome.sobrenome@senderoinvest.com.br."},
                    {"error": "Acesso não autorizado. Verifique o e-mail informado."},
                )
                return
            display_name = " ".join(part.capitalize() for part in local_part.replace("-", " ").split(".") if part)
            self._json(HTTPStatus.OK, {"ok": True, "email": email, "display_name": display_name})
            return

        if route == "/api/smb-mount":
            from .smb_mount import ensure_smb_shares_mounted
            roots = ensure_smb_shares_mounted()
            self._json(HTTPStatus.OK, {"mounted": [str(r) for r in roots], "count": len(roots)})
            return

        if route == "/api/lawyers-only":
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length)
            try:
                body = json.loads(raw.decode("utf-8") or "{}")
            except (UnicodeDecodeError, ValueError):
                self._json(HTTPStatus.BAD_REQUEST, {"error": "Payload JSON inválido."})
                return
            try:
                _start_lawyers_only_job(body)
            except (RuntimeError, ValueError) as error:
                self._json(HTTPStatus.BAD_REQUEST, {"error": str(error)})
                return
            self._json(HTTPStatus.ACCEPTED, {"status": "running"})
            return

        if route != "/api/run":
            self._json(HTTPStatus.NOT_FOUND, {"error": "Rota não encontrada."})
            return
        content_type = self.headers.get("Content-Type", "")
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length)
        if not content_type.startswith("multipart/form-data"):
            self._json(HTTPStatus.BAD_REQUEST, {"error": "O formulário deve usar multipart/form-data."})
            return
        message = BytesParser(policy=default).parsebytes(
            b"Content-Type: " + content_type.encode() + b"\r\n\r\n" + raw
        )
        fields: dict[str, str] = {}
        parts = {part.get_param("name", header="content-disposition"): part for part in message.iter_parts()}
        for name, part in parts.items():
            if name and not part.get_filename():
                fields[name] = part.get_content()
        try:
            upload_dir = PROJECT_DIR / "data" / "uploads" / uuid.uuid4().hex
            target = _save_upload(parts.get("target_file"), upload_dir) if parts.get("target_file") else None
            case_sheet = _save_upload(parts.get("case_file"), upload_dir) if parts.get("case_file") else None
            if target is None:
                raise ValueError("Selecione a planilha de alvos.")
            _start_job(fields, target, case_sheet)
        except (RuntimeError, ValueError) as error:
            self._json(HTTPStatus.BAD_REQUEST, {"error": str(error)})
            return
        self._json(HTTPStatus.ACCEPTED, {"status": "running"})

    def log_message(self, format: str, *args) -> None:
        return


def main(host: str = "127.0.0.1", port: int = 8765) -> None:
    server = ThreadingHTTPServer((host, port), Handler)
    print(f"AgentScope web UI: http://{host}:{port}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()

