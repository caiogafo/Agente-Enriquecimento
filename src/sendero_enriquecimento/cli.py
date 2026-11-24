from __future__ import annotations

import argparse
import json
from pathlib import Path

from .document_search import search_documents
from .enrichment import enrich_queue, enrich_queue_from_panel, extract_queue_fields
from .agentscope_analysis import analyze_cessions_with_agentscope
from .gemini import build_reviewer_from_env, load_project_env
from .importer import import_targets
from .outputs import create_load_workbooks

def inspect_workbook(path: Path) -> dict:
    """Lê a estrutura da planilha sem editar o arquivo."""
    try:
        from openpyxl import load_workbook
    except ModuleNotFoundError as error:
        raise SystemExit(
            "Dependência ausente: openpyxl. Execute 'pip install -e .' "
            "após criar e ativar o ambiente virtual."
        ) from error

    workbook = load_workbook(path, read_only=True, data_only=False)
    sheets = []

    for worksheet in workbook.worksheets:
        rows = worksheet.iter_rows(values_only=True)
        first_rows = [list(next(rows, ())) for _ in range(min(3, worksheet.max_row))]
        sheets.append(
            {
                "name": worksheet.title,
                "rows": worksheet.max_row,
                "columns": worksheet.max_column,
                "sample": first_rows,
            }
        )

    return {"file": str(path), "sheets": sheets}


def main() -> None:
    parser = argparse.ArgumentParser(description="Ferramentas do agente Sendero")
    subparsers = parser.add_subparsers(dest="command", required=True)

    subparsers.add_parser("gui", help="abre a interface gráfica local")
    web_parser = subparsers.add_parser("web", help="abre a interface web local")
    web_parser.add_argument("--host", default="127.0.0.1")
    web_parser.add_argument("--port", type=int, default=8765)

    service_parser = subparsers.add_parser(
        "agent-service", help="inicia o serviço oficial AgentScope"
    )
    service_parser.add_argument("--host", default="127.0.0.1")
    service_parser.add_argument("--port", type=int, default=8000)

    inspect_parser = subparsers.add_parser(
        "inspect-workbook", help="inspeciona uma planilha sem modificá-la"
    )
    inspect_parser.add_argument("path", type=Path)

    import_parser = subparsers.add_parser(
        "import-targets", help="importa alvos e cria uma fila de enriquecimento"
    )
    import_parser.add_argument("path", type=Path)
    import_parser.add_argument("--output-dir", type=Path, required=True)
    import_parser.add_argument("--campaign", type=str, default=None)
    import_parser.add_argument(
        "--case-sheet",
        type=Path,
        default=None,
        help="ficha Campo/Resposta/Fonte da falência",
    )

    output_parser = subparsers.add_parser(
        "create-load-workbooks",
        help="cria cópias novas da template, uma por classe",
    )
    output_parser.add_argument("--template", type=Path, required=True)
    output_parser.add_argument("--queue", type=Path, required=True)
    output_parser.add_argument("--output-dir", type=Path, required=True)
    output_parser.add_argument("--campaign", type=str, required=True)
    output_parser.add_argument(
        "--date",
        type=str,
        default=None,
        help="data DD_MM_AAAA; por padrão usa a data atual",
    )

    search_parser = subparsers.add_parser(
        "search-documents", help="pesquisa somente dentro de uma pasta de documentos"
    )
    search_parser.add_argument("root", type=Path)
    search_parser.add_argument("query", type=str)
    search_parser.add_argument("--max-results", type=int, default=20)
    search_parser.add_argument(
        "--process-number",
        type=str,
        default=None,
        help="limita a busca a caminhos que contenham o número do processo",
    )
    search_parser.add_argument(
        "--any-term",
        action="store_true",
        help="aceita páginas que contenham qualquer termo da consulta",
    )

    enrich_parser = subparsers.add_parser(
        "enrich-queue", help="busca cada credor no índice do processo e salva evidências"
    )
    enrich_parser.add_argument("root", type=Path)
    enrich_parser.add_argument("queue", type=Path)
    enrich_parser.add_argument("--output", type=Path, required=True)
    enrich_parser.add_argument("--max-results", type=int, default=10)
    enrich_parser.add_argument("--reference-workbook", type=Path, default=None)

    extract_parser = subparsers.add_parser(
        "extract-queue-fields", help="extrai identificadores e advogados das evidências existentes"
    )
    extract_parser.add_argument("queue", type=Path)
    extract_parser.add_argument("--output", type=Path, required=True)
    extract_parser.add_argument("--reference-workbook", type=Path, default=None)

    panel_parser = subparsers.add_parser(
        "enrich-queue-from-panel",
        help="busca somente nas pastas do Painel que correspondem às campanhas",
    )
    panel_parser.add_argument("panel_root", type=Path)
    panel_parser.add_argument("queue", type=Path)
    panel_parser.add_argument("--output", type=Path, required=True)
    panel_parser.add_argument("--max-results", type=int, default=100)
    panel_parser.add_argument(
        "--reference-workbook",
        type=Path,
        default=None,
        help="planilha de advogados e cessões dentro do Painel Sendero",
    )
    panel_parser.add_argument(
        "--no-gemini",
        action="store_true",
        help="desabilita a revisão por IA Gemini nesta execução",
    )

    agent_parser = subparsers.add_parser(
        "analyze-cessions-agent",
        help="analisa motivos de cessão com o agente AgentScope",
    )
    agent_parser.add_argument("queue", type=Path)
    agent_parser.add_argument("--output", type=Path, required=True)
    agent_parser.add_argument("--creditor", action="append", dest="creditors", default=[])

    load_project_env()
    args = parser.parse_args()
    if args.command == "gui":
        from .gui import main as gui_main
        gui_main()
    elif args.command == "web":
        from .web import main as web_main
        web_main(args.host, args.port)
    elif args.command == "agent-service":
        from .agent_service import main as service_main
        service_main(args.host, args.port)
    elif args.command == "inspect-workbook":
        print(json.dumps(inspect_workbook(args.path), ensure_ascii=False, indent=2, default=str))
    elif args.command == "import-targets":
        try:
            summary = import_targets(
                args.path,
                args.output_dir,
                args.campaign,
                args.case_sheet,
            )
        except (FileNotFoundError, ValueError) as error:
            raise SystemExit(str(error)) from error
        except ModuleNotFoundError as error:
            if error.name == "openpyxl":
                raise SystemExit(
                    "Dependência ausente: openpyxl. Execute 'pip install -e .' "
                    "após criar e ativar o ambiente virtual."
                ) from error
            raise
        print(json.dumps(summary, ensure_ascii=False, indent=2))
    elif args.command == "create-load-workbooks":
        from datetime import datetime

        try:
            output_date = (
                datetime.strptime(args.date, "%d_%m_%Y").date()
                if args.date
                else None
            )
            manifest = create_load_workbooks(
                args.template,
                args.queue,
                args.output_dir,
                args.campaign,
                output_date,
            )
        except (FileExistsError, FileNotFoundError, ValueError) as error:
            raise SystemExit(str(error)) from error
        print(json.dumps(manifest, ensure_ascii=False, indent=2))
    elif args.command == "search-documents":
        try:
            result = search_documents(
                args.root,
                args.query,
                args.max_results,
                args.process_number,
                args.any_term,
            )
        except ModuleNotFoundError as error:
            if error.name == "pypdf":
                raise SystemExit(
                    "Dependência ausente: pypdf. Execute 'pip install -e .' "
                    "após criar e ativar o ambiente virtual."
                ) from error
            raise
        print(json.dumps(result, ensure_ascii=False, indent=2))
    elif args.command == "enrich-queue":
        try:
            result = enrich_queue(
                args.root,
                args.queue,
                args.output,
                args.max_results,
            )
        except (FileNotFoundError, ValueError) as error:
            raise SystemExit(str(error)) from error
        print(json.dumps(result, ensure_ascii=False, indent=2))
    elif args.command == "extract-queue-fields":
        try:
            result = extract_queue_fields(args.queue, args.output, args.reference_workbook)
        except (FileNotFoundError, ValueError) as error:
            raise SystemExit(str(error)) from error
        print(json.dumps(result, ensure_ascii=False, indent=2))
    elif args.command == "enrich-queue-from-panel":
        try:
            reviewer = None if args.no_gemini else build_reviewer_from_env()
            result = enrich_queue_from_panel(
                args.panel_root,
                args.queue,
                args.output,
                args.max_results,
                reference_workbook=args.reference_workbook,
                identity_reviewer=reviewer,
            )
        except (FileNotFoundError, ValueError) as error:
            raise SystemExit(str(error)) from error
        print(json.dumps(result, ensure_ascii=False, indent=2))
    elif args.command == "analyze-cessions-agent":
        try:
            result = analyze_cessions_with_agentscope(
                args.queue,
                args.output,
                args.creditors,
            )
        except (FileNotFoundError, ValueError, ImportError) as error:
            raise SystemExit(str(error)) from error
        print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
