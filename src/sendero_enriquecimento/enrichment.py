from __future__ import annotations

import json
import os
import re
import unicodedata
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any

from .document_search import crawl_lawyer_evidence, search_many_documents


CPF_CNPJ_RE = re.compile(
    r"(?<!\d)(?:\d{3}[. ]?\d{3}[. ]?\d{3}[- ]?\d{2}|\d{2}[. ]?\d{3}[. ]?\d{3}/?\d{4}[- ]?\d{2})(?!\d)"
)
LAWYER_RE = re.compile(
    r"(?:advogad[oa](?:\(a\))?\s*[:\-]?\s*)([A-ZÁÀÂÃÉÊÍÓÔÕÚÇ][^\n,;]{2,100}?)\s*[-–]\s*OAB\s*/?\s*([A-Z]{2})?\s*[- ]?\s*(\d{3,7})",
    re.IGNORECASE,
)
LEGAL_KEYWORDS = re.compile(
    r"\b(cess[aã]o|cedid[oa]|cession[aá]ri[oa]|transfer(?:iu|[êe]ncia)|pagamento|recebimento|quit[aá]?[çc][aã]o)\b",
    re.IGNORECASE,
)


def _valid_cpf(value: str) -> bool:
    digits = re.sub(r"\D", "", value)
    if len(digits) != 11 or len(set(digits)) == 1:
        return False
    total = sum(int(digit) * (10 - index) for index, digit in enumerate(digits[:9]))
    first = (total * 10 % 11) % 10
    total = sum(int(digit) * (11 - index) for index, digit in enumerate(digits[:10]))
    second = (total * 10 % 11) % 10
    return digits[-2:] == f"{first}{second}"


def _valid_cnpj(value: str) -> bool:
    digits = re.sub(r"\D", "", value)
    if len(digits) != 14 or len(set(digits)) == 1:
        return False
    for length, weights in ((12, (5, 4, 3, 2, 9, 8, 7, 6, 5, 4, 3, 2)), (13, (6, 5, 4, 3, 2, 9, 8, 7, 6, 5, 4, 3, 2))):
        total = sum(int(digit) * weight for digit, weight in zip(digits[:length], weights))
        check = 0 if total % 11 < 2 else 11 - total % 11
        if int(digits[length]) != check:
            return False
    return True


def _valid_cpf_cnpj(value: str) -> bool:
    digits = re.sub(r"\D", "", value)
    return _valid_cpf(digits) if len(digits) == 11 else _valid_cnpj(digits) if len(digits) == 14 else False


def is_valid_cpf_cnpj(value: str) -> bool:
    """Valida o formato e os dígitos verificadores de CPF ou CNPJ."""
    return _valid_cpf_cnpj(value)


def _extract_fields(evidence: list[dict[str, Any]], case_document: Any) -> dict[str, Any]:
    snippets = [str(item.get("snippet") or "") for item in evidence]
    text = "\n".join(snippets)
    identifiers: list[str] = []
    for value in CPF_CNPJ_RE.findall(text):
        cleaned = re.sub(r"\s+", "", value)
        if _valid_cpf_cnpj(cleaned) and cleaned not in identifiers:
            identifiers.append(cleaned)

    lawyers: list[str] = []
    for match in LAWYER_RE.finditer(text):
        name = re.sub(r"\s+", " ", match.group(1)).strip(" .")
        state = (match.group(2) or "").upper()
        oab = match.group(3)
        entry = f"{name} - OAB/{state} {oab}" if state else f"{name} - OAB {oab}"
        if entry not in lawyers:
            lawyers.append(entry)

    keyword_hits: list[str] = []
    for match in LEGAL_KEYWORDS.finditer(text):
        word = match.group(1).lower()
        if word not in keyword_hits:
            keyword_hits.append(word)

    payment_evidence = [
        item for item in evidence
        if re.search(r"pagamento|recebimento|quita[cç][aã]o", item.get("snippet", ""), re.I)
    ][:5]
    assignment_evidence = [
        item for item in evidence
        if re.search(r"cess[aã]o|cedid[oa]|cession[aá]ri[oa]|transfer", item.get("snippet", ""), re.I)
    ][:5]

    # O CNPJ da própria falência não é um identificador do credor.
    case_document_clean = re.sub(r"\D", "", str(case_document or ""))
    creditor_identifiers = [
        value for value in identifiers if re.sub(r"\D", "", value) != case_document_clean
    ]
    return {
        "cpf_cnpj_candidates": creditor_identifiers,
        "lawyers": lawyers,
        "legal_keyword_hits": keyword_hits,
        "payment_evidence": payment_evidence,
        "assignment_evidence": assignment_evidence,
    }


def _folder_key(value: str) -> str:
    normalized = unicodedata.normalize("NFKD", value)
    return "".join(char for char in normalized if not unicodedata.combining(char)).casefold().strip()


def find_campaign_folders(panel_root: Path, campaigns: set[str]) -> list[Path]:
    """Encontra somente pastas cujo nome seja igual ao nome da campanha."""
    wanted = {_folder_key(value) for value in campaigns if value}
    if not panel_root.is_dir():
        raise ValueError(f"Pasta do Painel Sendero não encontrada: {panel_root}")
    matches = [
        path for path in panel_root.rglob("*")
        if path.is_dir() and _folder_key(path.name) in wanted
    ]
    return sorted(set(matches))


def _originacao_campaign_folders(originacao_root: Path, campaigns: set[str]) -> list[Path]:
    """Resolve campanhas em diretórios conhecidos, sem varrer toda a Originação."""
    candidates: list[Path] = []
    technology = originacao_root / "3. TECNOLOGIA E ENRIQUECIMENTO"
    bases = [
        technology / "ORIGINAÇÃO 5.0/ENRIQUECIMENTO/ATUALIZAÇÃO ANTIGAS",
        technology / "ORIGINAÇÃO 5.0/ENRIQUECIMENTO/ATUALIZAÇÃO E INCLUSÕES - CAMPANHAS ANTIGAS",
    ]
    wanted = {_folder_key(value) for value in campaigns}
    for base in bases:
        if not base.is_dir():
            continue
        for candidate in base.iterdir():
            if candidate.is_dir() and _folder_key(candidate.name) in wanted:
                candidates.append(candidate)
    return sorted(set(candidates))


def _name_key(value: Any) -> str:
    value = unicodedata.normalize("NFKD", str(value or ""))
    value = "".join(char for char in value if not unicodedata.combining(char)).casefold()
    value = re.sub(r"\b(cond)\.?\b", "condominio", value)
    value = re.sub(r"\b(imob)\.?\b", "imobiliario", value)
    value = re.sub(r"\b(comp)\.?\b", "componentes", value)
    value = re.sub(r"\b(adm)\.?\b", "administradora", value)
    value = re.sub(r"\b(c|p)\s*/\s*", "", value)
    value = re.sub(r"\b(s\s*/\s*c)\b", "", value)
    value = re.sub(r"[^a-z0-9]+", " ", value)
    return re.sub(r"\s+", " ", value).strip()


def _reference_match(creditor: str, rows: list[dict[str, Any]]) -> dict[str, Any] | None:
    source_key = _name_key(creditor)
    source_tokens = set(source_key.split())
    scored: list[tuple[float, dict[str, Any]]] = []
    for row in rows:
        candidate_key = _name_key(row.get("name_list"))
        candidate_tokens = set(candidate_key.split())
        if not candidate_key:
            continue
        overlap = len(source_tokens & candidate_tokens) / max(1, len(source_tokens | candidate_tokens))
        score = max(
            SequenceMatcher(None, source_key, candidate_key).ratio(),
            overlap,
            1.0 if source_key == candidate_key else 0.0,
        )
        scored.append((score, row))
    scored.sort(key=lambda item: item[0], reverse=True)
    if not scored or scored[0][0] < 0.58:
        return None
    if len(scored) > 1 and scored[0][0] - scored[1][0] < 0.04:
        return None
    result = dict(scored[0][1])
    result["match_score"] = round(scored[0][0], 3)
    return result


def find_reference_workbook(search_roots: list[Path], campaign: str) -> Path | None:
    campaign_key = _name_key(campaign)
    campaign_tokens = [token for token in campaign_key.split() if token not in {"banco", "falencia"}]
    for root in search_roots:
        if not root.is_dir():
            continue
        for path in root.rglob("*.xlsx"):
            if path.name.startswith("~$"):
                continue
            filename_key = _name_key(path.name)
            if (
                all(token in filename_key for token in campaign_tokens)
                and "advogado" in filename_key
                and "cess" in filename_key
            ):
                return path
    return None


def _server_reference_roots(panel_root: Path, campaign: str | None = None) -> list[Path]:
    roots: list[Path] = []
    gvfs_originacao = Path(
        "/run/user/1000/gvfs/smb-share:server=10.100.0.3,share=originacao"
    )
    if gvfs_originacao.is_dir():
        technology = gvfs_originacao / "3. TECNOLOGIA E ENRIQUECIMENTO"
        if campaign:
            campaign_dirs = [
                technology / "ORIGINAÇÃO 5.0/ENRIQUECIMENTO/APROVADAS" / campaign,
                technology / "ORIGINAÇÃO 5.0/ENRIQUECIMENTO/ATUALIZAÇÃO ANTIGAS" / campaign,
                technology / "ORIGINAÇÃO 5.0/ENRIQUECIMENTO/ATUALIZAÇÃO E INCLUSÕES - CAMPANHAS ANTIGAS" / campaign,
            ]
            roots.extend(path for path in campaign_dirs if path.is_dir())
    roots.append(panel_root)
    return roots


def read_reference_workbook(path: Path) -> list[dict[str, Any]]:
    from openpyxl import load_workbook

    workbook = load_workbook(path, read_only=True, data_only=True)
    worksheet = workbook["Advogados"] if "Advogados" in workbook.sheetnames else workbook.active
    rows: list[dict[str, Any]] = []
    for values in worksheet.iter_rows(min_row=2, values_only=True):
        values = list(values) + [None] * 12
        if not values[0]:
            continue
        rows.append(
            {
                "name_list": values[0],
                "name_process": values[1],
                "assignment": values[2],
                "lawyers": values[5],
                "oab": values[7],
                "office": values[9],
                "observation": values[10],
                "pages": values[11],
            }
        )
    return rows


def _reference_fields(row: dict[str, Any], path: Path) -> dict[str, Any]:
    name_process = str(row.get("name_process") or "")
    # Em APROVADAS, planilhas de carga/atualização não são fontes de busca.
    # Relatórios e planilhas auxiliares, como Advogados e Cessões, podem ser.
    filename = path.name.casefold()
    forbidden_reference = "planilha de carga" in filename or "atualiza" in filename
    identifiers = [] if forbidden_reference else [
        value for value in dict.fromkeys(CPF_CNPJ_RE.findall(name_process))
        if _valid_cpf_cnpj(value)
    ]
    assignment = str(row.get("assignment") or "")
    assignee = None
    match = re.search(r"cedeu\s+à\s+(.+?)(?:\s+\(|$)", assignment, re.I)
    if match:
        assignee = match.group(1).strip()
    return {
        "reference_workbook": str(path),
        "reference_name_process": row.get("name_process"),
        "reference_cpf_cnpj": identifiers[0] if len(identifiers) == 1 else None,
        "reference_assignment": assignment,
        "reference_assignee": assignee,
        "reference_lawyers": row.get("lawyers"),
        "reference_oab": row.get("oab"),
        "reference_office": row.get("office"),
        "reference_observation": row.get("observation"),
        "reference_pages": row.get("pages"),
    }


def enrich_queue(
    root: Path,
    queue_json: Path,
    output_json: Path,
    max_results: int = 10,
) -> dict[str, Any]:
    """Localiza cada credor no índice do processo e salva evidências novas."""
    if not root.is_dir():
        raise ValueError(f"Pasta de documentos não encontrada: {root}")
    if not queue_json.is_file():
        raise ValueError(f"Fila não encontrada: {queue_json}")
    if max_results < 1:
        raise ValueError("max-results precisa ser maior que zero")

    payload = json.loads(queue_json.read_text(encoding="utf-8"))
    records = payload.get("records", [])
    enriched: list[dict[str, Any]] = []
    counts = {"LOCALIZADO": 0, "SEM_RESULTADO": 0, "SEM_CONSULTA": 0}

    queries = [
        str(record.get("creditor_name") or "").strip()
        for record in records
        if str(record.get("creditor_name") or "").strip()
    ]
    # A fila de uma falência normalmente aponta para o mesmo índice. Lemos o
    # SQLite uma vez e reaproveitamos as páginas para todos os credores.
    process_numbers = {record.get("process_number") for record in records if record.get("process_number")}
    process_number = next(iter(process_numbers), None) if len(process_numbers) <= 1 else None
    searches = search_many_documents(
        root,
        queries,
        max_results=max_results,
        process_number=process_number,
    )

    for original in records:
        record = dict(original)
        creditor = str(record.get("creditor_name") or "").strip()
        if not creditor:
            record["enrichment_status"] = "SEM_CONSULTA"
            record["review_required"] = True
            record["evidence"] = []
            counts["SEM_CONSULTA"] += 1
            enriched.append(record)
            continue

        evidence = searches.get(creditor, [])
        record["evidence"] = evidence
        extracted = _extract_fields(evidence, record.get("case_document"))
        record.update(extracted)
        if extracted["lawyers"] and not record.get("lawyers_initial"):
            record["lawyers_initial"] = "\n".join(extracted["lawyers"])
        record["enrichment_status"] = "LOCALIZADO" if evidence else "SEM_RESULTADO"
        record["review_required"] = not bool(evidence) or bool(
            extracted["cpf_cnpj_candidates"] or extracted["lawyers"]
        )
        counts[record["enrichment_status"]] += 1
        enriched.append(record)

    summary = {
        "root": str(root),
        "source_queue": str(queue_json),
        "records": len(enriched),
        "counts": counts,
        "max_results_per_creditor": max_results,
    }
    output_json.parent.mkdir(parents=True, exist_ok=True)
    output_json.write_text(
        json.dumps({"summary": summary, "records": enriched}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return summary


def extract_queue_fields(
    queue_json: Path,
    output_json: Path,
    reference_workbook: Path | None = None,
) -> dict[str, Any]:
    """Extrai campos estruturados de uma fila que já contém evidências."""
    if not queue_json.is_file():
        raise ValueError(f"Fila enriquecida não encontrada: {queue_json}")
    payload = json.loads(queue_json.read_text(encoding="utf-8"))
    records = []
    counts = {"COM_CPF_CNPJ": 0, "COM_ADVOGADO": 0, "COM_INDICIO_JURIDICO": 0}
    campaigns = {str(record.get("campaign") or "").strip() for record in payload.get("records", [])}
    reference_rows = read_reference_workbook(reference_workbook) if reference_workbook else []
    for original in payload.get("records", []):
        record = dict(original)
        extracted = _extract_fields(record.get("evidence", []), record.get("case_document"))
        record.update(extracted)
        reference_row = _reference_match(record.get("creditor_name", ""), reference_rows)
        if reference_row:
            record.update(_reference_fields(reference_row, reference_workbook))
            record["reference_match_score"] = reference_row.get("match_score")
        if extracted["lawyers"] and not record.get("lawyers_initial"):
            record["lawyers_initial"] = "\n".join(extracted["lawyers"])
        counts["COM_CPF_CNPJ"] += bool(extracted["cpf_cnpj_candidates"])
        counts["COM_ADVOGADO"] += bool(extracted["lawyers"])
        counts["COM_INDICIO_JURIDICO"] += bool(extracted["legal_keyword_hits"])
        record["review_required"] = True
        records.append(record)
    summary = {
        "source_queue": str(queue_json),
        "records": len(records),
        "counts": counts,
        "note": "Campos extraídos de snippets OCR requerem validação humana antes da carga.",
        "reference_workbook": str(reference_workbook) if reference_workbook else None,
        "reference_rows": len(reference_rows),
    }
    output_json.parent.mkdir(parents=True, exist_ok=True)
    output_json.write_text(
        json.dumps({"summary": summary, "records": records}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return summary


def enrich_queue_from_panel(
    panel_root: Path,
    queue_json: Path,
    output_json: Path,
    max_results: int = 100,
    reference_workbook: Path | None = None,
) -> dict[str, Any]:
    """Busca a fila nas pastas da campanha no Painel e na Originação.

    O Painel e as pastas históricas de atualização são raízes permitidas. A
    pasta ENRIQUECIMENTO/APROVADAS é deliberadamente excluída da busca: seus
    arquivos são resultados finais/templates e não fonte de evidências.
    """
    if not queue_json.is_file():
        raise ValueError(f"Fila não encontrada: {queue_json}")
    payload = json.loads(queue_json.read_text(encoding="utf-8"))
    records = payload.get("records", [])
    campaigns = {str(record.get("campaign") or "").strip() for record in records}
    search_roots = [panel_root]
    originacao_root = Path(
        f"/run/user/{os.getuid()}/gvfs/smb-share:server=10.100.0.3,share=originacao"
    )
    if originacao_root.is_dir():
        search_roots.append(originacao_root / "3. TECNOLOGIA E ENRIQUECIMENTO")

    folders: list[Path] = find_campaign_folders(panel_root, campaigns)
    if originacao_root.is_dir():
        folders.extend(_originacao_campaign_folders(originacao_root, campaigns))
    folders = sorted(set(folders))
    if not folders:
        raise ValueError(
            "Nenhuma pasta nos compartilhamentos autorizados corresponde aos nomes das campanhas: "
            + ", ".join(sorted(campaigns))
        )

    if reference_workbook is None:
        reference_workbook = find_reference_workbook(
            _server_reference_roots(panel_root, next(iter(campaigns), "")), next(iter(campaigns), "")
        )
    reference_rows = read_reference_workbook(reference_workbook) if reference_workbook else []

    queries = list({
        str(record.get("creditor_name") or "").strip()
        for record in records
        if str(record.get("creditor_name") or "").strip()
    })
    searches: dict[str, list[dict[str, Any]]] = {query: [] for query in queries}
    for folder in folders:
        partial = search_many_documents(folder, queries, max_results=max_results)
        # A planilha auxiliar aprovada é a fonte preferencial de advogado/OAB.
        # Só percorremos as páginas novamente quando ela não existe.
        lawyer_partial = (
            crawl_lawyer_evidence(folder, queries, max_results=5)
            if reference_workbook is None
            else {query: [] for query in queries}
        )
        for query, evidence in partial.items():
            searches[query].extend(lawyer_partial.get(query, []) + evidence)
            searches[query] = searches[query][:max_results]

    enriched: list[dict[str, Any]] = []
    counts = {"LOCALIZADO": 0, "SEM_RESULTADO": 0, "SEM_CONSULTA": 0}
    for original in records:
        record = dict(original)
        creditor = str(record.get("creditor_name") or "").strip()
        evidence = searches.get(creditor, [])
        if not creditor:
            record["enrichment_status"] = "SEM_CONSULTA"
            record["review_required"] = True
            record["evidence"] = []
            counts["SEM_CONSULTA"] += 1
        else:
            record["evidence"] = evidence
            record.update(_extract_fields(evidence, record.get("case_document")))
            reference_row = _reference_match(creditor, reference_rows) if reference_rows else None
            if reference_row:
                record.update(_reference_fields(reference_row, reference_workbook))
                record["reference_match_score"] = reference_row.get("match_score")
            if record.get("lawyers") and not record.get("lawyers_initial"):
                record["lawyers_initial"] = "\n".join(record["lawyers"])
            record["enrichment_status"] = "LOCALIZADO" if evidence else "SEM_RESULTADO"
            record["review_required"] = True
            counts[record["enrichment_status"]] += 1
        enriched.append(record)

    summary = {
        "panel_root": str(panel_root),
        "search_roots": [str(root) for root in search_roots],
        "matched_folders": [str(folder) for folder in folders],
        "source_queue": str(queue_json),
        "records": len(enriched),
        "counts": counts,
        "max_results_per_creditor": max_results,
        "reference_workbook": str(reference_workbook) if reference_workbook else None,
        "reference_rows": len(reference_rows),
    }
    output_json.parent.mkdir(parents=True, exist_ok=True)
    output_json.write_text(
        json.dumps({"summary": summary, "records": enriched}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return summary
