from __future__ import annotations

import re
import sqlite3
import unicodedata
from pathlib import Path
from typing import Any, Iterable


TEXT_EXTENSIONS = {".txt", ".md", ".csv", ".json", ".xml", ".html", ".htm"}
PDF_EXTENSION = ".pdf"
SQLITE_EXTENSION = ".sqlite"


def _normalize(value: str) -> str:
    normalized = unicodedata.normalize("NFKD", value)
    return "".join(char for char in normalized if not unicodedata.combining(char)).casefold()


def _terms(query: str) -> list[str]:
    return [term for term in re.findall(r"\w+", _normalize(query), flags=re.UNICODE) if len(term) > 1]


def _snippet(text: str, query_terms: list[str], radius: int = 260) -> str:
    normalized = _normalize(text)
    positions = [normalized.find(term) for term in query_terms if normalized.find(term) >= 0]
    start = max(0, min(positions) - radius) if positions else 0
    end = min(len(text), start + radius * 2)
    return re.sub(r"\s+", " ", text[start:end]).strip()


def _process_token(process_number: str | None) -> str:
    return re.sub(r"\D", "", process_number or "")


def _safe_files(root: Path, process_number: str | None = None) -> Iterable[Path]:
    resolved_root = root.resolve()
    process_token = _process_token(process_number)
    root_matches_process = process_token and process_token in _process_token(str(root))
    for path in root.rglob("*"):
        if not path.is_file():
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
                for sibling in path.parent.iterdir()
                if sibling.is_file()
            )
            if has_sqlite_index:
                continue
        if (
            path.suffix.casefold() in TEXT_EXTENSIONS
            or path.suffix.casefold() == PDF_EXTENSION
            or path.suffix.casefold() == SQLITE_EXTENSION
        ):
            yield path


def _text_pages(path: Path) -> Iterable[tuple[int | None, str]]:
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
    if not root.is_dir():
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
) -> dict[str, list[dict[str, Any]]]:
    """Busca várias consultas em uma única leitura dos documentos locais."""
    if not root.is_dir():
        raise ValueError(f"Pasta de documentos não encontrada: {root}")
    prepared = {query: _terms(query) for query in queries if _terms(query)}
    results = {query: [] for query in prepared}
    if not prepared:
        return results

    pages: list[tuple[Path, int | None, str]] = []
    for path in _safe_files(root, process_number):
        try:
            pages.extend((path, page, text) for page, text in _text_pages(path))
        except (OSError, ValueError, UnicodeError):
            continue
        except Exception:
            continue

    for query, query_terms in prepared.items():
        for path, page_number, text in pages:
            normalized = _normalize(text)
            if not all(term in normalized for term in query_terms):
                continue
            results[query].append(
                {
                    "document": str(path),
                    "page": page_number,
                    "matched_terms": query_terms,
                    "snippet": _snippet(text, query_terms),
                }
            )
            if len(results[query]) >= max_results:
                break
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
    pages: list[tuple[Path, int | None, str]] = []
    for path in _safe_files(root):
        try:
            pages.extend((path, page, text) for page, text in _text_pages(path))
        except Exception:
            continue
    for path, page_number, text in pages:
        normalized = _normalize(text)
        if "advog" not in normalized and "oab" not in normalized:
            continue
        snippet = _snippet(text, [term for term in ("advog", "oab") if term in normalized])
        for query, query_terms in prepared.items():
            matched = sum(term in normalized for term in query_terms)
            required = 1 if len(query_terms) == 1 else max(2, len(query_terms) // 2)
            if matched < required or len(results[query]) >= max_results:
                continue
            results[query].append({
                "document": str(path),
                "page": page_number,
                "matched_terms": query_terms,
                "snippet": snippet,
            })
    return results
