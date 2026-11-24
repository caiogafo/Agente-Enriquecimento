"""Busca retomável em todos os compartilhamentos montados do servidor."""
import hashlib
import json
import os
from pathlib import Path
from datetime import datetime
from concurrent.futures import ThreadPoolExecutor, as_completed
from threading import RLock
import time
import fcntl

from sendero_enriquecimento.document_search import search_many_documents, TEXT_EXTENSIONS
from sendero_enriquecimento.enrichment import _extract_fields, resolve_reviewed_identity
from collect_identity_evidence import collect
from build_identity_source_map import build as build_source_map


def main():
    os.nice(10)
    base = Path(__file__).resolve().parents[1] / "data/working/banco-crefisul"
    lease = (base.parent / 'descoberta-fontes.lock').open('a')
    try:
        fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        raise RuntimeError('Já existe uma descoberta de fontes em execução')
    payload = json.loads((base / "fila.json").read_text())
    queries = sorted({r["creditor_name"] for r in payload["records"] if r.get("creditor_name")})
    roots = sorted(
        Path(f"/run/user/{os.getuid()}/gvfs").glob("smb-share:server=10.100.0.3,share=*"),
        key=lambda p: (
            "share=publico" not in p.name,
            "share=juridico" not in p.name,
            "share=ferramentas" not in p.name,
            p.name,
        ),
    )
    if not roots:
        raise RuntimeError("Nenhum compartilhamento SMB montado para 10.100.0.3")
    accumulated = {q: [] for q in queries}
    completed_roots = []
    status_path = base / "busca-servidor-status.json"
    lock = RLock()
    workers = {}
    last_collect = 0.0
    alias_path = base / "aliases-revisados.json"
    aliases = json.loads(alias_path.read_text()) if alias_path.exists() else {}

    def progress(event):
        nonlocal last_collect
        with lock:
            if event.get("root"):
                workers[event["root"]] = event
            state = {"updated": datetime.now().isoformat(), "roots": [str(p) for p in roots],
                     "pid": os.getpid(), "completed_roots": completed_roots, "workers": workers, **event}
            temp = status_path.with_suffix(".tmp")
            temp.write_text(json.dumps(state, ensure_ascii=False, indent=2))
            temp.replace(status_path)
            print(json.dumps(event, ensure_ascii=False), flush=True)
            if event.get("status") in {"read", "reading_pages", "root_complete", "finished"} and time.monotonic()-last_collect > 60:
                collect()
                last_collect = time.monotonic()

    # Consulta primeiro os índices e planilhas dos quatro compartilhamentos.
    # PDFs sem índice continuam na segunda passagem, sem restringir o escopo.
    structured = TEXT_EXTENSIONS | {".xlsx", ".xls", ".sqlite", ".docx", ".pptx"}
    errors = {}
    def scan(root, pdf_phase):
        progress({"root": str(root), "status": "scanning", "phase": "pdf" if pdf_phase else "structured"})
        phase_tag = "pdf" if pdf_phase else "structured"
        checkpoint = base / "server-search" / (hashlib.sha256(f"{root}|{phase_tag}".encode()).hexdigest()[:16] + ".json")
        partial = search_many_documents(root, queries, max_results=500,
            checkpoint=checkpoint,
            file_types={".pdf"} if pdf_phase else structured,
            progress=lambda event: progress({"root": str(root), "phase": phase_tag, **event}))
        return root, pdf_phase, partial, checkpoint

    def completed_tasks():
        with ThreadPoolExecutor(max_workers=4) as pool:
            for pdf_phase in (False, True):
                futures = [pool.submit(scan, root, pdf_phase) for root in roots]
                for future in as_completed(futures):
                    yield future.result()

    for root, pdf_phase, partial, checkpoint in completed_tasks():
        for query, hits in partial.items():
            accumulated[query] = list({(hit.get("document"), hit.get("page"), hit.get("snippet")): hit
                                      for hit in accumulated[query] + hits}.values())
        if pdf_phase:
            completed_roots.append(str(root))
        errors[str(root)] = json.loads(checkpoint.read_text()).get("errors", {})
        records = []
        with lock:
            collect()
            identities = {record["creditor_name"]: record for record in json.loads((base / "evidencias-identidade.json").read_text())["records"]}
        for original in payload["records"]:
            record = dict(original)
            hits = accumulated.get(record.get("creditor_name"), [])
            record["evidence"] = hits
            record.update(_extract_fields(hits, record.get("case_document")))
            record.update(resolve_reviewed_identity(record.get("creditor_name", ""), hits, record.get("case_document"), aliases, str(record.get("campaign") or "")))
            reviewed = identities.get(record.get("creditor_name"), {})
            record.update({key: value for key, value in reviewed.items()
                           if key.startswith("identity_") or key in {"cpf_cnpj_confirmed", "member_documents_complete", "reviewed_aliases"}})
            records.append(record)
        result = {"summary": {"roots": [str(p) for p in roots], "completed_roots": completed_roots,
            "scan_complete": len(completed_roots) == len(roots),
            "read_errors": errors,
            "records": len(records), "confirmed": sum(bool(r.get("cpf_cnpj_confirmed")) for r in records)},
            "records": records}
        destination = base / "fila-busca-servidor-completa.json"
        temp = destination.with_suffix(".tmp")
        temp.write_text(json.dumps(result, ensure_ascii=False, indent=2))
        temp.replace(destination)
        progress({"root": str(root), "status": "root_complete" if pdf_phase else "structured_complete", "confirmed": result["summary"]["confirmed"]})
        with lock:
            build_source_map()
    progress({"status": "finished", "confirmed": result["summary"]["confirmed"]})
    with lock:
        collect()
        build_source_map()


if __name__ == "__main__":
    main()
