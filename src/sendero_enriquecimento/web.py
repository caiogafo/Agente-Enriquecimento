from __future__ import annotations

import json
import mimetypes
import os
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
from .importer import import_targets, slug
from .outputs import create_load_workbooks


PANEL_RELATIVE = "ferramentas/PAINEL SENDERO"
TEMPLATE_NAME = "(XXXXXXXXXX- XXXXXXXXXX)PLANILHA DE CARGA ou ATUALIZAÇÃO.xlsx"
APPROVED_RELATIVE = "originacao/3. TECNOLOGIA E ENRIQUECIMENTO/ORIGINAÇÃO 5.0/ENRIQUECIMENTO/APROVADAS"
WEB_DIR = Path(__file__).resolve().parent / "web"
PROJECT_DIR = Path.cwd()


def _gvfs_share(share: str) -> Path:
    return Path(f"/run/user/{os.getuid()}/gvfs/smb-share:server=10.100.0.3,share={share}")


def _default_panel() -> Path:
    return _gvfs_share(PANEL_RELATIVE)


def _default_template() -> Path:
    candidates = [
        Path.home() / "Documentos" / TEMPLATE_NAME,
        _gvfs_share("originacao")
        / "3. TECNOLOGIA E ENRIQUECIMENTO/ORIGINAÇÃO 5.0/ENRIQUECIMENTO/TEMPLATES"
        / TEMPLATE_NAME,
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
    campaign = fields.get("campaign", "").strip()
    if not campaign:
        raise ValueError("Informe o nome da campanha.")
    provider, model = MODEL_OPTIONS.get(
        fields.get("model", "AgentScope + Qwen 3.5 — 4B"), MODEL_OPTIONS["AgentScope + Qwen 3.5 — 4B"]
    )
    try:
        max_results = max(1, int(fields.get("max_results", "100")))
    except ValueError as error:
        raise ValueError("O máximo de evidências deve ser um número inteiro.") from error

    campaign_slug = slug(campaign).lower() or "campanha"
    queue_dir = PROJECT_DIR / "data" / "working" / campaign_slug
    output_dir = PROJECT_DIR / "data" / "outputs" / campaign_slug
    panel = _default_panel()
    template = _approved_templates(campaign) or _default_template()

    def progress(message: str) -> None:
        JOB.log(message)

    progress("1/4 Importando alvos da campanha…")
    import_summary = import_targets(target, queue_dir, campaign, case_sheet)
    progress(
        f"1/4 Importação concluída: {import_summary.get('records_imported', 0)} registros."
    )
    progress("2/4 Procurando documentos no Painel Sendero e na Originação…")
    enrich_summary = enrich_queue_from_panel(
        panel,
        queue_dir / "fila.json",
        queue_dir / "fila-enriquecida-servidor.json",
        max_results,
    )
    progress(
        f"2/4 Busca concluída: {enrich_summary.get('counts', {}).get('LOCALIZADO', 0)} localizados."
    )
    os.environ["AGENTSCOPE_PROVIDER"] = provider
    os.environ["AGENTSCOPE_MODEL"] = model
    creditors = [name.strip() for name in fields.get("creditors", "").split(",") if name.strip()]
    if fields.get("fast_mode") == "on" and not creditors:
        progress("3/4 Modo rápido: registrando evidências para revisão humana…")
        agent_summary = write_fast_review_analysis(
            queue_dir / "fila-enriquecida-servidor.json",
            queue_dir / "analise-cessoes-agent.json",
        )
    else:
        progress(f"3/4 Analisando cessões com {fields.get('model', 'AgentScope')}…")
        agent_summary = analyze_cessions_with_agentscope(
            queue_dir / "fila-enriquecida-servidor.json",
            queue_dir / "analise-cessoes-agent.json",
            creditors,
            lambda current, total, creditor: progress(
                f"3/4 Analisando credor {current}/{total}: {creditor}"
            ),
        )
    progress(f"3/4 Análise concluída: {agent_summary.get('records', 0)} registros.")
    progress("4/4 Criando cópias novas das planilhas de carga…")
    workbook_summary = create_load_workbooks(
        template,
        queue_dir / "fila-enriquecida-servidor.json",
        output_dir,
        campaign,
    )
    progress(f"4/4 Geração concluída: {len(workbook_summary.get('outputs', []))} planilhas.")
    JOB.result = {
        "importados": import_summary.get("records_imported", 0),
        "localizados": enrich_summary.get("counts", {}).get("LOCALIZADO", 0),
        "analisados": agent_summary.get("records", 0),
        "planilhas": [str(path) for path in workbook_summary.get("outputs", [])],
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
            JOB.log("Concluído")
        except Exception as error:  # mantém o erro visível na UI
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
                    "panel": str(_default_panel()),
                    "template": str(_default_template()),
                    "models": list(MODEL_OPTIONS),
                },
            )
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
        if urlparse(self.path).path != "/api/run":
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

