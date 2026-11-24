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

from .enrichment import is_valid_cpf_cnpj, _name_key
from .importer import slug


def _filename_part(value: str) -> str:
    return re.sub(r"\s+", " ", str(value).strip()).upper()


def _format_cpf_cnpj(value: str) -> str:
    digits = re.sub(r"\D", "", str(value or ""))
    if len(digits) == 11:
        return f"{digits[:3]}.{digits[3:6]}.{digits[6:9]}-{digits[9:]}"
    if len(digits) == 14:
        return f"{digits[:2]}.{digits[2:5]}.{digits[5:8]}/{digits[8:12]}-{digits[12:]}"
    return str(value or "").strip()


_EXCLUDED_LAWYER_RE = re.compile(
    r"\b(?:s[ií]ndic[oa]|da\s+falida|massa\s+falida|administrador(?:a)?\s+judicial|"
    r"manuel\s+antonio\s+angulo\s+lopez|celso\s+manoel\s+fachada)\b",
    re.IGNORECASE,
)


def _clean_lawyer_entry(raw: str) -> str | None:
    text = re.sub(r"\s+", " ", str(raw or "")).strip(" ;/—-")
    if not text or text in {"—", "-", "N/A"}:
        return None
    if _EXCLUDED_LAWYER_RE.search(text):
        return None
    # Remove prefixos cortados de OCR (ex.: "da Clio: ", "s (OAB/SP soc. 25.024): ", "S: ")
    text = re.sub(r"^[a-z]{1,3}\s*\([^)]*\)\s*:\s*", "", text)
    text = re.sub(r"^[A-Z]{1,2}\s*:\s*", "", text)
    text = re.sub(r"^(?:da|do|de)\s+[A-Za-zÀ-ÿ]+:\s*", "", text)
    text = re.sub(r"^advogad[oa]\(a\):\s*", "", text, flags=re.IGNORECASE).strip(" ;/—-")
    text = re.sub(r"^advogad[oa]:\s*", "", text, flags=re.IGNORECASE).strip(" ;/—-")
    if not text or len(text) < 4 or _EXCLUDED_LAWYER_RE.search(text):
        return None
    return f"Advogado(a): {text}"


def _reference_lawyer_entries(lawyers: Any, oab: Any) -> list[str]:
    names = [
        re.sub(r"^advogad[oa](?:\(a\))?:\s*", "", part, flags=re.IGNORECASE).strip(" ;/—-")
        for part in re.split(r"\s*[;\n]\s*", str(lawyers or ""))
        if part.strip(" ;/—-")
    ]
    oabs = [part.strip(" ;/—-") for part in re.split(r"\s*[;\n]\s*", str(oab or "")) if part.strip(" ;/—-")]
    if not names or names == ["—"]:
        return []
    entries: list[str] = []
    if len(names) == len(oabs):
        for name, number in zip(names, oabs):
            if "oab" in name.casefold():
                entries.append(f"Advogado(a): {name}")
            else:
                entries.append(f"Advogado(a): {name} - OAB/SP {number}")
    elif oabs:
        for name in names:
            if "oab" in name.casefold():
                entries.append(f"Advogado(a): {name}")
            else:
                entries.append(f"Advogado(a): {name} - OAB/SP {', '.join(oabs)}")
    else:
        for name in names:
            entries.append(f"Advogado(a): {name}")
    return entries


STATUS_VALUE = "ATENDENTES - INICIAR ABORDAGENS"


def _record_identifiers(record: dict[str, Any], index: int) -> list[tuple[str, str]]:
    confirmed = record.get("cpf_cnpj_confirmed")
    if confirmed and is_valid_cpf_cnpj(str(confirmed)):
        owner = _name_key(record.get("creditor_name") or index)
        return [(owner, re.sub(r"\D", "", str(confirmed)))]
    if record.get("member_documents_complete") and record.get("identity_members"):
        items: list[tuple[str, str]] = []
        for m_idx, member in enumerate(record["identity_members"]):
            m_doc = member.get("cpf_cnpj_confirmed")
            if not m_doc or not is_valid_cpf_cnpj(str(m_doc)):
                return []
            owner = _name_key(member.get("creditor_name") or f"{index}-{m_idx}")
            items.append((owner, re.sub(r"\D", "", str(m_doc))))
        return items
    return []


def _unique_valid_identifiers(records: list[dict[str, Any]]) -> set[str]:
    occurrences: dict[str, set[str]] = {}
    for index, record in enumerate(records):
        for owner, digits in _record_identifiers(record, index):
            occurrences.setdefault(digits, set()).add(owner)
    return {value for value, owners in occurrences.items() if len(owners) == 1}


def _exported_identifier(record: dict[str, Any], allowed_identifiers: set[str]) -> str | None:
    candidate = record.get("cpf_cnpj_confirmed")
    if candidate:
        normalized = re.sub(r"\D", "", str(candidate))
        return _format_cpf_cnpj(normalized) if normalized in allowed_identifiers else None
    if record.get("member_documents_complete") and record.get("identity_members"):
        member_docs = [
            re.sub(r"\D", "", str(member.get("cpf_cnpj_confirmed") or ""))
            for member in record["identity_members"]
        ]
        if member_docs and all(doc and doc in allowed_identifiers for doc in member_docs):
            return "\n".join(_format_cpf_cnpj(doc) for doc in member_docs)
    return None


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


def _build_obs_value(record: dict[str, Any], allowed_identifiers: set[str]) -> str | None:
    lines: list[str] = []

    # 1. Justificativa obrigatória quando o CPF veio da Assertiva (Casos 1, 2 ou 3)
    assertiva_reason = str(record.get("assertiva_obs_reason") or "").strip()
    if assertiva_reason:
        lines.append(assertiva_reason)

    # 2. CPFs adicionais de credores compostos (conforme padrão entregue)
    if record.get("member_documents_complete") and record.get("identity_members"):
        member_docs = [
            re.sub(r"\D", "", str(member.get("cpf_cnpj_confirmed") or ""))
            for member in record["identity_members"]
        ]
        if len(member_docs) > 1 and all(doc and doc in allowed_identifiers for doc in member_docs):
            for extra_doc in member_docs[1:]:
                formatted = _format_cpf_cnpj(extra_doc)
                if formatted not in lines:
                    lines.append(formatted)

    # 3. Advogados e OABs (prioriza referência estruturada, depois planilha de alvos e OCR limpo)
    seen_norm: set[str] = set()

    def _add_lawyer(entry: str | None) -> None:
        if not entry:
            return
        norm = re.sub(r"\s+", " ", entry).casefold()
        if norm in seen_norm:
            return
        # Evita duplicar versão truncada de 3 dígitos quando já temos o mesmo nome com OAB completa
        base_name = re.split(r"\s*-\s*oab", norm)[0].strip()
        if any(base_name and base_name in prev and len(prev) > len(norm) for prev in seen_norm):
            return
        seen_norm.add(norm)
        lines.append(entry)

    if record.get("reference_lawyers"):
        for lawyer_note in _reference_lawyer_entries(
            record.get("reference_lawyers"), record.get("reference_oab")
        ):
            _add_lawyer(lawyer_note)
    for polo_lawyer in record.get("polo_lawyers") or []:
        _add_lawyer(_clean_lawyer_entry(str(polo_lawyer)))
    if record.get("lawyers_initial"):
        for raw in re.split(r"\s*[;\n]\s*", str(record.get("lawyers_initial") or "")):
            _add_lawyer(_clean_lawyer_entry(raw))
    for lawyer in record.get("lawyers", []):
        _add_lawyer(_clean_lawyer_entry(str(lawyer)))

    return "\n".join(lines) if lines else None


def _populate_copy(
    path: Path,
    records: list[dict[str, Any]],
    campaign: str,
    allowed_identifiers: set[str] | None = None,
    office: str = "",
    assignee: str = "",
) -> None:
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
        "AI": "office",
        "AJ": "assignee",
        "AN": "situacao",
        "AP": "telefone1",
        "AQ": "telefone2",
        "AR": "telefone3",
        "AS": "email1",
        "AT": "email2",
        "AU": "obs",
    }
    unique_identifiers = _unique_valid_identifiers(records) if allowed_identifiers is None else allowed_identifiers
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
            elif column == "F":
                value = record.get("creditor_name")
            elif column == "AN":
                value = STATUS_VALUE
            elif column == "AI":
                value = office.strip() or record.get("office") or None
            elif column == "AJ":
                value = assignee.strip() or record.get("assignee") or None
            elif column == "G":
                # Candidatos extraídos de OCR não são confirmação de identidade.
                # O campo só será preenchido após validação explícita.
                value = _exported_identifier(record, unique_identifiers)
            elif column == "AU":
                value = _build_obs_value(record, unique_identifiers)
            elif column in {"AP", "AQ", "AR", "AS", "AT"}:
                value = record.get(source_key) or None
            elif column == "M":
                value = record.get("process_strategy") or record.get("modality")
            elif column == "N":
                raw_pay = str(record.get("payment_type") or "").strip()
                strategy_val = str(record.get("process_strategy") or record.get("modality") or "").strip()
                if not raw_pay or raw_pay.casefold() == strategy_val.casefold():
                    value = "assinatura"
                else:
                    value = raw_pay.lower()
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
    office: str = "",
    assignee: str = "",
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
    allowed_identifiers = _unique_valid_identifiers(records)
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
        # Reexecuções pela UI devem continuar seguras: preservam a saída
        # anterior e criam uma nova cópia numerada, sem sobrescrever nada.
        if destination.exists():
            stem, suffix = destination.stem, destination.suffix
            counter = 2
            while destination.exists():
                destination = output_dir / f"{stem} ({counter}){suffix}"
                counter += 1
        class_records = [record for record in records if record.get("class") == class_name]
        shutil.copy2(class_template, destination)
        # A template aprovada fornece somente estrutura e formatação. Nenhum
        # valor dela é lido para preencher a entrega.
        ordered_records = class_records
        _populate_copy(destination, ordered_records, campaign, allowed_identifiers, office=office, assignee=assignee)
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
        "records_with_document": sum(bool(_exported_identifier(record, allowed_identifiers)) for record in records),
        "identity_complete": all(bool(_exported_identifier(record, allowed_identifiers)) for record in records),
    }
    (output_dir / "manifesto-carga.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return manifest
