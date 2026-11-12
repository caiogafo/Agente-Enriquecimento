from __future__ import annotations

import argparse
import json
from pathlib import Path

from .document_search import search_documents
from .importer import import_targets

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

    args = parser.parse_args()
    if args.command == "inspect-workbook":
        print(json.dumps(inspect_workbook(args.path), ensure_ascii=False, indent=2, default=str))
    elif args.command == "import-targets":
        try:
            summary = import_targets(args.path, args.output_dir, args.campaign)
        except ModuleNotFoundError as error:
            if error.name == "openpyxl":
                raise SystemExit(
                    "Dependência ausente: openpyxl. Execute 'pip install -e .' "
                    "após criar e ativar o ambiente virtual."
                ) from error
            raise
        print(json.dumps(summary, ensure_ascii=False, indent=2))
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


if __name__ == "__main__":
    main()
