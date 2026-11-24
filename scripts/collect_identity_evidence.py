"""Consolida evidências sem depender do encerramento da varredura global."""
import json
import os
import re
from threading import get_ident
from pathlib import Path
from sendero_enriquecimento.enrichment import resolve_reviewed_identity, split_composite_creditor
from sendero_enriquecimento.source_map import register


def collect(return_payload=False):
    base = Path(__file__).resolve().parents[1] / "data/working/banco-crefisul"
    queue = json.loads((base / "fila.json").read_text())
    aliases = json.loads((base / "aliases-revisados.json").read_text()) if (base / "aliases-revisados.json").exists() else {}
    evidence = {}
    for folder in ("search-checkpoints", "server-search"):
        for path in (base / folder).glob("*.json"):
            try:
                checkpoint = json.loads(path.read_text())
            except (OSError, ValueError):
                continue
            if checkpoint.get("version") not in {3, 4}:
                continue
            for name, hits in checkpoint.get("results", {}).items():
                evidence.setdefault(name, []).extend(hits)
    register(base.parent / 'mapa-fontes.sqlite', evidence, queue.get('summary', {}).get('campaign', 'BANCO CREFISUL'))
    records = []
    for original in queue["records"]:
        name = original["creditor_name"]
        hits = list({(item.get("document"), item.get("page"), item.get("snippet")): item
                     for item in evidence.get(name, [])}.values())
        identity = resolve_reviewed_identity(name, hits, original.get("case_document"), aliases, str(original.get("campaign") or ""))
        parts = split_composite_creditor(name)
        if parts:
            members = [{"creditor_name": part, **resolve_reviewed_identity(part,
                evidence.get(part, []) + hits, original.get("case_document"), aliases,
                str(original.get("campaign") or ""))} for part in parts]
            identity["identity_members"] = members
            identity["member_documents_complete"] = all(member.get("cpf_cnpj_confirmed") for member in members)
        records.append({"creditor_name": name, "class": original.get("class"), **identity})
    status_path = base / "busca-servidor-status.json"
    state = json.loads(status_path.read_text()) if status_path.exists() else {}
    errors = sum(len(json.loads(path.read_text()).get("errors", {})) for path in (base / "server-search").glob("*.json"))
    result = {"summary": {"records": len(records),
        "with_direct_evidence": sum(bool(r.get("cpf_cnpj_confirmed")) for r in records),
        "with_variant_evidence": sum(bool(r.get("identity_variant_evidence")) for r in records),
        "records_with_document_evidence": sum(bool(r.get("cpf_cnpj_confirmed") or r.get("member_documents_complete")) for r in records),
        "read_errors": errors,
        "server_scan_finished": state.get("status") == "finished" and not errors}, "records": records}
    path = base / "evidencias-identidade.json"
    temporary = path.with_suffix(f".{os.getpid()}.{get_ident()}.tmp")
    temporary.write_text(json.dumps(result, ensure_ascii=False, indent=2))
    temporary.replace(path)
    return result if return_payload else result["summary"]


if __name__ == "__main__":
    print(json.dumps(collect()))
