from __future__ import annotations

import csv
import json
import re
import unicodedata
from pathlib import Path
from typing import Any


PROCESS_NUMBER_RE = re.compile(r"\b\d{7}-\d{2}\.\d{4}\.\d\.\d{2}\.\d{4}\b")


def slug(value: str) -> str:
    normalized = unicodedata.normalize("NFKD", value)
    ascii_value = normalized.encode("ascii", "ignore").decode("ascii")
    return re.sub(r"[^A-Z0-9]+", "-", ascii_value.upper()).strip("-")


def _key(value: Any) -> str:
    if value is None:
        return ""
    return re.sub(r"\s+", " ", str(value).replace("\n", " ").strip()).upper()


def _first(row: dict[str, Any], *names: str) -> Any:
    for name in names:
        value = row.get(_key(name))
        if value not in (None, ""):
            return value
    return None


def _canonical_class(value: Any) -> str | None:
    if value in (None, ""):
        return None
    # A classe é um dado da campanha. Não limitamos o domínio a uma lista fixa.
    # Mantemos o texto legível para a saída e usamos slug apenas no nome do arquivo.
    return re.sub(r"\s+", " ", str(value).replace("\n", " ").strip()).upper()


def _case_key(value: Any) -> str:
    if value is None:
        return ""
    return re.sub(r"\s+", " ", str(value).replace("\n", " ").strip()).casefold()


def read_case_sheet(path: Path) -> dict[str, Any]:
    """Lê uma ficha Campo/Resposta/Fonte sem alterar o arquivo."""
    if not path.is_file():
        raise ValueError(f"Ficha do processo não encontrada: {path}")
    from openpyxl import load_workbook

    workbook = load_workbook(path, read_only=True, data_only=True)
    worksheet = workbook.active
    fields: dict[str, dict[str, Any]] = {}
    for row in worksheet.iter_rows(min_row=2, values_only=True):
        values = list(row[:3]) + [None, None, None]
        field, answer, source = values[:3]
        if field in (None, ""):
            continue
        fields[_case_key(field)] = {"value": answer, "source": source}

    process_value = fields.get("número do processo", {}).get("value")
    process_match = PROCESS_NUMBER_RE.search(str(process_value or ""))
    return {
        "source": str(path),
        "process_number": process_match.group(0) if process_match else None,
        "company_name": fields.get("razão social", {}).get("value"),
        "company_document": fields.get("cnpj", {}).get("value"),
        "fields": fields,
    }


def _record(
    row: dict[str, Any],
    source_row: int,
    campaign: str,
    case_metadata: dict[str, Any] | None = None,
) -> dict[str, Any]:
    credit_class = _canonical_class(_first(row, "CLASSE"))
    creditor = _first(row, "CREDORES")
    return {
        "target_id": f"{slug(campaign)}-{slug(credit_class or 'SEM-CLASSE')}-{source_row:04d}",
        "campaign": campaign,
        "case_name": (case_metadata or {}).get("company_name"),
        "case_document": (case_metadata or {}).get("company_document"),
        "source_row": source_row,
        "class": credit_class,
        "creditor_name": str(creditor).strip() if creditor is not None else None,
        "modality": _first(row, "MODALIDADE"),
        "process_strategy": _first(row, "ESTRATÉGIA PROCESSUAL", "ESTRATEGIA PROCESSUAL"),
        "payment_type": _first(row, "TIPO DE PAGAMENTO", "TIPO PAGAMENTO", "MODALIDADE"),
        "qgc_value": _first(row, "VALOR QGC"),
        "receivable_value": _first(row, "VALOR A RECEBER TOTAL DO CREDITO"),
        "proposal_restitution": _first(
            row,
            "PROPOSTA 100% DO CREDITO (restituição) 250% QGC ou 45% a receber",
        ),
        "proposal_labor": _first(
            row,
            "PROPOSTA 90% DO CREDITO (trabalhista) 200% do QGC ou 50% a receber",
        ),
        "lawyers_initial": _first(row, "ADVOGADOS"),
        "process_number": (case_metadata or {}).get("process_number"),
        "case_sheet": (case_metadata or {}).get("source"),
        "document_path": None,
        "enrichment_status": "AGUARDANDO_DOCUMENTOS",
        "review_required": False,
        "evidence": [],
    }


def import_targets(
    source: Path,
    output_dir: Path,
    campaign: str | None = None,
    case_sheet: Path | None = None,
) -> dict[str, Any]:
    from openpyxl import load_workbook

    if not source.is_file():
        raise ValueError(f"Planilha de alvos não encontrada: {source}")
    campaign_name = campaign or source.stem
    case_metadata = read_case_sheet(case_sheet) if case_sheet else {}
    workbook = load_workbook(source, read_only=True, data_only=False)
    worksheet = workbook.active
    header_values = next(worksheet.iter_rows(min_row=1, max_row=1, values_only=True))
    headers = [_key(value) for value in header_values]

    records: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    for source_row, values in enumerate(worksheet.iter_rows(min_row=2, values_only=True), start=2):
        row = dict(zip(headers, values))
        if all(value in (None, "") for value in values):
            continue
        if _first(row, "CREDORES") in (None, ""):
            skipped.append({"source_row": source_row, "reason": "CREDORES vazio"})
            continue
        record = _record(row, source_row, campaign_name, case_metadata)
        if record["class"] is None:
            skipped.append({"source_row": source_row, "reason": "CLASSE não reconhecida"})
            continue
        records.append(record)

    output_dir.mkdir(parents=True, exist_ok=True)
    by_class: dict[str, list[dict[str, Any]]] = {}
    for record in records:
        by_class.setdefault(record["class"], []).append(record)

    for class_name, class_records in by_class.items():
        class_slug = slug(class_name).lower()
        with (output_dir / f"fila-{class_slug}.csv").open("w", encoding="utf-8", newline="") as handle:
            writer = csv.DictWriter(
                handle,
                fieldnames=[
                    "target_id",
                    "campaign",
                    "case_name",
                    "case_document",
                    "source_row",
                    "class",
                    "creditor_name",
                    "modality",
                    "process_strategy",
                    "payment_type",
                    "qgc_value",
                    "receivable_value",
                    "proposal_restitution",
                    "proposal_labor",
                    "lawyers_initial",
                    "process_number",
                    "case_sheet",
                    "document_path",
                    "enrichment_status",
                    "review_required",
                ],
            )
            writer.writeheader()
            writer.writerows({key: value for key, value in record.items() if key != "evidence"} for record in class_records)

    summary = {
        "source": str(source),
        "campaign": campaign_name,
        "case_sheet": case_metadata.get("source"),
        "process_number": case_metadata.get("process_number"),
        "case_name": case_metadata.get("company_name"),
        "case_document": case_metadata.get("company_document"),
        "records_imported": len(records),
        "records_skipped": len(skipped),
        "by_class": {class_name: len(class_records) for class_name, class_records in by_class.items()},
        "files": [f"fila-{slug(class_name).lower()}.csv" for class_name in by_class],
        "skipped": skipped,
    }
    (output_dir / "fila.json").write_text(
        json.dumps({"summary": summary, "records": records}, ensure_ascii=False, indent=2, default=str),
        encoding="utf-8",
    )
    (output_dir / "resumo.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return summary
