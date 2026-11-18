from __future__ import annotations

import json
import copy
import re
import shutil
import zipfile
import xml.etree.ElementTree as ET
from datetime import date
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
from typing import Any, Mapping

from .enrichment import is_valid_cpf_cnpj
from .importer import slug


def _filename_part(value: str) -> str:
    return re.sub(r"\s+", " ", str(value).strip()).upper()


def _reference_lawyer_entries(lawyers: Any, oab: Any) -> list[str]:
    names = [
        re.sub(r"^advogado\(a\):\s*", "", part, flags=re.IGNORECASE).strip(" ;/—-")
        for part in re.split(r"\s*;\s*", str(lawyers or ""))
        if part.strip(" ;/—-")
    ]
    oabs = [part.strip(" ;/—-") for part in re.split(r"\s*;\s*", str(oab or "")) if part.strip(" ;/—-")]
    if not names or names == ["—"]:
        return []
    if len(names) == len(oabs):
        return [f"{name} - OAB/SP {number}" for name, number in zip(names, oabs)]
    if oabs:
        return [f"{name} - OAB/SP {', '.join(oabs)}" for name in names]
    return names


STATUS_VALUE = "ATENDENTES - INCIAR ABORDAGEM"


def _unique_valid_identifiers(records: list[dict[str, Any]]) -> set[str]:
    occurrences: dict[str, set[int]] = {}
    for index, record in enumerate(records):
        values = set()
        for value in [record.get("reference_cpf_cnpj"), record.get("cpf_cnpj_confirmed")]:
            if value and is_valid_cpf_cnpj(str(value)):
                values.add(re.sub(r"\D", "", str(value)))
        values.update(
            re.sub(r"\D", "", str(value))
            for value in record.get("cpf_cnpj_candidates", [])
            if is_valid_cpf_cnpj(str(value))
        )
        for value in values:
            occurrences.setdefault(value, set()).add(index)
    return {value for value, indexes in occurrences.items() if len(indexes) == 1}


MAIN_NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
ET.register_namespace("", MAIN_NS)


def _money(value: Any) -> Decimal | None:
    if value in (None, ""):
        return None
    try:
        return Decimal(str(value)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    except (InvalidOperation, ValueError):
        return None


def _proposal(record: dict[str, Any]) -> Decimal | None:
    # As planilhas de carga de referência usam 45% do valor a receber para
    # ambas as classes. O cálculo é feito aqui para não transportar fórmulas
    # com referências às linhas da planilha de alvos.
    receivable = _money(record.get("receivable_value"))
    return (receivable * Decimal("0.45")).quantize(
        Decimal("0.01"), rounding=ROUND_HALF_UP
    ) if receivable is not None else None


def _set_cell_value(cell: ET.Element, value: Any) -> None:
    for child in list(cell):
        cell.remove(child)
    cell.attrib.pop("t", None)
    if value in (None, ""):
        return
    if isinstance(value, Decimal):
        value = format(value, "f")
        ET.SubElement(cell, f"{{{MAIN_NS}}}v").text = value
        return
    cell.set("t", "inlineStr")
    inline = ET.SubElement(cell, f"{{{MAIN_NS}}}is")
    ET.SubElement(inline, f"{{{MAIN_NS}}}t").text = str(value)


def _populate_copy(path: Path, records: list[dict[str, Any]], campaign: str) -> None:
    """Preenche a primeira aba sem regravar os demais XMLs do XLSX."""
    with zipfile.ZipFile(path, "r") as source:
        parts = {name: source.read(name) for name in source.namelist()}

    sheet_name = "xl/worksheets/sheet1.xml"
    root = ET.fromstring(parts[sheet_name])
    ns = {"m": MAIN_NS}
    rows = root.findall(".//m:sheetData/m:row", ns)
    row_by_number = {int(row.attrib["r"]): row for row in rows}
    data_rows = [number for number, row in row_by_number.items() if number >= 4 and row.findall("m:c", ns)]
    last_data_row = max(data_rows, default=3)
    required_last_row = 3 + len(records)
    if required_last_row > last_data_row:
        source_row = row_by_number[last_data_row]
        for number in range(last_data_row + 1, required_last_row + 1):
            new_row = copy.deepcopy(source_row)
            new_row.set("r", str(number))
            for cell in new_row.findall("m:c", ns):
                column = re.match(r"[A-Z]+", cell.attrib.get("r", ""))
                if not column:
                    continue
                cell.set("r", f"{column.group(0)}{number}")
                for child in list(cell):
                    cell.remove(child)
                cell.attrib.pop("t", None)
            root.find(".//m:sheetData", ns).append(new_row)
            row_by_number[number] = new_row
        dimension = root.find("m:dimension", ns)
        if dimension is not None:
            match = re.match(r"([A-Z]+\d+):([A-Z]+)\d+", dimension.attrib.get("ref", ""))
            if match:
                dimension.set("ref", f"{match.group(1)}:{match.group(2)}{required_last_row}")

    columns = {
        "B": _filename_part(campaign) + " - {class}",
        "D": "FALENCIA",
        "F": "creditor_name",
        "H": "class",
        "M": "process_strategy",
        "N": "payment_type",
        "G": "cpf_cnpj",
        "Q": "qgc_value",
        "S": "receivable_value",
        "T": "proposal",
        "U": "proposal",
        "AU": "obs",
        "AN": "situacao",
    }
    unique_identifiers = _unique_valid_identifiers(records)
    for offset, record in enumerate(records, start=4):
        row = row_by_number[offset]
        cells = {cell.attrib["r"][:-len(str(offset))]: cell for cell in row.findall("m:c", ns)}
        for column, source_key in columns.items():
            cell = cells.get(column)
            if cell is None:
                continue
            if column == "B":
                value = source_key.replace("{class}", _filename_part(record["class"]))
            elif column == "D":
                value = "FALENCIA"
            elif column == "AN":
                value = STATUS_VALUE
            elif column == "G":
                # Candidatos extraídos de OCR não são confirmação de identidade.
                # O campo só será preenchido após validação humana explícita.
                candidate = record.get("reference_cpf_cnpj") or record.get("cpf_cnpj_confirmed")
                if not candidate:
                    valid_candidates = [
                        item for item in record.get("cpf_cnpj_candidates", [])
                        if is_valid_cpf_cnpj(str(item))
                    ]
                    candidate = valid_candidates[0] if len(valid_candidates) == 1 else None
                normalized = re.sub(r"\D", "", str(candidate or ""))
                value = candidate if normalized in unique_identifiers else None
            elif column == "AU":
                lawyers: list[str] = []
                for lawyer in record.get("lawyers", []):
                    if lawyer and lawyer not in lawyers:
                        lawyers.append(str(lawyer))
                if record.get("reference_lawyers"):
                    for lawyer_note in _reference_lawyer_entries(
                        record.get("reference_lawyers"), record.get("reference_oab")
                    ):
                        if lawyer_note not in lawyers:
                            lawyers.append(lawyer_note)
                value = "; ".join(lawyers) if lawyers else None
            elif column == "M":
                value = record.get("process_strategy") or record.get("modality")
            elif column == "N":
                value = record.get("payment_type") or record.get("modality")
            elif source_key == "proposal":
                value = _proposal(record)
            elif column in {"Q", "S"}:
                value = _money(record.get(source_key))
            else:
                value = record.get(source_key)
                if column in {"M", "N"} and value:
                    value = str(value).strip().capitalize()
            _set_cell_value(cell, value)

    parts[sheet_name] = ET.tostring(root, encoding="utf-8", xml_declaration=True)
    temporary = path.with_name(f".{path.name}.tmp")
    with zipfile.ZipFile(temporary, "w", compression=zipfile.ZIP_DEFLATED) as target:
        for name, content in parts.items():
            target.writestr(name, content)
    temporary.replace(path)


def create_load_workbooks(
    template: Path | Mapping[str, Path],
    queue_json: Path,
    output_dir: Path,
    campaign: str,
    output_date: date | None = None,
) -> dict[str, Any]:
    """Cria cópias novas da template, sem editar ou sobrescrever a original."""
    if isinstance(template, Path):
        if not template.is_file():
            raise ValueError(f"Template não encontrada: {template}")
    elif not template:
        raise ValueError("Nenhuma template de resultado foi configurada")
    else:
        missing = [str(path) for path in template.values() if not path.is_file()]
        if missing:
            raise ValueError("Templates não encontradas: " + ", ".join(missing))
    if not queue_json.is_file():
        raise ValueError(f"Fila não encontrada: {queue_json}")

    payload = json.loads(queue_json.read_text(encoding="utf-8"))
    records = payload.get("records", [])
    classes = sorted({record.get("class") for record in records if record.get("class")})
    if not classes:
        raise ValueError("A fila não contém classes para gerar planilhas")

    output_dir.mkdir(parents=True, exist_ok=True)
    stamp = (output_date or date.today()).strftime("%d_%m_%Y")
    outputs: list[str] = []
    for class_name in classes:
        if isinstance(template, Path):
            class_template = template
        else:
            class_key = re.sub(r"[^a-z0-9]+", " ", str(class_name).casefold()).strip()
            class_template = next(
                (path for key, path in template.items() if re.sub(r"[^a-z0-9]+", " ", str(key).casefold()).strip() == class_key),
                None,
            )
            if class_template is None:
                raise ValueError(f"Nenhuma template de resultado para a classe: {class_name}")
        filename = f"({_filename_part(campaign)} - {_filename_part(class_name)}) PLANILHA DE CARGA {stamp}.xlsx"
        destination = output_dir / filename
        if destination.exists():
            raise FileExistsError(
                f"A planilha já existe e não será sobrescrita: {destination}"
            )
        class_records = [record for record in records if record.get("class") == class_name]
        shutil.copy2(class_template, destination)
        _populate_copy(destination, class_records, campaign)
        outputs.append(str(destination))

    manifest = {
        "template": {key: str(path) for key, path in template.items()} if isinstance(template, Mapping) else str(template),
        "queue": str(queue_json),
        "campaign": campaign,
        "type": "PLANILHA DE CARGA",
        "outputs": outputs,
        "records_by_class": {
            class_name: sum(1 for record in records if record.get("class") == class_name)
            for class_name in classes
        },
    }
    (output_dir / "manifesto-carga.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return manifest
