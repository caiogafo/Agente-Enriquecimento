"""Catálogo compartilhado de rotas; números e snippets são relidos na origem."""
from __future__ import annotations

import json
import re
import sqlite3
from contextlib import contextmanager, closing
from pathlib import Path

from .document_search import _normalize, _text_pages, is_excluded_search_file, name_matches


@contextmanager
def _connect(database: Path):
    database.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(database, timeout=30)
    connection.execute('PRAGMA journal_mode=WAL')
    connection.execute('''CREATE TABLE IF NOT EXISTS routes (
        name TEXT NOT NULL, campaign TEXT NOT NULL, file TEXT NOT NULL,
        page INTEGER NOT NULL, sheet TEXT NOT NULL, PRIMARY KEY(name,campaign,file,page,sheet))''')
    try:
        with connection:
            yield connection
    finally:
        connection.close()


def _is_allowed_source(path: Path, allowed_roots) -> bool:
    if allowed_roots is None:
        return True
    try:
        resolved = path.resolve()
        return any(resolved.is_relative_to(root.resolve()) for root in allowed_roots)
    except (OSError, ValueError):
        return False


def register(database: Path, evidence: dict, campaign: str = '', *, trusted_locations=False, allowed_roots=None):
    """Aprende rotas com vínculo de identidade, sem acumular meras menções de nomes."""
    from .enrichment import resolve_identity
    rows = []
    for name, hits in evidence.items():
        for hit in hits:
            path = Path(hit.get('document', ''))
            if not path.is_absolute() or is_excluded_search_file(path) or not _is_allowed_source(path, allowed_roots):
                continue
            if not trusted_locations and not resolve_identity(name, [hit]).get('cpf_cnpj_confirmed'):
                continue
            sheet = hit.get('sheet') or ''
            match = re.match(r'^\[([^\]]+)\]', hit.get('snippet', ''))
            if match:
                sheet = match.group(1)
            if path.suffix.casefold() not in {'.xlsx', '.xls'}:
                sheet = ''
            rows.append((name, campaign, str(path), hit.get('page') or -1, sheet))
    with _connect(database) as connection:
        connection.executemany('INSERT OR IGNORE INTO routes VALUES (?,?,?,?,?)', rows)


def import_maps(database: Path, working_root: Path, *, allowed_roots=None):
    """Migra os mapas existentes, sem limitar o catálogo a uma campanha."""
    for path in working_root.glob('*/mapa-fontes-identidade.json'):
        try:
            data = json.loads(path.read_text())
        except (OSError, ValueError):
            continue
        evidence = {}
        for entry in data.get('identities', []):
            for loc in entry.get('locators', []):
                source = data.get('sources', {}).get(loc.get('source_id'), {})
                hit = {'document': source.get('file', ''),
                       'page': loc.get('index_page') or loc.get('row'),
                       'sheet': loc.get('sheet') or ''}
                for name in {entry['creditor_name'], entry.get('parent_record') or entry['creditor_name']}:
                    evidence.setdefault(name, []).append(hit)
        register(database, evidence, path.parent.name, trusted_locations=True, allowed_roots=allowed_roots)


def locations(database: Path, name: str, campaign: str = '') -> list[dict]:
    from .enrichment import _name_key
    with _connect(database) as connection:
        rows = connection.execute('SELECT name,campaign,file,page,sheet FROM routes').fetchall()
    key = _name_key(name)
    result = []
    for mapped, context, file, page, sheet in rows:
        exact = _name_key(mapped) == key
        if (exact or name_matches(name, mapped)) and not is_excluded_search_file(Path(file)):
            result.append({'mapped_name': mapped, 'campaign': context, 'file': file,
                           'page': None if page == -1 else page, 'sheet': sheet,
                           'name_match': 'exact' if exact else 'approximate_requires_review'})
    return sorted(result, key=lambda loc: (loc['campaign'] != campaign, loc['name_match'] != 'exact'))


def source_files(database: Path) -> list[Path]:
    with _connect(database) as connection:
        return [Path(row[0]) for row in connection.execute('SELECT DISTINCT file FROM routes')
                if not is_excluded_search_file(Path(row[0]))]


def _reread_xlsx(path: Path, refs: list[tuple[str, dict]], results: dict[str, list]) -> None:
    from openpyxl import load_workbook
    from .document_search import _normalize
    from .enrichment import normalize_identifier

    wanted_sheets = {loc['sheet'] for _, loc in refs if loc['sheet']}
    read_all_sheets = any(not loc['sheet'] for _, loc in refs)
    workbook = load_workbook(path, read_only=True, data_only=True)
    try:
        for sheet in workbook:
            if not read_all_sheets and sheet.title not in wanted_sheets:
                continue
            sheet_refs = [(name, loc) for name, loc in refs if not loc['sheet'] or loc['sheet'] == sheet.title]
            wanted_rows = {loc['page'] for _, loc in sheet_refs if isinstance(loc['page'], int) and loc['page'] >= 1}
            if not wanted_rows:
                continue
            max_row = max(wanted_rows)
            document_columns: dict[int, str] = {}
            name_columns: dict[int, str] = {}
            locked = False
            for row_number, values in enumerate(sheet.iter_rows(min_row=1, max_row=max_row, values_only=True), 1):
                if not locked and row_number <= 10:
                    new_docs, new_names = {}, {}
                    for index, value in enumerate(values):
                        if not isinstance(value, str) or not any(key in value.casefold() for key in ("nome", "cpf", "cnpj", "credor", "devedor", "contato", "cedente", "autor", "razao")):
                            continue
                        header = re.sub(r"[^a-z]", "", _normalize(value))
                        if header in {"cpf", "cnpj", "cpfcnpj", "cpfcnpjpoloativo", "cpfcnpjpolopassivo"}:
                            new_docs[index] = header
                        if header in {"nome", "nomeparte", "nomepoloativo", "nomepolopassivo", "credores", "credor", "nomedevedor", "nomedocredor", "nomecredor", "cedente", "nomecedente", "nomedocedente", "cliente", "nomecliente", "nomedocliente", "razaosocial", "nomerazaosocial", "contato", "autor"}:
                            new_names[index] = header
                    if new_docs and new_names:
                        document_columns, name_columns, locked = new_docs, new_names, True
                    elif not document_columns:
                        document_columns.update(new_docs)
                        name_columns.update(new_names)
                if row_number not in wanted_rows:
                    continue
                text = _format_sheet_row(sheet.title, values, document_columns, name_columns, normalize_identifier)
                for name, loc in sheet_refs:
                    if row_number != loc['page']:
                        continue
                    hit = {'document': str(path), 'page': row_number, 'snippet': text,
                           'mapped_name': loc['mapped_name'], 'source_reread': True}
                    if hit not in results[name]:
                        results[name].append(hit)
    finally:
        workbook.close()


def _reread_xls(path: Path, refs: list[tuple[str, dict]], results: dict[str, list]) -> None:
    import xlrd
    from .document_search import _normalize
    from .enrichment import normalize_identifier

    wanted_sheets = {loc['sheet'] for _, loc in refs if loc['sheet']}
    read_all_sheets = any(not loc['sheet'] for _, loc in refs)
    workbook = xlrd.open_workbook(str(path), on_demand=True)
    try:
        for sheet in workbook.sheets():
            if not read_all_sheets and sheet.name not in wanted_sheets:
                continue
            sheet_refs = [(name, loc) for name, loc in refs if not loc['sheet'] or loc['sheet'] == sheet.name]
            wanted_rows = sorted({loc['page'] for _, loc in sheet_refs if isinstance(loc['page'], int) and 1 <= loc['page'] <= sheet.nrows})
            if not wanted_rows:
                continue
            document_columns: dict[int, str] = {}
            name_columns: dict[int, str] = {}
            locked = False
            for r_idx in range(min(10, sheet.nrows)):
                if locked:
                    break
                values = sheet.row_values(r_idx)
                new_docs, new_names = {}, {}
                for index, value in enumerate(values):
                    if not isinstance(value, str) or not any(key in value.casefold() for key in ("nome", "cpf", "cnpj", "credor", "devedor", "contato", "cedente", "autor", "razao")):
                        continue
                    header = re.sub(r"[^a-z]", "", _normalize(value))
                    if header in {"cpf", "cnpj", "cpfcnpj", "cpfcnpjpoloativo", "cpfcnpjpolopassivo"}:
                        new_docs[index] = header
                    if header in {"nome", "nomeparte", "nomepoloativo", "nomepolopassivo", "credores", "credor", "nomedevedor", "nomedocredor", "nomecredor", "cedente", "nomecedente", "nomedocedente", "cliente", "nomecliente", "nomedocliente", "razaosocial", "nomerazaosocial", "contato", "autor"}:
                        new_names[index] = header
                if new_docs and new_names:
                    document_columns, name_columns, locked = new_docs, new_names, True
                elif not document_columns:
                    document_columns.update(new_docs)
                    name_columns.update(new_names)
            for row_number in wanted_rows:
                values = sheet.row_values(row_number - 1)
                text = _format_sheet_row(sheet.name, values, document_columns, name_columns, normalize_identifier)
                for name, loc in sheet_refs:
                    if row_number != loc['page']:
                        continue
                    hit = {'document': str(path), 'page': row_number, 'snippet': text,
                           'mapped_name': loc['mapped_name'], 'source_reread': True}
                    if hit not in results[name]:
                        results[name].append(hit)
    finally:
        workbook.release_resources()


def _format_sheet_row(sheet_name: str, values, document_columns: dict[int, str], name_columns: dict[int, str], normalize_identifier) -> str:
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
        return f"[{sheet_name}] " + "\n".join(dict.fromkeys(paired))
    candidates = [index for index in name_columns if index < len(values)
                  and isinstance(values[index], str) and any(char.isalpha() for char in values[index])]
    if len(document_columns) == len(candidates) == 1:
        document_column, header = next(iter(document_columns.items()))
        name_column = candidates[0]
        if max(document_column, name_column) < len(values):
            identifier = normalize_identifier(values[document_column], header.upper() if header in {"cpf", "cnpj"} else None)
            identifier = identifier or normalize_identifier(values[document_column])
            if identifier:
                clean_name = re.sub(r"\s+", " ", values[name_column]).strip()
                return f"[{sheet_name}] NOME: {clean_name} | CPF/CNPJ: {identifier}"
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
    return f"[{sheet_name}] {text}"


_CAMPAIGN_CONTAINER_MARKERS = (
    "painel sendero",
    "falencias",
    "recuperacoes judicias",
    "recuperandas",
    "aprovadas",
    "xx automacoes",
    "relatorios api escavador",
    "capa a capa",
)


def _matches_campaign_or_shared(path: Path, campaign: str, include_analitico: bool = False) -> bool:
    norm_path = _normalize(str(path))
    if "analitico" in norm_path:
        return include_analitico
    if not campaign or not campaign.strip():
        return True
    ignored = {"banco", "massa", "falida", "falencia", "sa", "ltda"}
    tokens = [
        tok for tok in re.findall(r"\w+", _normalize(campaign))
        if tok not in ignored and len(tok) >= 3
    ]
    if not tokens:
        return True
    # Só filtra arquivos que estão dentro de diretórios organizados por falência/campanha.
    # Bases gerais ou raízes de teste sem estrutura por falência continuam permitidas.
    if not any(marker in norm_path for marker in _CAMPAIGN_CONTAINER_MARKERS):
        return True
    words = re.findall(r"\w+", norm_path)
    from rapidfuzz.fuzz import ratio
    matched = 0
    for tok in tokens:
        if any(tok == w or tok in w or (len(w) >= 4 and len(tok) >= 5 and ratio(tok, w) >= 85) for w in words):
            matched += 1
    return matched >= len(tokens)


def reread(
    database: Path,
    queries: list[str],
    campaign: str = '',
    allowed_roots=None,
    progress=None,
    campaign_only: bool = False,
    include_analitico: bool = False,
):
    """Relê linhas/páginas apontadas. Nunca retorna CPF guardado em mapa antigo."""
    results = {name: [] for name in queries}
    errors = []
    grouped = {}
    for name in queries:
        for loc in locations(database, name, campaign):
            path = Path(loc['file'])
            if allowed_roots is not None and not _is_allowed_source(path, allowed_roots):
                continue
            if campaign_only and not _matches_campaign_or_shared(path, campaign, include_analitico=include_analitico):
                continue
            # Evita streaming lento de planilhas gigantes de outras campanhas quando o casamento é só aproximado.
            if (
                path.suffix.casefold() == '.xlsx'
                and loc.get('name_match') != 'exact'
                and isinstance(loc.get('page'), int)
                and loc['page'] > 5000
            ):
                continue
            grouped.setdefault(path, []).append((name, loc))
    total = len(grouped)
    for idx, (path, refs) in enumerate(grouped.items(), 1):
        if progress:
            progress(f'Relendo fonte mapeada ({idx}/{total}): {path.name}')
        try:
            suffix = path.suffix.casefold()
            if suffix == '.sqlite':
                # Endereçamento direto no índice original: não relê 40 mil páginas.
                with closing(sqlite3.connect(f'file:{path}?mode=ro', uri=True)) as connection:
                    pages = [(page, row[0]) for page in {loc['page'] for _, loc in refs}
                             if (row := connection.execute('SELECT texto FROM paginas WHERE pagina_num=?', (page,)).fetchone())]
                for page, text in pages:
                    for name, loc in refs:
                        if page != loc['page']:
                            continue
                        hit = {'document': str(path), 'page': page, 'snippet': text,
                               'mapped_name': loc['mapped_name'], 'source_reread': True}
                        if hit not in results[name]:
                            results[name].append(hit)
            elif suffix == '.xlsx':
                _reread_xlsx(path, refs, results)
            elif suffix == '.xls':
                _reread_xls(path, refs, results)
            else:
                stream = _text_pages(path)
                try:
                    for page, text in stream:
                        for name, loc in refs:
                            if page != loc['page']:
                                continue
                            if loc['sheet'] and not text.startswith('[' + loc['sheet'] + ']'):
                                continue
                            # A associação de nomes continua sendo validada pelo resolver.
                            hit = {'document': str(path), 'page': page, 'snippet': text,
                                   'mapped_name': loc['mapped_name'], 'source_reread': True}
                            if hit not in results[name]:
                                results[name].append(hit)
                finally:
                    close = getattr(stream, 'close', None)
                    if close:
                        close()
        except Exception as error:
            errors.append({'file': str(path), 'error': str(error)})
    return results, errors
