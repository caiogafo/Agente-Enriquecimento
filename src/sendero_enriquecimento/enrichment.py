from __future__ import annotations

import json
import hashlib
import os
import re
import unicodedata
import fcntl
import time
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any, Callable

from .document_search import (
    TEXT_EXTENSIONS,
    is_excluded_search_file,
    search_many_documents,
    name_matches,
)


CPF_CNPJ_RE = re.compile(
    r"(?<!\d)(?:\d{3}[. ]?\d{3}[. ]?\d{3}[- ]?\d{2}|\d{2}[. ]?\d{3}[. ]?\d{3}/?\d{4}[- ]?\d{2})(?!\d)"
)
LEGACY_CGC_RE = re.compile(
    r"(?<!\d)\d{3}[. ]*\d{3}[. ]*\d{3}[. /]*\d{4}[. -]*\d{2}(?!\d)"
)
LAWYER_RE = re.compile(
    r"(?:advogad[oa](?:\(a\))?\s*[:\-]?\s*)([A-ZÁÀÂÃÉÊÍÓÔÕÚÇ][^\n,;]{2,100}?)\s*[-–]\s*OAB\s*/?\s*([A-Z]{2})?\s*[- ]?\s*(\d{3,7})",
    re.IGNORECASE,
)
LEGAL_KEYWORDS = re.compile(
    r"\b(cess[aã]o|cedid[oa]|cession[aá]ri[oa]|transfer(?:iu|[êe]ncia)|pagamento|recebimento|quit[aá]?[çc][aã]o)\b",
    re.IGNORECASE,
)
DEBTOR_LIST_RE = re.compile(
    r"opera[cç][oõ]es\s+baixadas\s+como\s+preju[ií]zo|rela[cç][aã]o\s+de\s+devedor(?:es)?|\bdevedor\b\s+cpf/?cnpj",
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


def normalize_identifier(value: Any, kind: str | None = None) -> str | None:
    """Normaliza CPF/CGC legado e números Excel sem deslocar o dígito final."""
    if isinstance(value, (int, float)):
        if isinstance(value, float) and not value.is_integer():
            return None
        text = str(int(value))
    else:
        text = str(value or "").strip()
        if re.fullmatch(r"\d+\.0", text):
            text = text[:-2]
        text = re.sub(r"^(?:CPF|CNPJ|CGC)(?:/M[FE])?\s*[:nº° .-]*", "", text, flags=re.I)
        if re.search(r"[^0-9. /()-]", text) or text.startswith("-"):
            return None
    digits = re.sub(r"\D", "", text)
    if not digits:
        return None
    if kind is None and len(digits) == 11 and _valid_cpf(digits) and "/" not in text:
        return digits
    candidates = set()
    if len(digits) == 15:
        if digits[9:13] == "0000":
            candidates.add(digits[:9] + digits[13:])
        if digits.startswith("0"):
            candidates.add(digits[1:])
    else:
        if len(digits) <= 11 and kind != "CNPJ":
            candidates.add(digits.zfill(11))
        if len(digits) <= 14 and kind != "CPF":
            candidates.add(digits.zfill(14))
    valid = [candidate for candidate in candidates if _valid_cpf_cnpj(candidate)]
    if len(valid) == 1:
        return valid[0]
    if len(valid) == 2 and kind is None and "/" not in text:
        cpf_cand = next((c for c in valid if len(c) == 11), None)
        cnpj_cand = next((c for c in valid if len(c) == 14), None)
        if cpf_cand and cnpj_cand:
            # Evita descartar CPFs válidos de 10/11 dígitos cujo preenchimento com zeros
            # também fecha o dígito verificador de CNPJ (ex.: 00074820885804).
            branch = cnpj_cand[8:12]
            if not (1 <= int(branch) <= 20):
                return cpf_cand
    return None


def _identifier_values(text: str) -> list[str]:
    """Extrai documentos também quando o OCR insere espaços entre os dígitos."""
    values: list[str] = []
    patterns = [
        CPF_CNPJ_RE,
        # Exemplos do OCR: ``0689 180 268 0000 87`` e CPFs separados por espaço.
        re.compile(r"(?<!\d)(?:\d[. /-]?){11,16}(?!\d)"),
    ]
    for pattern in patterns:
        for match in pattern.finditer(text or ""):
            cleaned = re.sub(r"\D", "", match.group(0))
            if _valid_cpf_cnpj(cleaned) and cleaned not in values:
                values.append(cleaned)
    legacy = re.compile(r"(?<!\d)\d{3}[. ]*\d{3}[. ]*\d{3}[. /]*\d{4}[. -]*\d{2}(?!\d)")
    for match in legacy.finditer(text or ""):
        value = normalize_identifier(match.group(0))
        if value and value not in values:
            values.append(value)
    return values


def _extract_fields(evidence: list[dict[str, Any]], case_document: Any) -> dict[str, Any]:
    snippets = [str(item.get("snippet") or "") for item in evidence]
    text = "\n".join(snippets)
    identifiers = _identifier_values(text)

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
    # O importador pode deixar case_document vazio. Ainda assim, o cabeçalho
    # do banco não identifica nenhum dos credores relacionados na página.
    excluded_identifiers = {case_document_clean}
    if re.search(r"banco\s+crefisul", text, re.I):
        excluded_identifiers.add("52940350000131")
    creditor_identifiers = [
        value for value in identifiers if re.sub(r"\D", "", value) not in excluded_identifiers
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
    value = re.sub(r"\bs\s*[./]\s*a\b", "sa", value)
    value = re.sub(r"\b(cond)\.?\b", "condominio", value)
    value = re.sub(r"\b(imob)\.?\b", "imobiliario", value)
    value = re.sub(r"\b(comp)\.?\b", "componentes", value)
    value = re.sub(r"\b(adm)\.?\b", "administradora", value)
    value = re.sub(r"\b(c|p)\s*/\s*", "", value)
    value = re.sub(r"\b(s\s*/\s*c)\b", "", value)
    value = re.sub(r"[^a-z0-9]+", " ", value)
    value = re.sub(r"\b(?:de|da|do|das|dos|e)\b", " ", value)
    return re.sub(r"\s+", " ", value).strip()


def split_composite_creditor(name: str) -> list[str]:
    """Divide credores compostos por múltiplos indivíduos, preservando empresas."""
    clean = re.sub(r"\s+", " ", str(name or "")).strip()
    if not clean or re.search(
        r"\b(ltda|sociedade|industria|comercio|fundo|fundacao|associacao|cond|condominio|cartorio|livraria|hospital|cia)\b",
        clean,
        re.IGNORECASE,
    ):
        return []
    parts = [part.strip() for part in re.split(r"\s+e\s+|,\s*", clean, flags=re.IGNORECASE) if part.strip()]
    if len(parts) > 1 and all(len(part.split()) >= 3 for part in parts):
        return parts
    return []


def _slice_preceding_row(text: str, start: int, end: int, radius: int = 180) -> str:
    """Recorta o trecho imediatamente anterior a um CGC/CPF em tabelas OCR de linha única."""
    floor = max(0, start - radius)
    prev_newline = text.rfind("\n", floor, start)
    if prev_newline != -1:
        floor = prev_newline + 1
    prior = text[floor:start]
    prev_doc = None
    for pattern in (LEGACY_CGC_RE, CPF_CNPJ_RE):
        for match in pattern.finditer(prior):
            prev_doc = match.end()
    if prev_doc is not None:
        floor += prev_doc
    return text[floor:end]


def resolve_identity(creditor: str, evidence: list[dict[str, Any]], case_document: Any = None) -> dict[str, Any]:
    """Exige nome e documento na mesma linha, preservando fonte e conflitos."""
    matches: dict[str, list[dict[str, Any]]] = {}
    variants: list[dict[str, Any]] = []
    name = _name_key(creditor)
    if not name:
        return {"cpf_cnpj_confirmed": None, "identity_evidence": []}
    espolio_match = re.match(r"^\s*esp[oó]lio\s+(?:de\s+)?(.+)$", str(creditor or ""), re.IGNORECASE)
    deceased_name = _name_key(espolio_match.group(1)) if espolio_match else None
    deceased_raw = espolio_match.group(1).strip() if espolio_match else None

    for item in evidence:
        text = str(item.get("snippet") or "")
        is_debtor_list = bool(DEBTOR_LIST_RE.search(text))
        has_creditor_table_header = (
            not is_debtor_list
            and bool(re.search(r"cgc\s*/?\s*cpf|cgcicpf|lista\s+de\s+presen[cç]a|quotistas", text, re.IGNORECASE))
        )
        candidates_lines: list[tuple[str, str]] = [(line, line) for line in text.splitlines()]
        # Muitos índices OCR perderam todas as quebras de linha. Nesse caso
        # conserva o contexto imediatamente anterior e posterior a cada documento.
        for match in CPF_CNPJ_RE.finditer(text):
            slice_line = text[max(0, match.start() - 400):match.end()]
            context_tail = text[max(0, match.start() - 400):min(len(text), match.end() + 80)]
            candidates_lines.append((slice_line, context_tail))
        for match in LEGACY_CGC_RE.finditer(text):
            slice_line = _slice_preceding_row(text, match.start(), match.end())
            context_tail = text[max(0, match.start() - 200):min(len(text), match.end() + 80)]
            candidates_lines.append((slice_line, context_tail))

        for line, context in candidates_lines:
            if len(line) > 500:
                continue
            line_norm = _name_key(line)
            exact = name in line_norm
            death_cert_match = False
            if not exact and deceased_name and deceased_name in line_norm and re.search(
                r"certid[aã]o\s+de\s+[oó]bito", _folder_key(context)
            ):
                exact = True
                death_cert_match = True
            if not exact and not name_matches(creditor, line):
                continue

            active_target = deceased_raw if death_cert_match and deceased_raw else creditor
            active_line = line
            prefix_slice = ""
            matched_filename = False
            if exact:
                tokens = re.findall(r"\w+", _folder_key(active_target))
                tokens = [token for token in tokens if len(token) > 1]
                pattern = r"\b" + r"(?:\W+\w+){0,2}?\W+".join(re.escape(token) + r"\w*" for token in tokens)
                positions = list(re.finditer(pattern, _folder_key(line))) if tokens else []
                if positions:
                    tail_after_name = _folder_key(line[positions[-1].end():positions[-1].end() + 30])
                    if re.match(r"^\.(?:pdf|docx?|xlsx?)\b|^\s+documento\s+n[uú]mero", tail_after_name):
                        matched_filename = True
                    prefix_slice = line[max(0, positions[-1].start() - 90):positions[-1].end()]
                    active_line = line[positions[-1].start():]

            identifiers = _extract_fields([{"snippet": active_line}], case_document)["cpf_cnpj_candidates"]
            used_death_prefix = False
            if not identifiers and death_cert_match and prefix_slice and re.search(
                r"\bcpf\b", prefix_slice, re.IGNORECASE
            ):
                identifiers = _extract_fields([{"snippet": prefix_slice}], case_document)["cpf_cnpj_candidates"]
                if identifiers:
                    active_line = prefix_slice
                    used_death_prefix = True
            identifiers = [value for value in identifiers if value != "52940350000131"]
            if len(identifiers) == 1:
                company = bool(re.search(
                    r"\b(cond|condominio|cia|paroquia|lt|ltda|sa|fundacao|associacao|assoc|acad|academia|"
                    r"soc|sociedade|fundo|industria|cartorio|livr|livraria|hospital|adm|administradora|"
                    r"financiadora|financ|coml|comercial|grafica|graf|agropecuaria|distr|distribuidora)\b",
                    name,
                ))
                ctx_key = _folder_key(context)
                local_ctx = _folder_key(context[positions[-1].start():]) if exact and positions else _folder_key(active_line)
                related_party = matched_filename or is_debtor_list
                related_party = related_party or bool(re.search(
                    r"sucessor|sucedid|herdeir|inventariant|representad[oa]|representante|procurador|socios?",
                    ctx_key,
                ))
                related_party = related_party or bool(re.search(
                    r"testemunha|assinou\s+como\s+testemunha|outorgante",
                    local_ctx,
                ))
                related_party = related_party or ("fundo" in name and "administrador" in ctx_key)
                related_party = related_party or bool(re.search(r"nomeia.*escritorio|cessionari", ctx_key))
                related_party = related_party or bool(re.search(r"atraves de|intermedio de|na pessoa de|por seus?\s+advogad", ctx_key))
                related_party = related_party or bool(re.search(r"seu\s+patrono|sua\s+patrona", ctx_key))
                related_party = related_party or bool(re.search(r"\bpoderes\b|\bmandato\b|ad judicia", _folder_key(active_line)))
                related_party = related_party or "[CPF_CNPJ_NAO_INFORMADO]" in context
                incompatible = (company and len(identifiers[0]) == 11) or (not company and len(identifiers[0]) == 14)

                # Em tabelas de assembleia/quotistas ("CGC/CPF" no topo da página), o nome
                # aparece seguido diretamente pelo CGC/CPF legado de 15 dígitos na mesma linha.
                legacy_table_labelled = False
                if has_creditor_table_header and exact and not matched_filename and positions:
                    m_leg = LEGACY_CGC_RE.search(active_line)
                    if m_leg:
                        name_len = positions[-1].end() - positions[-1].start()
                        gap = active_line[name_len:m_leg.start()]
                        if 0 <= len(gap) <= 25 and not re.search(r"[A-Za-zÀ-ÿ]{3,}", gap):
                            legacy_table_labelled = True

                labelled = bool(re.search(
                    r"c\s*\.?\s*p\s*\.?\s*f|c\s*\.?\s*n\s*\.?\s*p\s*\.?\s*j|\bcgc\b",
                    active_line[-100:] if not used_death_prefix else active_line,
                    re.I,
                )) or legacy_table_labelled
                source = {
                    "document": item.get("document"),
                    "page": item.get("page"),
                    "snippet": active_line,
                    "cpf_cnpj": identifiers[0],
                    "name_match": "exact" if exact else "variant",
                }
                if exact and labelled and not related_party and not incompatible:
                    matches.setdefault(identifiers[0], []).append(source)
                else:
                    variants.append(source)
    confirmed = next(iter(matches)) if len(matches) == 1 else None
    conflicts_resolved: dict[str, list[dict[str, Any]]] = {}
    if not confirmed and len(matches) > 1:
        # Se todos os CNPJs conflitantes compartilham a mesma raiz (8 dígitos) e um deles é a matriz (/0001),
        # desempata pela matriz preservando as filiais para auditoria.
        keys = list(matches.keys())
        if all(len(k) == 14 for k in keys) and len({k[:8] for k in keys}) == 1:
            matrizes = [k for k in keys if k[8:12] == "0001"]
            if len(matrizes) == 1:
                confirmed = matrizes[0]
                conflicts_resolved = {k: v for k, v in matches.items() if k != confirmed}
    return {
        "cpf_cnpj_confirmed": confirmed,
        "identity_evidence": matches.get(confirmed, []),
        "identity_conflicts": {} if confirmed else (matches if len(matches) > 1 else {}),
        "identity_conflicts_resolved": conflicts_resolved,
        "identity_variant_evidence": variants,
        "identity_status": "CONFIRMADO" if confirmed else "CONFLITO" if matches else "PENDENTE",
    }


def resolve_reviewed_identity(creditor: str, evidence: list[dict[str, Any]],
                              case_document: Any, aliases: dict[str, list[str]], campaign: str = "") -> dict[str, Any]:
    identity = resolve_identity(creditor, evidence, case_document)
    tokens = [token for token in _name_key(campaign).split()
              if token not in {"banco", "massa", "falida", "falencia", "sa", "ltda"}]
    if tokens:
        same_case = [hit for hit in evidence if all(token in _folder_key(
            str(hit.get("document", "")) + " " + str(hit.get("snippet", ""))) for token in tokens)]
        primary = resolve_identity(creditor, same_case, case_document)
        if primary.get("cpf_cnpj_confirmed"):
            # Um homônimo de outra campanha não invalida a qualificação
            # documentada no processo que está sendo enriquecido.
            primary["cross_case_evidence"] = [hit for hit in evidence if hit not in same_case]
            identity = primary
    approved = []
    sources = [hit for hit in evidence if (not tokens or all(token in _folder_key(
                   str(hit.get('document', '')) + ' ' + str(hit.get('snippet', ''))) for token in tokens)
                   or 'analitico' in _folder_key(str(hit.get('document', ''))))
               and not is_excluded_search_file(Path(hit["document"]))]
    for alias in aliases.get(creditor, []):
        reviewed = resolve_identity(alias, sources, case_document)
        if reviewed.get("cpf_cnpj_confirmed"):
            approved.append(reviewed)
    values = {entry["cpf_cnpj_confirmed"] for entry in approved}
    if len(values) == 1 and not identity.get("cpf_cnpj_confirmed") and identity.get("identity_status") != "CONFLITO":
        identity.update(approved[0])
        identity["reviewed_aliases"] = aliases[creditor]
    return identity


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
    if not scored or scored[0][0] < 0.90:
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
            if is_excluded_search_file(path):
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
        f"/run/user/{os.getuid()}/gvfs/smb-share:server=10.100.0.3,share=originacao"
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


def _matches_campaign_dir(dir_name: str, campaign_tokens: list[str]) -> bool:
    if not campaign_tokens:
        return False
    ignored = {"banco", "massa", "falida", "falencia", "sa", "ltda"}
    dir_words = [word for word in _name_key(dir_name).split() if word not in ignored]
    if not dir_words:
        return False
    joined_campaign = "".join(campaign_tokens)
    joined_dir = "".join(dir_words)
    if len(joined_campaign) >= 6 and joined_campaign in joined_dir:
        return True
    matched = 0
    for token in campaign_tokens:
        if token in dir_words:
            matched += 1
        elif len(token) >= 5 and any(SequenceMatcher(None, token, word).ratio() >= 0.85 for word in dir_words):
            matched += 1
    return matched >= len(campaign_tokens)


def _prioritized_smb_targets(
    smb_roots: list[Path],
    campaigns: set[str],
    include_analitico: bool = False,
) -> tuple[list[tuple[Path, set[str]]], list[tuple[Path, set[str]]]]:
    """Ordena fontes exclusivamente no SMB filtradas pela falência/campanha digitada."""
    structured_exts = TEXT_EXTENSIONS | {".xlsx", ".xls", ".sqlite", ".docx", ".pptx"}
    ignored = {"banco", "massa", "falida", "falencia", "sa", "ltda"}
    campaign_tokens = sorted({
        token
        for campaign in campaigns
        for token in _name_key(campaign).split()
        if token not in ignored and len(token) >= 3
    })

    priority_structured: list[Path] = []
    campaign_pdfs: list[Path] = []

    def add_campaign_children(parent: Path) -> None:
        if not parent.is_dir():
            return
        try:
            children = sorted(parent.iterdir())
        except OSError:
            return
        for child in children:
            if child.name.startswith(".") or child.name.startswith("~$"):
                continue
            if not _matches_campaign_dir(child.name, campaign_tokens):
                continue
            if child.is_dir():
                priority_structured.append(child)
                campaign_pdfs.append(child)
            elif child.is_file() and not is_excluded_search_file(child):
                suffix = child.suffix.casefold()
                if suffix == ".pdf":
                    campaign_pdfs.append(child)
                elif suffix in structured_exts:
                    priority_structured.append(child)

    by_share = {root.name: root for root in smb_roots}
    publico_root = next((root for name, root in by_share.items() if name.endswith("share=publico")), None)
    juridico_root = next((root for name, root in by_share.items() if name.endswith("share=juridico")), None)
    ferramentas_root = next((root for name, root in by_share.items() if name.endswith("share=ferramentas")), None)
    originacao_root = next((root for name, root in by_share.items() if name.endswith("share=originacao")), None)

    # 1. Bases gerais compartilhadas (opcional — desativado por padrão)
    if include_analitico:
        if publico_root is not None and (publico_root / "Analitico").is_dir():
            priority_structured.append(publico_root / "Analitico")
        if originacao_root is not None:
            orig_analitico = originacao_root / "3. TECNOLOGIA E ENRIQUECIMENTO/Analitico"
            if orig_analitico.is_dir():
                priority_structured.append(orig_analitico)
            maisa_dir = originacao_root / "MAISA - ÁREA DE TRABALHIO"
            if maisa_dir.is_dir():
                try:
                    for entry in sorted(maisa_dir.iterdir()):
                        if entry.is_file() and not entry.name.startswith("~$") and not is_excluded_search_file(entry):
                            if "analitico" in entry.name.casefold() or _matches_campaign_dir(entry.name, campaign_tokens):
                                if entry.suffix.casefold() in structured_exts:
                                    priority_structured.append(entry)
                except OSError:
                    pass

    # 2. Pastas e arquivos da falência digitada em Originação
    if originacao_root is not None:
        add_campaign_children(originacao_root)
        enriq = originacao_root / "3. TECNOLOGIA E ENRIQUECIMENTO/ORIGINAÇÃO 5.0/ENRIQUECIMENTO"
        if enriq.is_dir():
            for sub in sorted(enriq.iterdir()):
                if sub.is_dir() and "template" not in sub.name.casefold():
                    add_campaign_children(sub)
        tec = originacao_root / "3. TECNOLOGIA E ENRIQUECIMENTO"
        if tec.is_dir():
            for sub in sorted(tec.iterdir()):
                if sub.is_dir() and "capa a capa" in sub.name.casefold():
                    add_campaign_children(sub)
        add_campaign_children(originacao_root / "CAPA A CAPA - ORIGINAÇÃO")
        add_campaign_children(originacao_root / "0. ORIGINAÇÃO - ATUAL/1. FALÊNCIAS")
        add_campaign_children(originacao_root / "0. ORIGINAÇÃO - ATUAL/2. RJ")
        falencias = originacao_root / "1. FALÊNCIAS"
        if falencias.is_dir():
            for sub in sorted(falencias.iterdir()):
                if sub.is_dir():
                    add_campaign_children(sub)
        rjs = originacao_root / "2. RECUPERAÇÕES JUDICIAS"
        if rjs.is_dir():
            add_campaign_children(rjs)
            for sub in sorted(rjs.iterdir()):
                if sub.is_dir() and "rj" in sub.name.casefold():
                    add_campaign_children(sub)

    # 3. Pastas e arquivos da falência digitada em Ferramentas
    if ferramentas_root is not None:
        add_campaign_children(ferramentas_root)
        painel = ferramentas_root / "PAINEL SENDERO"
        if painel.is_dir():
            for sub in sorted(painel.iterdir()):
                if sub.is_dir():
                    add_campaign_children(sub)
        ferr_orig = ferramentas_root / "Originação"
        if ferr_orig.is_dir():
            add_campaign_children(ferr_orig)
            for sub in sorted(ferr_orig.iterdir()):
                if sub.is_dir():
                    add_campaign_children(sub)

    # 4. Pastas e arquivos da falência digitada em Jurídico e Público
    if juridico_root is not None:
        add_campaign_children(juridico_root)
        add_campaign_children(juridico_root / "3 - FALÊNCIAS E RECUPERANDAS")
        add_campaign_children(juridico_root / "4 - CAPA A CAPA")
        add_campaign_children(juridico_root / "0 - TECNOLOGIA - INSUMOS/RELATÓRIOS API ESCAVADOR")
        add_campaign_children(juridico_root / "0 - TECNOLOGIA - INSUMOS/2. OCRS - CAPA A CAPA E TERMOS")
        add_campaign_children(juridico_root / "12 - ENVIAR AO FUNDO - NOX")
        add_campaign_children(juridico_root / "13 - L.Os - NOX")
        add_campaign_children(juridico_root / "17 - CDT - REGISTROS")
    if publico_root is not None:
        add_campaign_children(publico_root)

    # Dedup preservando ordem
    priority_structured = list(dict.fromkeys(priority_structured))
    campaign_pdfs = sorted(
        list(dict.fromkeys(campaign_pdfs)),
        key=lambda p: ("03 - Localiza Termos" not in str(p), str(p)),
    )

    ordered_roots = sorted(
        smb_roots,
        key=lambda p: (
            "share=publico" not in p.name,
            "share=juridico" not in p.name,
            "share=ferramentas" not in p.name,
            p.name,
        ),
    )

    fast_stage = (
        [(path, structured_exts) for path in priority_structured]
        + [(path, {".pdf"}) for path in campaign_pdfs]
    )
    fallback_stage = (
        [(root, structured_exts) for root in ordered_roots]
        + [(root, {".pdf"}) for root in ordered_roots]
    )
    return fast_stage, fallback_stage


def _format_oab_code(raw: str) -> str:
    text = str(raw or "").strip().upper()
    if not text:
        return ""
    m = re.fullmatch(r"([A-Z]{2})\s*0*(\d+)([A-Z]?)", re.sub(r"[^A-Z0-9]", "", text))
    if not m:
        return text if "OAB" in text else f"OAB {text}"
    uf, num, suf = m.groups()
    if len(num) > 3:
        num = f"{num[:-3]}.{num[-3:]}"
    suffix = f"-{suf}" if suf else ""
    return f"OAB/{uf} {num}{suffix}"


def _load_polo_lawyers(smb_roots: list[Path], campaigns: set[str]) -> tuple[dict[str, list[str]], dict[str, list[str]]]:
    """Extrai advogados e OABs do polo ATIVO a partir dos relatorio_polo_*.xlsx da campanha."""
    from openpyxl import load_workbook

    ignored = {"banco", "massa", "falida", "falencia", "sa", "ltda"}
    campaign_tokens = sorted({
        token
        for campaign in campaigns
        for token in _name_key(campaign).split()
        if token not in ignored and len(token) >= 3
    })
    by_doc: dict[str, list[str]] = {}
    by_name: dict[str, list[str]] = {}
    if not campaign_tokens:
        return by_doc, by_name

    polo_files: list[Path] = []
    for root in smb_roots:
        if not root.name.endswith("share=ferramentas"):
            continue
        base = root / "PAINEL SENDERO/05 - Gerador Ativo-Passivo"
        if not base.is_dir():
            continue
        try:
            for child in sorted(base.iterdir()):
                if child.is_dir() and _matches_campaign_dir(child.name, campaign_tokens):
                    for f in sorted(child.glob("relatorio_polo*.xlsx")):
                        if not f.name.startswith("~$") and not is_excluded_search_file(f):
                            polo_files.append(f)
        except OSError:
            continue

    def _add(target: dict[str, list[str]], key: str, entry: str) -> None:
        if not key or not entry:
            return
        bucket = target.setdefault(key, [])
        if entry not in bucket:
            bucket.append(entry)

    for path in polo_files:
        try:
            wb = load_workbook(path, read_only=True, data_only=True)
        except Exception:
            continue
        try:
            if "PARTES_DETALHE" not in wb.sheetnames:
                continue
            ws = wb["PARTES_DETALHE"]
            rows_iter = ws.iter_rows(values_only=True)
            header = [str(h or "").strip().casefold() for h in (next(rows_iter, None) or [])]
            if not header:
                continue
            idx_name = header.index("nome_parte") if "nome_parte" in header else -1
            idx_doc = header.index("cpf_cnpj") if "cpf_cnpj" in header else -1
            idx_polo = header.index("polo") if "polo" in header else -1
            idx_adv = header.index("advogado") if "advogado" in header else -1
            idx_oab = header.index("oab") if "oab" in header else -1
            if idx_adv < 0 or (idx_name < 0 and idx_doc < 0):
                continue
            for row in rows_iter:
                if idx_polo >= 0 and idx_polo < len(row):
                    polo_val = str(row[idx_polo] or "").strip().upper()
                    if polo_val and polo_val != "ATIVO":
                        continue
                adv_raw = str(row[idx_adv] or "").strip() if idx_adv < len(row) else ""
                if not adv_raw or adv_raw in {"—", "-", "N/A"}:
                    continue
                oab_raw = str(row[idx_oab] or "").strip() if 0 <= idx_oab < len(row) else ""
                adv_names = [a.strip() for a in adv_raw.split("|") if a.strip()]
                oab_codes = [o.strip() for o in oab_raw.split("|") if o.strip()]
                entries: list[str] = []
                for pos, adv_name in enumerate(adv_names):
                    oab_str = _format_oab_code(oab_codes[pos]) if pos < len(oab_codes) else ""
                    entry = f"{adv_name} - {oab_str}" if oab_str else adv_name
                    entries.append(entry)
                    # Indexa também o próprio advogado pelo nome (para casos em que o credor é o próprio advogado)
                    adv_key = _name_key(adv_name)
                    if adv_key and oab_str:
                        _add(by_name, adv_key, entry)
                doc_digits = re.sub(r"\D", "", str(row[idx_doc] or "")) if 0 <= idx_doc < len(row) else ""
                if len(doc_digits) in {11, 14} and doc_digits != "52940350000131":
                    for e in entries:
                        _add(by_doc, doc_digits, e)
                party_name = _name_key(row[idx_name]) if 0 <= idx_name < len(row) else ""
                if party_name:
                    for e in entries:
                        _add(by_name, party_name, e)
        finally:
            wb.close()
    return by_doc, by_name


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
    # A descrição pode citar o CNPJ de administradora, sucessora ou advogado.
    # Somente o resolvedor de identidade pode selecionar o documento do credor.
    assignment = str(row.get("assignment") or "")
    assignee = None
    match = re.search(r"cedeu\s+à\s+(.+?)(?:\s+\(|$)", assignment, re.I)
    if match:
        assignee = match.group(1).strip()
    return {
        "reference_workbook": str(path),
        "reference_name_process": row.get("name_process"),
        "reference_cpf_cnpj": None,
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
    progress: Callable[[str], None] | None = None,
    map_only: bool = False,
    identity_reviewer=None,
    full_server_fallback: bool = False,
    include_analitico: bool = False,
    enable_web_search: bool = False,
    enable_assertiva: bool = False,
    bankrupt_city: str = "",
) -> dict[str, Any]:
    """Relê o catálogo geral antes de descobrir novas fontes em todo o SMB."""
    if not queue_json.is_file():
        raise ValueError(f"Fila não encontrada: {queue_json}")
    if reference_workbook and is_excluded_search_file(reference_workbook):
        raise ValueError(
            "As planilhas finais do Banco Crefisul não podem ser usadas como fonte de dados"
        )
    payload = json.loads(queue_json.read_text(encoding="utf-8"))
    alias_path = queue_json.parent / "aliases-revisados.json"
    aliases = json.loads(alias_path.read_text(encoding="utf-8")) if alias_path.exists() else {}
    records = payload.get("records", [])
    campaigns = {str(record.get("campaign") or "").strip() for record in records}
    gvfs_root = Path(f"/run/user/{os.getuid()}/gvfs")
    smb_roots = sorted(
        path for path in gvfs_root.glob("smb-share:server=10.100.0.3,share=*")
        if path.is_dir()
    )
    if not smb_roots or (any("share=" in p.name for p in smb_roots) and len(smb_roots) < 4):
        from .smb_mount import ensure_smb_shares_mounted
        mounted = ensure_smb_shares_mounted(progress=progress)
        if mounted:
            smb_roots = mounted
    if not smb_roots:
        raise ValueError(f"Nenhum compartilhamento do servidor SMB montado: {gvfs_root}")
    # O usuário autorizou a pesquisa em todo o servidor. Os dois arquivos
    # finais proibidos são filtrados em document_search._safe_files().
    search_roots = smb_roots
    folders = sorted(
        smb_roots,
        key=lambda path: ("share=publico" not in path.name, "share=juridico" not in path.name, path.name),
    )

    # Resolve fontes auxiliares somente nas pastas conhecidas da campanha.
    if reference_workbook is None:
        for campaign in sorted(campaigns):
            for base in _server_reference_roots(panel_root, campaign):
                candidates = sorted(base.glob("*Advogados*Ces*.xlsx"))
                reference_workbook = next((path for path in candidates
                    if not path.name.startswith("~$") and not is_excluded_search_file(path)), None)
                if reference_workbook:
                    break
            if reference_workbook:
                break
    reference_rows = read_reference_workbook(reference_workbook) if reference_workbook else []

    member_map: dict[str, list[str]] = {}
    all_queries: set[str] = set()
    for record in records:
        creditor = str(record.get("creditor_name") or "").strip()
        if not creditor:
            continue
        members = split_composite_creditor(creditor)
        if members:
            member_map[creditor] = members
            all_queries.update(members)
        all_queries.add(creditor)
    queries = sorted(all_queries)

    from .source_map import import_maps, register, reread, source_files
    working_root = queue_json.parent.parent
    database = working_root / 'mapa-fontes.sqlite'
    import_maps(database, working_root, allowed_roots=smb_roots)
    campaign_context = next(iter(campaigns)) if len(campaigns) == 1 else ''
    if progress:
        progress('Consultando o mapa geral de fontes e relendo as evidências originais')
    searches, map_errors = reread(
        database,
        queries,
        campaign_context,
        allowed_roots=smb_roots,
        progress=progress,
        campaign_only=bool(campaign_context),
        include_analitico=include_analitico,
    )

    ai_reviews: dict[str, dict[str, Any]] = {}
    reviewed_inputs: dict[str, str] = {}
    cases = {record.get('creditor_name'): record.get('case_document') for record in records}

    def _is_query_confirmed(query: str) -> bool:
        if resolve_reviewed_identity(query, searches[query], cases.get(query), aliases, campaign_context).get('cpf_cnpj_confirmed'):
            return True
        return ai_reviews.get(query, {}).get('status') == 'VALIDADO'

    def pending_queries() -> list[str]:
        pending: list[str] = []
        for query in queries:
            if query in member_map:
                # Para credores compostos, pesquisamos os membros individualmente.
                continue
            if not _is_query_confirmed(query):
                pending.append(query)
        return pending

    def review_pending() -> None:
        if not identity_reviewer:
            return
        for query in pending_queries():
            case_clean = re.sub(r'\D', '', str(cases.get(query) or ''))
            ignored_ids = {x for x in (case_clean, '52940350000131') if x}
            id_hits = [
                hit for hit in searches[query]
                if any(v not in ignored_ids for v in _identifier_values(str(hit.get('snippet') or '')))
            ]
            if not id_hits:
                continue
            fingerprint = hashlib.sha256(json.dumps(id_hits, sort_keys=True).encode()).hexdigest()
            if reviewed_inputs.get(query) == fingerprint:
                continue
            reviewed_inputs[query] = fingerprint
            if progress:
                progress(f'Gemini ({identity_reviewer.model}): analisando evidências de {query}')
            review = identity_reviewer.review(query, id_hits, output_json.parent / 'gemini-cache', cases.get(query))
            if progress:
                status = review.get('status', 'DESCONHECIDO')
                if status == 'ERRO_IA':
                    progress('Gemini interrompido nesta execução: ' + review.get('error', 'Falha na análise'))
                elif status != 'SEM_EVIDENCIA_PARA_IA':
                    model_used = review.get('model') or identity_reviewer.model
                    doc_part = f" → {review['cpf_cnpj']}" if review.get('cpf_cnpj') else ""
                    progress(f'Gemini ({model_used}): {query} [{status}{doc_part}]')
            if query not in ai_reviews or review.get('status') not in {'LIMITE_OU_ERRO_IA', 'SEM_EVIDENCIA_PARA_IA'}:
                ai_reviews[query] = review
            if review.get('status') == 'VALIDADO' and review['evidence'] not in searches[query]:
                searches[query].append(review['evidence'])

    def _candidate_pdf_pages(query: str) -> list[tuple[Path, int]]:
        candidates: list[tuple[int, Path, int]] = []
        seen_pages: set[tuple[str, int]] = set()
        for hit in searches.get(query, []):
            doc_str = str(hit.get('document') or '')
            page = hit.get('page')
            if not doc_str or not isinstance(page, int) or page < 1:
                continue
            doc_path = Path(doc_str)
            if doc_path.suffix.casefold() == '.sqlite':
                pdf_path = doc_path.with_name(doc_path.name.replace('_Indexado.sqlite', '.pdf'))
                if not pdf_path.is_file():
                    pdf_path = doc_path.with_suffix('.pdf')
                if not pdf_path.is_file():
                    continue
            elif doc_path.suffix.casefold() == '.pdf':
                pdf_path = doc_path
            else:
                continue
            if is_excluded_search_file(pdf_path):
                continue
            try:
                # Evita timeout do pdftoppm em PDFs gigantes (ex.: >150 MB via GVFS SMB).
                if pdf_path.stat().st_size > 150 * 1024 * 1024:
                    continue
            except OSError:
                continue
            key = (str(pdf_path), page)
            if key in seen_pages:
                continue
            seen_pages.add(key)
            snippet = str(hit.get('snippet') or '')
            if DEBTOR_LIST_RE.search(snippet):
                continue
            score = 0
            if re.search(r'lista\s+de\s+presen[cç]a|quotistas|cgc\s*/?\s*cpf|cgcicpf|certid[aã]o\s+de\s+[oó]bito', snippet, re.I):
                score += 10
            if re.search(r'\b\d{3}[. ]?\d{3}[. ]?\d{3}', snippet):
                score += 4
            if hit.get('name_match_mode') == 'terms':
                score += 2
            candidates.append((score, pdf_path, page))
        candidates.sort(key=lambda item: item[0], reverse=True)
        return [(pdf, pg) for _, pdf, pg in candidates[:2]]

    def review_pending_pdf_pages() -> None:
        if not identity_reviewer or not hasattr(identity_reviewer, 'review_pdf_page'):
            return
        for query in pending_queries():
            if getattr(identity_reviewer, 'disabled', False) or identity_reviewer.calls >= identity_reviewer.max_calls:
                break
            if ai_reviews.get(query, {}).get('status') == 'VALIDADO':
                continue
            for pdf_path, page_num in _candidate_pdf_pages(query):
                if getattr(identity_reviewer, 'disabled', False) or identity_reviewer.calls >= identity_reviewer.max_calls:
                    break
                if progress:
                    progress(f'Gemini Vision: inspecionando {pdf_path.name} p.{page_num} para {query}')
                review = identity_reviewer.review_pdf_page(
                    query,
                    pdf_path,
                    page_num,
                    output_json.parent / 'gemini-cache',
                    cases.get(query),
                    allowed_roots=smb_roots,
                )
                if review.get('status') == 'VALIDADO':
                    ai_reviews[query] = review
                    if review['evidence'] not in searches[query]:
                        searches[query].append(review['evidence'])
                    break
                if review.get('status') == 'PROPOSTA_PARA_REVISAO' and ai_reviews.get(query, {}).get('status') != 'VALIDADO':
                    ai_reviews[query] = review

    if map_only:
        review_pending()

    discovery_deferred = False
    search_limit = max(max_results, 50)
    with (working_root / 'descoberta-fontes.lock').open('a') as lease:
        acquired = False
        while not map_only and not acquired and pending_queries():
            try:
                fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
            except BlockingIOError:
                if progress:
                    progress('Aguardando a descoberta geral em andamento; a busca dos pendentes será retomada automaticamente.')
                time.sleep(10)
                refreshed, errors = reread(
                    database,
                    queries,
                    campaign_context,
                    allowed_roots=smb_roots,
                    campaign_only=bool(campaign_context),
                    include_analitico=include_analitico,
                )
                map_errors.extend(errors)
                for query, hits in refreshed.items():
                    searches[query] = hits
        discovery_deferred = map_only and bool(pending_queries())
        if acquired:
            seen_sqlite_names: set[str] = set()

            def run_scan(target: Path, file_types: set[str] | None) -> None:
                active_queries = pending_queries()
                if not active_queries:
                    return
                if target.is_file() and target.suffix.casefold() == ".sqlite":
                    if target.name.casefold() in seen_sqlite_names:
                        return
                    seen_sqlite_names.add(target.name.casefold())
                if target.is_dir() and file_types is not None and ".sqlite" in file_types:
                    # Evita reler cópia duplicada do mesmo *_Indexado.sqlite em outro compartilhamento
                    try:
                        sqlites = [p for p in target.rglob("*.sqlite") if p.is_file()]
                    except OSError:
                        sqlites = []
                    if sqlites and all(p.name.casefold() in seen_sqlite_names for p in sqlites):
                        file_types = set(file_types) - {".sqlite"}
                        if not file_types:
                            return
                    else:
                        for p in sqlites:
                            seen_sqlite_names.add(p.name.casefold())
                if progress:
                    progress(f'Buscando pendentes na fonte: {target}')
                ck_key = f"{target}|{search_limit}|{','.join(sorted(file_types)) if file_types else 'all'}"
                partial = search_many_documents(
                    target,
                    active_queries,
                    max_results=search_limit,
                    file_types=file_types,
                    checkpoint=output_json.parent / 'search-checkpoints' / (
                        hashlib.sha256(ck_key.encode()).hexdigest()[:20] + '.json'
                    ),
                    progress=(lambda event: progress(
                        f"Busca SMB: {event['status']} | {event.get('completed', 0)} arquivos | {event['document']}"
                    )) if progress else None,
                )
                for query, evidence in partial.items():
                    searches[query] = list({
                        (hit.get('document'), hit.get('page'), hit.get('snippet')): hit
                        for hit in searches[query] + evidence
                    }.values())

            from .source_map import _matches_campaign_or_shared
            known_sources = [
                path for path in source_files(database)
                if path.exists() and any(path.resolve().is_relative_to(root.resolve()) for root in smb_roots)
            ]
            same_campaign_known = [
                p for p in known_sources
                if _matches_campaign_or_shared(p, campaign_context, include_analitico=include_analitico)
            ]
            other_campaign_known = [p for p in known_sources if p not in same_campaign_known]

            for source_file in same_campaign_known:
                if not pending_queries():
                    break
                run_scan(source_file, None)

            fast_stage, fallback_stage = _prioritized_smb_targets(
                smb_roots,
                campaigns,
                include_analitico=include_analitico,
            )
            for target, ftypes in fast_stage:
                if not pending_queries():
                    break
                run_scan(target, ftypes)

            # Roda o Gemini uma única vez após reunir todas as evidências da falência.
            if pending_queries():
                review_pending()

            # Para PJs que continuarem sem CNPJ no SMB, consulta Google Search Grounding antes do Vision.
            if enable_web_search and identity_reviewer and hasattr(identity_reviewer, 'lookup_company_cnpj_web') and pending_queries():
                for query in pending_queries():
                    if getattr(identity_reviewer, 'disabled', False) or identity_reviewer.calls >= identity_reviewer.max_calls:
                        break
                    if ai_reviews.get(query, {}).get('status') == 'VALIDADO':
                        continue
                    if progress:
                        progress(f'Gemini Google Search: pesquisando CNPJ público de {query}')
                    review = identity_reviewer.lookup_company_cnpj_web(
                        query,
                        output_json.parent / 'gemini-cache',
                        cases.get(query),
                        campaign_context,
                    )
                    status = review.get('status', 'DESCONHECIDO')
                    if status == 'NAO_APLICAVEL_PF':
                        continue
                    if progress:
                        doc_part = f" → {review['cpf_cnpj']}" if review.get('cpf_cnpj') else ""
                        progress(f'Gemini Google Search: {query} [{status}{doc_part}]')
                    if status == 'VALIDADO':
                        ai_reviews[query] = review
                        if review['evidence'] not in searches[query]:
                            searches[query].append(review['evidence'])
                    elif status == 'PROPOSTA_PARA_REVISAO' and ai_reviews.get(query, {}).get('status') != 'VALIDADO':
                        ai_reviews[query] = review

            if pending_queries():
                review_pending_pdf_pages()

            is_structured_smb = any("share=" in root.name for root in smb_roots)
            if full_server_fallback or (not is_structured_smb and not fast_stage):
                for source_file in other_campaign_known:
                    if not pending_queries():
                        break
                    run_scan(source_file, None)

                for target, ftypes in fallback_stage:
                    if not pending_queries():
                        break
                    run_scan(target, ftypes)

                if pending_queries():
                    review_pending()
    register(database, searches, campaign_context, allowed_roots=smb_roots)

    polo_lawyers_by_doc, polo_lawyers_by_name = _load_polo_lawyers(smb_roots, campaigns)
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
            members = member_map.get(creditor, [])
            if members:
                combined_evidence = list(evidence)
                for m in members:
                    for hit in searches.get(m, []):
                        if hit not in combined_evidence:
                            combined_evidence.append(hit)
                record["evidence"] = combined_evidence[:max_results]
                record.update(_extract_fields(combined_evidence, record.get("case_document")))
                record.update(resolve_reviewed_identity(creditor, combined_evidence, record.get("case_document"), aliases, str(record.get("campaign") or "")))
                member_entries: list[dict[str, Any]] = []
                for m in members:
                    m_hits = searches.get(m, []) + evidence
                    m_id = resolve_reviewed_identity(m, m_hits, record.get("case_document"), aliases, str(record.get("campaign") or ""))
                    m_rev = ai_reviews.get(m)
                    if m_rev:
                        m_id["gemini_review"] = m_rev
                        if not m_id.get("cpf_cnpj_confirmed") and m_rev.get("status") == "VALIDADO" and m_id.get("identity_status") != "CONFLITO":
                            m_id["cpf_cnpj_confirmed"] = m_rev["cpf_cnpj"]
                            m_id["identity_evidence"] = [m_rev["evidence"]]
                            m_id["identity_status"] = "CONFIRMADO"
                    member_entries.append({"creditor_name": m, **m_id})
                record["identity_members"] = member_entries
                record["member_documents_complete"] = all(bool(m.get("cpf_cnpj_confirmed")) for m in member_entries)
                if record["member_documents_complete"] and record.get("identity_status") != "CONFLITO":
                    record["identity_status"] = "CONFIRMADO_MEMBROS"
                evidence = combined_evidence
            else:
                # Extrai de toda a janela interna; limita apenas a evidência exibida.
                record["evidence"] = evidence[:max_results]
                record.update(_extract_fields(evidence, record.get("case_document")))
                record.update(resolve_reviewed_identity(creditor, evidence, record.get("case_document"), aliases, str(record.get("campaign") or "")))
                if identity_reviewer:
                    if progress:
                        progress(f'Gemini: analisando evidências do credor {len(enriched)+1}/{len(records)}')
                    review = ai_reviews.get(creditor, {'status': 'SEM_EVIDENCIA_PARA_IA'})
                    record['gemini_review'] = review
                    if not record.get('cpf_cnpj_confirmed') and review.get('status') == 'VALIDADO' and record.get('identity_status') != 'CONFLITO':
                        record['cpf_cnpj_confirmed'] = review['cpf_cnpj']
                        record['identity_evidence'] = [review['evidence']]
                        record['identity_status'] = 'CONFIRMADO'
                        if not review['evidence'].get('vision_ocr') and not review['evidence'].get('web_grounding'):
                            register(database, {creditor: [review['evidence']]}, campaign_context, allowed_roots=smb_roots)
            reference_row = _reference_match(creditor, reference_rows) if reference_rows else None
            if reference_row:
                record.update(_reference_fields(reference_row, reference_workbook))
                record["reference_match_score"] = reference_row.get("match_score")
            polo_entries: list[str] = []
            lookup_docs: list[str] = []
            lookup_names: list[str] = [creditor]
            if record.get("cpf_cnpj_confirmed"):
                lookup_docs.append(re.sub(r"\D", "", str(record["cpf_cnpj_confirmed"])))
            for m in record.get("identity_members") or []:
                if m.get("cpf_cnpj_confirmed"):
                    lookup_docs.append(re.sub(r"\D", "", str(m["cpf_cnpj_confirmed"])))
                if m.get("creditor_name"):
                    lookup_names.append(str(m["creditor_name"]))
            for d_key in lookup_docs:
                for entry in polo_lawyers_by_doc.get(d_key, []):
                    if entry not in polo_entries:
                        polo_entries.append(entry)
            for n_raw in lookup_names:
                n_key = _name_key(n_raw)
                for entry in polo_lawyers_by_name.get(n_key, []):
                    if entry not in polo_entries:
                        polo_entries.append(entry)
            if polo_entries:
                record["polo_lawyers"] = polo_entries
            if record.get("lawyers") and not record.get("lawyers_initial"):
                record["lawyers_initial"] = "\n".join(record["lawyers"])
            record["enrichment_status"] = "LOCALIZADO" if evidence else "SEM_RESULTADO"
            record["review_required"] = True
            counts[record["enrichment_status"]] += 1
        enriched.append(record)

    assertiva_summary = None
    if enable_assertiva and not map_only:
        from .assertiva import (
            AssertivaError,
            build_assertiva_client_from_env,
            enrich_contacts_via_assertiva,
            resolve_bankrupt_company_location,
            resolve_cpf_last_resort,
        )
        from .gemini import _is_company_name

        assertiva_client = build_assertiva_client_from_env(cache_dir=output_json.parent / "assertiva-cache")
        if assertiva_client is None:
            if progress:
                progress("Assertiva ativada, mas ASSERTIVA_CLIENT_ID/ASSERTIVA_CLIENT_SECRET não configurados.")
        else:
            cpfs_recovered = 0
            contacts_enriched = 0
            assertiva_errors = 0
            case_doc_sample = next((r.get("case_document") for r in enriched if r.get("case_document")), None)
            if not case_doc_sample and "crefisul" in _name_key(campaign_context):
                case_doc_sample = "52940350000131"
            resolved_city, resolved_uf = resolve_bankrupt_company_location(
                assertiva_client,
                case_document=case_doc_sample,
                explicit_city=bankrupt_city,
            )
            if progress:
                city_msg = f" (cidade da falida: {resolved_city}/{resolved_uf})" if resolved_city else ""
                progress(f"Assertiva: iniciando busca de último caso para CPFs pendentes{city_msg}")

            # Etapa A: ÚLTIMO CASO — somente PFs sem CPF após SMB + Gemini + Vision
            for record in enriched:
                if record.get("cpf_cnpj_confirmed") or record.get("member_documents_complete"):
                    continue
                creditor = str(record.get("creditor_name") or "").strip()
                if not creditor or _is_company_name(creditor):
                    continue
                try:
                    match = resolve_cpf_last_resort(
                        assertiva_client,
                        creditor,
                        str(record.get("campaign") or campaign_context),
                        bankrupt_city=resolved_city,
                        bankrupt_uf=resolved_uf,
                        identity_reviewer=identity_reviewer,
                        progress=progress,
                    )
                    if match and match.get("cpf"):
                        record["cpf_cnpj_confirmed"] = match["cpf"]
                        record["identity_status"] = "CONFIRMADO"
                        record["assertiva_obs_reason"] = match["obs_reason"]
                        record["assertiva_cpf_match"] = match
                        cpfs_recovered += 1
                except AssertivaError as exc:
                    assertiva_errors += 1
                    if progress:
                        progress(f"Assertiva erro CPF ({creditor}): {exc}")
                    if exc.status in (401, 403):
                        assertiva_client.disabled = True
                        break

            # Etapa B: Busca geral de TELEFONES e E-MAILS para todos os CPFs/CNPJs confirmados
            if not assertiva_client.disabled:
                if progress:
                    progress("Assertiva: buscando telefones e e-mails dos credores confirmados")
                for record in enriched:
                    if assertiva_client.disabled:
                        break
                    doc = record.get("cpf_cnpj_confirmed")
                    if not doc and record.get("member_documents_complete") and record.get("identity_members"):
                        doc = record["identity_members"][0].get("cpf_cnpj_confirmed")
                    if not doc:
                        continue
                    try:
                        contact_info = enrich_contacts_via_assertiva(assertiva_client, str(doc))
                        phones = contact_info.get("phones") or []
                        emails = contact_info.get("emails") or []
                        if phones or emails:
                            record["telefone1"] = phones[0] if len(phones) > 0 else None
                            record["telefone2"] = phones[1] if len(phones) > 1 else None
                            record["telefone3"] = phones[2] if len(phones) > 2 else None
                            record["email1"] = emails[0] if len(emails) > 0 else None
                            record["email2"] = emails[1] if len(emails) > 1 else None
                            contacts_enriched += 1
                    except AssertivaError as exc:
                        assertiva_errors += 1
                        if progress:
                            progress(f"Assertiva erro contatos ({record.get('creditor_name')}): {exc}")
                        if exc.status in (401, 403):
                            assertiva_client.disabled = True
                            break

            assertiva_summary = {
                "calls": assertiva_client.calls,
                "cached": assertiva_client.cached_hits,
                "cpfs_recovered": cpfs_recovered,
                "contacts_enriched": contacts_enriched,
                "errors": assertiva_errors,
                "bankrupt_city": resolved_city or None,
                "calls_by_endpoint": dict(assertiva_client.calls_by_endpoint),
            }
            if progress:
                progress(
                    f"Assertiva concluída: {cpfs_recovered} CPFs (último caso), "
                    f"{contacts_enriched} credores com telefones/e-mails, "
                    f"{assertiva_client.calls} consultas ({assertiva_client.cached_hits} cache)"
                )

    confirmed_count = sum(bool(record.get('cpf_cnpj_confirmed') or record.get('member_documents_complete')) for record in enriched)
    summary = {
        "panel_root": str(panel_root),
        "search_roots": [str(root) for root in search_roots],
        "excluded_search_files": [
            "(BANCO CREFISUL- RESTITUIÇÃO)PLANILHA DE CARGA 10_11_2026.xlsx",
            "(BANCO CREFISUL- TRABALHISTA)PLANILHA DE CARGA 09_11_2026.xlsx",
        ],
        "matched_folders": [str(folder) for folder in folders],
        "source_queue": str(queue_json),
        "records": len(enriched),
        "counts": counts,
        "max_results_per_creditor": max_results,
        "reference_workbook": str(reference_workbook) if reference_workbook else None,
        "reference_rows": len(reference_rows),
        "source_map": str(database),
        "source_map_read_errors": map_errors,
        "discovery_deferred": discovery_deferred,
        "confirmed_identities": confirmed_count,
        "pending_identities": len(enriched) - confirmed_count,
        "gemini": dict(identity_reviewer.stats, requests=identity_reviewer.calls,
                       max_requests=identity_reviewer.max_calls) if identity_reviewer else None,
        "assertiva": assertiva_summary,
    }
    output_json.parent.mkdir(parents=True, exist_ok=True)
    output_json.write_text(
        json.dumps({"summary": summary, "records": enriched}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return summary
