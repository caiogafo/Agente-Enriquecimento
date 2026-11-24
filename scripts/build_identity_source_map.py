"""Publica localizadores verificáveis para direcionar a busca de identidade."""
import hashlib
import json
import os
import re
import sqlite3
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from urllib.parse import quote

from openpyxl import load_workbook
from sendero_enriquecimento.document_search import is_excluded_search_file
from sendero_enriquecimento.enrichment import _identifier_values, normalize_identifier
from collect_identity_evidence import collect


def build():
    base = Path(__file__).resolve().parents[1] / "data/working/banco-crefisul"
    audit = collect(return_payload=True)
    raw = defaultdict(list)
    for folder in ("search-checkpoints", "server-search"):
        for path in (base / folder).glob("*.json"):
            try:
                payload = json.loads(path.read_text())
            except (ValueError, OSError):
                continue
            for hits in payload.get("results", {}).values():
                for hit in hits:
                    raw[(hit.get("document"), hit.get("page"))].append(hit)
    entries, sources = [], {}
    for record in audit["records"]:
        subjects = [record] + record.get("identity_members", [])
        for subject in subjects:
            identifier = subject.get("cpf_cnpj_confirmed")
            if not identifier:
                continue
            locators = []
            seen = set()
            for evidence in subject.get("identity_evidence", []):
                path = Path(evidence["document"])
                if is_excluded_search_file(path):
                    continue
                possible = raw.get((str(path), evidence.get("page")), [])
                sheets = set()
                if path.suffix.casefold() in {".xlsx", ".xls"}:
                    for hit in possible:
                        text = hit.get("snippet", "")
                        match = re.match(r"^\[([^\]]+)\]", text)
                        if match and identifier in _identifier_values(text):
                            sheets.add(match.group(1))
                for sheet in sorted(sheets) or [None]:
                    key = (str(path), sheet, evidence.get("page"))
                    if key in seen:
                        continue
                    seen.add(key)
                    source_id = hashlib.sha256(str(path).encode()).hexdigest()[:16]
                    if source_id not in sources:
                        smb = re.search(r"smb-share:server=10\.100\.0\.3,share=([^/]+)/(.+)", str(path))
                        stat = path.stat()
                        historical = bool(re.search(r"planilha de carga|atualiza", path.name, re.I))
                        sources[source_id] = {"file": str(path),
                            "smb_uri": "smb://10.100.0.3/" + smb.group(1) + "/" + quote(smb.group(2), safe="/") if smb else None,
                            "source_type": "indice_ocr" if path.suffix.casefold() == ".sqlite" else "entrega_historica" if historical else "base_estruturada",
                            "priority": 9 if historical else 2 if path.suffix.casefold() == ".sqlite" else 1,
                            "signature": [stat.st_size, stat.st_mtime_ns], "creditors": []}
                    if record["creditor_name"] not in sources[source_id]["creditors"]:
                        sources[source_id]["creditors"].append(record["creditor_name"])
                    locators.append({"source_id": source_id, "sheet": sheet,
                        "row": evidence.get("page") if path.suffix.casefold() in {".xlsx", ".xls"} else None,
                        "index_page": evidence.get("page") if path.suffix.casefold() == ".sqlite" else None,
                        "sql_table": "paginas" if path.suffix.casefold() == ".sqlite" else None,
                        "cells": [], "snippet": evidence.get("snippet"),
                        "match_type": "alias_revisado" if subject.get("reviewed_aliases") else evidence.get("name_match", "exact")})
            entries.append({"creditor_name": subject["creditor_name"], "parent_record": record["creditor_name"],
                "cpf_cnpj_confirmed": identifier, "locators": locators})

    # Confere as células reais: não adivinha a aba ou a coluna a partir do layout.
    for source_id, source in sources.items():
        path = Path(source["file"])
        refs = [(entry, loc) for entry in entries for loc in entry["locators"] if loc["source_id"] == source_id]
        if path.suffix.casefold() == ".xlsx":
            book = load_workbook(path, read_only=True, data_only=True)
            try:
                for sheet in book:
                    selected = [(entry, loc) for entry, loc in refs if loc["sheet"] in {None, sheet.title} and loc["row"]]
                    if not selected:
                        continue
                    wanted = {loc["row"] for _, loc in selected}
                    for row_number, row in enumerate(sheet.iter_rows(min_row=min(wanted), max_row=max(wanted)), min(wanted)):
                        for entry, loc in selected:
                            if not row or row_number != loc["row"]:
                                continue
                            cells = [cell.coordinate for cell in row if cell.value is not None and
                                (normalize_identifier(cell.value) == entry["cpf_cnpj_confirmed"] or
                                 entry["cpf_cnpj_confirmed"] in _identifier_values(str(cell.value)))]
                            if cells:
                                loc["sheet"] = sheet.title
                                loc["cells"] = cells
            finally:
                book.close()
        elif path.suffix.casefold() == ".sqlite":
            connection = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
            try:
                for _, loc in refs:
                    result = connection.execute("SELECT texto FROM paginas WHERE pagina_num = ?", (loc["index_page"],)).fetchone()
                    if result:
                        match = re.search(r"\bfls\.?\s*([\d.]+)\s*$", result[0] or "", re.I)
                        loc["court_folio"] = int(match.group(1).replace(".", "")) if match else None
                pdf = path.with_name(path.name.replace("_Indexado.sqlite", ".pdf"))
                if pdf.exists():
                    source["associated_pdf"] = str(pdf)
            finally:
                connection.close()
        source["creditor_count"] = len(source["creditors"])
    result = {"generated_at": datetime.now().astimezone().isoformat(),
        "scope": "BANCO CREFISUL; mapa parcial de fontes de identidade; varredura em andamento",
        "routing_rule": "Usar os localizadores para reler a origem. O mapa não substitui a evidência original.",
        "location_note": "index_page é pagina_num da tabela paginas, não uma equivalência presumida com as fls. judiciais.",
        "summary": audit["summary"],
        "sources": dict(sorted(sources.items(), key=lambda item: (item[1]["priority"], -item[1]["creditor_count"]))),
        "identities": entries,
        "pending_records": [record["creditor_name"] for record in audit["records"] if not record.get("cpf_cnpj_confirmed") and not record.get("member_documents_complete")]}
    target = base / "mapa-fontes-identidade.json"
    temporary = target.with_suffix(f".{os.getpid()}.tmp")
    temporary.write_text(json.dumps(result, ensure_ascii=False, indent=2))
    temporary.replace(target)
    return target, result


if __name__ == "__main__":
    path, result = build()
    print(json.dumps({"file": str(path), "sources": len(result["sources"]), "identities": len(result["identities"])}))
