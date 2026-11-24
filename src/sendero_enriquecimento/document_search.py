from __future__ import annotations

import re
import sqlite3
import unicodedata
import logging
import json
import subprocess
import tempfile
import shutil
import time
import zipfile
import xml.etree.ElementTree as ET
from rapidfuzz.fuzz import ratio
from functools import lru_cache
from pathlib import Path
from typing import Any, Callable, Iterable


logging.getLogger("pypdf").setLevel(logging.ERROR)


TEXT_EXTENSIONS = {".txt", ".md", ".csv", ".json", ".xml", ".html", ".htm"}
PDF_EXTENSION = ".pdf"
SQLITE_EXTENSION = ".sqlite"

# Estas duas planilhas são somente referências de conferência do resultado.
# Mesmo com a busca autorizada em todo o SMB, elas nunca podem virar evidência.
EXCLUDED_SEARCH_FILENAMES = {
    "(banco crefisul- restituição)planilha de carga 10_11_2026.xlsx".casefold(),
    "(banco crefisul- trabalhista)planilha de carga 09_11_2026.xlsx".casefold(),
}


def is_excluded_search_file(path: Path) -> bool:
    # Também bloqueia cópias renomeadas do mesmo arquivo de conferência.
    name = re.sub(r"\s*\(\d+\)(?=\.xlsx$)", "", _normalize(path.name))
    name = re.sub(r"\s+", "", name)
    return name in {re.sub(r"\s+", "", _normalize(item)) for item in EXCLUDED_SEARCH_FILENAMES}


def _normalize(value: str) -> str:
    normalized = unicodedata.normalize("NFKD", value)
    return "".join(char for char in normalized if not unicodedata.combining(char)).casefold()


def _terms(query: str) -> list[str]:
    return [term for term in re.findall(r"\w+", _normalize(query), flags=re.UNICODE) if len(term) > 1]


@lru_cache(maxsize=4096)
def _name_terms(query: str) -> tuple[str, ...]:
    ignored = {"de", "da", "do", "das", "dos", "sa", "sc", "lt", "ltda", "me", "sociedade", "outros", "construcao"}
    return tuple(sorted(dict.fromkeys(term for term in _terms(query) if term not in ignored), key=len, reverse=True))


@lru_cache(maxsize=100000)
def _phonetic_norm(token: str) -> str:
    t = re.sub(r"^h", "", token)
    t = t.replace("ph", "f").replace("y", "i").replace("w", "v")
    t = re.sub(r"c(?=[ei])", "s", t)
    t = t.replace("z", "s").replace("x", "s")
    return re.sub(r"(.)\1+", r"\1", t)


@lru_cache(maxsize=100000)
def _name_token_matches(term: str, word: str) -> bool:
    if term == word or (min(len(term), len(word)) >= 3 and (term.startswith(word) or word.startswith(term))):
        return True
    if (len(term) == 1 and term.isalpha() and word.startswith(term)) or (
        len(word) == 1 and word.isalpha() and term.startswith(word)
    ):
        return True
    if len(term) < 4:
        return False
    p_term = _phonetic_norm(term)
    p_word = _phonetic_norm(word)
    if len(p_term) >= 4 and p_term == p_word:
        return True
    query_token = "i" + p_term[1:] if p_term[:1] in {"i", "l", "1"} else p_term
    source_token = "i" + p_word[1:] if p_word[:1] in {"i", "l", "1"} else p_word
    if len(source_token) > len(query_token) + 2:
        source_token = source_token[:len(query_token)]
    if abs(len(source_token)-len(query_token)) > 2:
        return False
    threshold = 1 - 1 / len(query_token) if len(query_token) == len(source_token) and len(query_token) <= 5 else .80
    return ratio(query_token, source_token, score_cutoff=threshold*100) >= threshold*100


def name_matches(query: str, text: str) -> bool:
    """Recupera variantes (fonética, abreviação e omissão de sobrenome do meio); confirmação ocorre separadamente."""
    ignored = {"de", "da", "do", "das", "dos", "sa", "sc", "lt", "ltda", "me", "sociedade", "outros", "construcao"}
    ordered_terms = [t for t in _terms(query) if t not in ignored]
    terms = _name_terms(query)
    words = [word for word in re.findall(r"\w+", _normalize(text))
             if (len(word) > 1 or word.isalpha()) and (not word.isdigit() or word in terms)]
    if len(terms) < 2 or len(words) > 100:
        return False
    used = set()
    matched_terms: set[str] = set()
    for term in terms:
        selected = next((i for i, word in enumerate(words) if i not in used and
                         (term == word or (min(len(term), len(word)) >= 3 and
                          (term.startswith(word) or word.startswith(term))))), None)
        if selected is None:
            selected = next((i for i, word in enumerate(words) if i not in used and _name_token_matches(term, word)), None)
        if selected is not None:
            used.add(selected)
            matched_terms.add(term)
    matched = len(matched_terms)
    if matched == len(terms):
        return True
    if len(terms) <= 2:
        return False
    # Só permite omissão de sobrenome do meio quando o primeiro nome e o último sobrenome casam.
    first_ok = bool(ordered_terms) and ordered_terms[0] in matched_terms
    last_ok = bool(ordered_terms) and ordered_terms[-1] in matched_terms
    return first_ok and last_ok and matched >= 2 and (matched >= len(terms) - 1 or matched / len(terms) >= 0.75)


def _snippet(text: str, query_terms: list[str], radius: int = 260) -> str:
    normalized = _normalize(text)
    # Termos como "de", "e" e "sa" ocorrem no cabeçalho. Ancorar neles
    # recortava o CNPJ do banco e descartava a linha do credor.
    anchor_term = max(query_terms, key=len) if query_terms else ""
    anchors = [match.start() for match in re.finditer(re.escape(anchor_term), normalized)] if anchor_term else []
    anchor = max(anchors, key=lambda pos: sum(term in normalized[max(0,pos-180):pos+180] for term in query_terms), default=0)
    start = max(0, anchor - radius)
    end = min(len(text), start + radius * 2)
    return text[start:end].strip()


def _process_token(process_number: str | None) -> str:
    return re.sub(r"\D", "", process_number or "")


def _safe_files(root: Path, process_number: str | None = None, file_types: set[str] | None = None) -> Iterable[Path]:
    resolved_root = root.resolve()
    process_token = _process_token(process_number)
    root_matches_process = process_token and process_token in _process_token(str(root))
    for path in ([root] if root.is_file() else root.rglob("*")):
        if file_types is not None and path.suffix.casefold() not in file_types:
            continue
        if path.name.startswith("~$"):
            continue
        if not path.is_file():
            continue
        if is_excluded_search_file(path):
            continue
        try:
            path.resolve().relative_to(resolved_root)
        except ValueError:
            continue
        if process_token and not root_matches_process and process_token not in _process_token(str(path)):
            continue
        # O Painel Sendero mantém um índice OCR SQLite ao lado do PDF. Quando
        # ele existe, evitamos abrir o PDF gigante e usamos o índice como fonte.
        if path.suffix.casefold() == PDF_EXTENSION:
            has_sqlite_index = any(
                sibling.suffix.casefold() == SQLITE_EXTENSION
                and sibling.stem.casefold() in {path.stem.casefold(), path.stem.casefold() + "_indexado"}
                for sibling in path.parent.iterdir()
                if sibling.is_file()
            )
            if has_sqlite_index:
                continue
        if (
            path.suffix.casefold() in TEXT_EXTENSIONS
            or path.suffix.casefold() == PDF_EXTENSION
            or path.suffix.casefold() == SQLITE_EXTENSION
            or path.suffix.casefold() == ".xlsx"
            or path.suffix.casefold() in {".xls", ".docx", ".pptx"}
        ):
            yield path


def _text_pages(path: Path) -> Iterable[tuple[int | None, str]]:
    def sheet_row(values, document_columns, name_columns, state):
        from .enrichment import normalize_identifier
        new_documents, new_names = {}, {}
        for index, value in (() if state.get("locked") else enumerate(values)):
            if not isinstance(value, str) or not any(key in value.casefold() for key in ("nome", "cpf", "cnpj", "credor", "devedor", "contato", "cedente", "autor", "razao")):
                continue
            header = re.sub(r"[^a-z]", "", _normalize(str(value or "")))
            if header in {"cpf", "cnpj", "cpfcnpj", "cpfcnpjpoloativo", "cpfcnpjpolopassivo"}:
                new_documents[index] = header
            if header in {"nome", "nomeparte", "nomepoloativo", "nomepolopassivo", "credores", "credor", "nomedevedor", "nomedocredor", "nomecredor", "cedente", "nomecedente", "nomedocedente", "cliente", "nomecliente", "nomedocliente", "razaosocial", "nomerazaosocial", "contato", "autor"}:
                new_names[index] = header
        if new_documents and new_names:
            document_columns.clear()
            name_columns.clear()
            document_columns.update(new_documents)
            name_columns.update(new_names)
            state["locked"] = True
        elif not document_columns:
            document_columns.update(new_documents)
            name_columns.update(new_names)
        by_name = {header: index for index, header in name_columns.items()}
        by_document = {header: index for index, header in document_columns.items()}
        preferred = []
        if "nomeparte" in by_name and "cpfcnpj" in by_document:
            preferred.append((by_name["nomeparte"], by_document["cpfcnpj"]))
        for side in ("ativo", "passivo"):
            if "nomepolo" + side in by_name and "cpfcnpjpolo" + side in by_document:
                preferred.append((by_name["nomepolo" + side], by_document["cpfcnpjpolo" + side]))
        paired = []
        for name_column, document_column in preferred:
            if max(name_column, document_column) >= len(values):
                continue
            identifier = normalize_identifier(values[document_column])
            party = values[name_column]
            if identifier and isinstance(party, str) and party.strip() and "|" not in party:
                clean_party = re.sub(r"\s+", " ", party).strip()
                paired.append(f"NOME: {clean_party} | CPF/CNPJ: {identifier}")
                if name_columns[name_column] == "nomeparte":
                    break
        if paired:
            return "\n".join(dict.fromkeys(paired))
        candidates = [index for index in name_columns if index < len(values)
                      and isinstance(values[index], str) and any(char.isalpha() for char in values[index])]
        if len(document_columns) == len(candidates) == 1:
            document_column, header = next(iter(document_columns.items()))
            name_column = candidates[0]
            if max(document_column, name_column) < len(values):
                identifier = normalize_identifier(values[document_column], header.upper() if header in {"cpf", "cnpj"} else None)
                identifier = identifier or normalize_identifier(values[document_column])
                if identifier:
                    # Não transforma telefones ou o CPF de outra parte em
                    # candidatos: conserva o vínculo definido pelas colunas.
                    clean_name = re.sub(r"\s+", " ", values[name_column]).strip()
                    return f"NOME: {clean_name} | CPF/CNPJ: {identifier}"
        parts = []
        for index, value in enumerate(values):
            if value is None:
                continue
            if index in document_columns:
                header = document_columns[index]
                identifier = normalize_identifier(value, header.upper() if header in {"cpf", "cnpj"} else None)
                identifier = identifier or normalize_identifier(value)
                parts.append(f"{header}: {identifier if identifier else value}")
            else:
                text_value = str(int(value)) if isinstance(value, float) and value.is_integer() else str(value)
                parts.append(re.sub(r"\s+", " ", text_value).strip())
        text = " | ".join(parts)
        if document_columns and candidates and not any(normalize_identifier(values[index])
                for index in document_columns if index < len(values)):
            text = "[CPF_CNPJ_NAO_INFORMADO] " + text
        return text

    if path.suffix.casefold() == ".xls":
        import xlrd
        workbook = xlrd.open_workbook(str(path), on_demand=True)
        try:
            for sheet in workbook.sheets():
                document_columns = {}
                name_columns = {}
                state = {}
                for row in range(sheet.nrows):
                    yield row + 1, f"[{sheet.name}] " + sheet_row(sheet.row_values(row), document_columns, name_columns, state)
        finally:
            workbook.release_resources()
        return
    if path.suffix.casefold() in {".docx", ".pptx"}:
        with zipfile.ZipFile(path) as archive:
            parts = (["word/document.xml"] if path.suffix.casefold() == ".docx" else
                     sorted(name for name in archive.namelist() if re.fullmatch(r"ppt/slides/slide\d+\.xml", name)))
            for number, part in enumerate(parts, 1):
                tree = ET.fromstring(archive.read(part))
                paragraphs = [" ".join(node.itertext()) for node in tree.iter() if node.tag.endswith("}p")]
                yield number, "\n".join(paragraphs)
        return
    if path.suffix.casefold() == ".xlsx":
        from openpyxl import load_workbook
        workbook = load_workbook(path, read_only=True, data_only=True)
        try:
            for sheet in workbook:
                document_columns = {}
                name_columns = {}
                state = {}
                for row_number, row in enumerate(sheet.iter_rows(values_only=True), 1):
                    text = sheet_row(row, document_columns, name_columns, state)
                    if text:
                        yield row_number, f"[{sheet.title}] {text}"
        finally:
            workbook.close()
        return
    if path.suffix.casefold() in TEXT_EXTENSIONS:
        yield None, path.read_text(encoding="utf-8", errors="replace")
        return

    if path.suffix.casefold() == SQLITE_EXTENSION:
        connection = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        try:
            cursor = connection.execute(
                "SELECT pagina_num, texto FROM paginas "
                "WHERE texto IS NOT NULL ORDER BY pagina_num"
            )
            for page_number, text in cursor:
                yield page_number, text or ""
        finally:
            connection.close()
        return

    # Evita travar 90s+ tentando converter PDFs brutos gigantes (>200 MB, ex.: CAPA A CAPA de 2,8 GB)
    # via SMB quando os processos completos já estão disponíveis em *_Indexado.sqlite.
    try:
        if path.suffix.casefold() == PDF_EXTENSION and path.stat().st_size > 200 * 1024 * 1024:
            return
    except OSError:
        pass

    # Poppler evita o alto consumo do parser Python em processos gigantes.
    # O texto é lido página por página, sem carregar o PDF inteiro na RAM.
    if shutil.which("pdftotext"):
        with tempfile.TemporaryDirectory(prefix="sendero-pdf-") as directory:
            target = Path(directory) / "pages.txt"
            subprocess.run(["pdftotext", "-layout", str(path), str(target)],
                           check=True, timeout=90, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            with target.open(encoding="utf-8", errors="replace") as stream:
                page_number, lines = 1, []
                for line in stream:
                    parts = line.split("\f")
                    for index, part in enumerate(parts):
                        if index:
                            yield page_number, "".join(lines)
                            page_number, lines = page_number + 1, []
                        lines.append(part)
                if lines:
                    yield page_number, "".join(lines)
        return

    from pypdf import PdfReader

    reader = PdfReader(str(path))
    for page_number, page in enumerate(reader.pages, start=1):
        yield page_number, page.extract_text() or ""


def search_documents(
    root: Path,
    query: str,
    max_results: int = 20,
    process_number: str | None = None,
    any_term: bool = False,
) -> dict[str, Any]:
    """Busca termos em documentos locais, sem modificar a pasta pesquisada."""
    if not root.exists():
        raise ValueError(f"Pasta de documentos não encontrada: {root}")

    query_terms = _terms(query)
    if not query_terms:
        raise ValueError("A consulta precisa conter pelo menos um termo válido")

    results: list[dict[str, Any]] = []
    for path in _safe_files(root, process_number):
        try:
            for page_number, text in _text_pages(path):
                normalized = _normalize(text)
                matched_terms = [term for term in query_terms if term in normalized]
                terms_match = bool(matched_terms) and (
                    any_term or len(matched_terms) == len(query_terms)
                )
                if not terms_match:
                    continue
                results.append(
                    {
                        "document": str(path),
                        "page": page_number,
                        "matched_terms": matched_terms,
                        "snippet": _snippet(text, matched_terms),
                    }
                )
                if len(results) >= max_results:
                    return {
                        "root": str(root),
                        "process_number": process_number,
                        "query": query,
                        "match_mode": "any" if any_term else "all",
                        "results": results,
                    }
        except (OSError, ValueError, UnicodeError) as error:
            results.append({"document": str(path), "error": str(error)})
        except Exception as error:
            # Um documento corrompido não deve interromper a busca dos demais.
            results.append({"document": str(path), "error": f"falha ao ler documento: {error}"})

    return {
        "root": str(root),
        "process_number": process_number,
        "query": query,
        "match_mode": "any" if any_term else "all",
        "results": results,
    }


def search_many_documents(
    root: Path,
    queries: list[str],
    max_results: int = 20,
    process_number: str | None = None,
    stop_when: Callable[[str], bool] | None = None,
    checkpoint: Path | None = None,
    progress: Callable[[dict[str, Any]], None] | None = None,
    file_types: set[str] | None = None,
) -> dict[str, list[dict[str, Any]]]:
    """Busca várias consultas, podendo parar quando a evidência necessária aparece."""
    if not root.exists():
        raise ValueError(f"Pasta de documentos não encontrada: {root}")
    prepared = {query: _terms(query) for query in queries if _terms(query)}
    results = {query: [] for query in prepared}
    if not prepared:
        return results

    completed: dict[str, list[int]] = {}
    errors: dict[str, str] = {}
    in_progress: dict[str, Any] = {}
    if checkpoint and checkpoint.is_file():
        saved = json.loads(checkpoint.read_text(encoding="utf-8"))
        if saved.get("version") in {3, 4} and saved.get("queries") == queries and saved.get("root") == str(root):
            results.update(saved.get("results", {}))
            completed = saved.get("completed", {})
            errors = saved.get("errors", {})
            in_progress = saved.get("in_progress", {})
            if saved.get("version") == 3:
                refresh = {hit["document"] for hits in results.values() for hit in hits
                           if Path(hit.get("document", "")).suffix.casefold() in {".xlsx", ".xls"}}
                completed = {path: signature for path, signature in completed.items() if path not in refresh}
                results = {query: [hit for hit in hits if hit.get("document") not in refresh]
                           for query, hits in results.items()}

    def save() -> None:
        if checkpoint:
            checkpoint.parent.mkdir(parents=True, exist_ok=True)
            temporary = checkpoint.with_suffix(".tmp")
            temporary.write_text(json.dumps({"version": 4, "root": str(root), "queries": queries,
                "results": results, "completed": completed, "errors": errors,
                "in_progress": in_progress}, ensure_ascii=False), encoding="utf-8")
            temporary.replace(checkpoint)

    finished: set[str] = set()
    # Processa cada página uma única vez. A implementação anterior carregava
    # todos os documentos em memória e depois relia o texto para cada credor,
    # o que degradava muito com planilhas maiores e índices OCR remotos.
    for path in _safe_files(root, process_number, file_types):
        if len(finished) == len(prepared):
            break
        try:
            stat = path.stat()
            signature = [stat.st_size, stat.st_mtime_ns]
            if completed.get(str(path)) == signature:
                continue
            if progress:
                progress({"document": str(path), "status": "reading", "completed": len(completed)})
            pages = _text_pages(path)
            saved_cursor = in_progress.get(str(path), {})
            resume_at = saved_cursor.get("cursor", 0) if saved_cursor.get("signature") == signature else 0
            last_save = time.monotonic()
            for ordinal, (page_number, text) in enumerate(pages):
                if ordinal < resume_at:
                    continue
                active = [
                    (query, query_terms)
                    for query, query_terms in prepared.items()
                    if query not in finished
                ]
                if not active:
                    break
                normalized = _normalize(text)
                for query, query_terms in active:
                    if not all(term in normalized for term in query_terms):
                        # Pré-filtro barato antes de comparar grafias nas linhas.
                        significant = [term for term in query_terms if len(term) >= 4]
                        if not significant or not any(term[:4] in normalized for term in significant):
                            continue
                        windows = [line for line in text.splitlines() if len(line) <= 500]
                        # O SQLite OCR pode guardar uma página inteira numa
                        # única linha. Compara janelas próximas aos termos em
                        # vez de descartar essas páginas com grafia variante.
                        anchors = sorted(significant, key=len, reverse=True)[:2]
                        pattern = r"\b(?:" + "|".join(re.escape(term[:4]) for term in anchors) + r")\w*"
                        windows.extend(text[max(0, match.start()-140):match.start()+260]
                                       for match in re.finditer(pattern, normalized))
                        matching_lines = [line for line in dict.fromkeys(windows) if name_matches(query, line)]
                        if not matching_lines:
                            continue
                        snippet = "\n".join(matching_lines)
                        match_mode = "variant"
                    else:
                        snippet = _snippet(text, query_terms, radius=1200)
                        match_mode = "terms"
                    item = {
                            "document": str(path),
                            "page": page_number,
                            "matched_terms": query_terms,
                            "snippet": snippet,
                            "name_match_mode": match_mode,
                        }
                    from .enrichment import resolve_identity
                    identity = resolve_identity(query, [item])
                    item["identity_rank"] = (100 if identity.get("cpf_cnpj_confirmed") else 0) + min(
                        10, len(identity.get("identity_variant_evidence", [])))
                    if item not in results[query]:
                        results[query].append(item)
                    # O limite é de armazenamento, nunca de páginas consultadas.
                    # Conserva primeiro trechos com possíveis documentos.
                    results[query].sort(key=lambda hit: (hit.get("identity_rank", 0), bool(re.search(
                        r"\d{3}[. ]?\d{3}[. ]?\d{3}[- ]?\d{2}|\d{2}[. ]?\d{3}[. ]?\d{3}/?\d{4}[- ]?\d{2}",
                        hit.get("snippet", "")))), reverse=True)
                    results[query] = results[query][:max_results]
                    if stop_when is not None and stop_when(snippet):
                        finished.add(query)
                in_progress[str(path)] = {"signature": signature, "cursor": ordinal + 1}
                if time.monotonic() - last_save >= 30:
                    save()
                    if progress:
                        progress({"document": str(path), "status": "reading_pages", "position": ordinal + 1,
                                  "page": page_number, "completed": len(completed), "errors": len(errors)})
                    last_save = time.monotonic()
            completed[str(path)] = signature
            in_progress.pop(str(path), None)
            errors.pop(str(path), None)
        except Exception as error:
            errors[str(path)] = str(error)
        finally:
            save()
            if progress:
                progress({"document": str(path), "status": "error" if str(path) in errors else "read",
                          "completed": len(completed), "errors": len(errors)})
    save()
    return results


def crawl_lawyer_evidence(
    root: Path,
    queries: list[str],
    max_results: int = 10,
) -> dict[str, list[dict[str, Any]]]:
    """Busca uma vez por página e associa trechos de advogado/OAB ao credor."""
    if not root.is_dir():
        raise ValueError(f"Pasta de documentos não encontrada: {root}")
    prepared = {query: _terms(query) for query in queries if _terms(query)}
    results = {query: [] for query in prepared}
    finished: set[str] = set()
    for path in _safe_files(root):
        if len(finished) == len(prepared):
            break
        try:
            for page_number, text in _text_pages(path):
                if len(finished) == len(prepared):
                    break
                normalized = _normalize(text)
                if "advog" not in normalized and "oab" not in normalized:
                    continue
                snippet = _snippet(text, [term for term in ("advog", "oab") if term in normalized])
                for query, query_terms in prepared.items():
                    if query in finished:
                        continue
                    matched = sum(term in normalized for term in query_terms)
                    required = 1 if len(query_terms) == 1 else max(2, len(query_terms) // 2)
                    if matched < required:
                        continue
                    results[query].append({
                        "document": str(path),
                        "page": page_number,
                        "matched_terms": query_terms,
                        "snippet": snippet,
                    })
                    if len(results[query]) >= max_results:
                        finished.add(query)
        except Exception:
            continue
    return results
