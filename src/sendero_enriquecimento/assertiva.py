"""Integração Assertiva Localize V3 para enriquecimento de telefones, e-mails e CPF em último caso.

Regras estritas para inserção de CPF retornado pela Assertiva:
- Caso 1: único CPF retornado para o nome -> Obs: "UNICO RETORNO ASSERTIVA"
- Caso 2: único CPF retornado na mesma cidade da empresa falida -> Obs: "UNICO RETORNO NA CIDADE DA FALENCIA"
- Caso 3: único candidato com histórico profissional compatível com a falência -> Obs: "HISTORICO PROFISSIONAL COMPATIVEL"
"""
from __future__ import annotations

import base64
import hashlib
import http.client
import json
import os
import re
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable


OBS_CASE_1 = "UNICO RETORNO ASSERTIVA"
OBS_CASE_2 = "UNICO RETORNO NA CIDADE DA FALENCIA"
OBS_CASE_3 = "HISTORICO PROFISSIONAL COMPATIVEL"


class AssertivaError(RuntimeError):
    def __init__(self, status: int | None = None, message: str | None = None, body: Any = None):
        self.status = status
        self.body = body
        super().__init__(message or f"Assertiva respondeu HTTP {status}.")


def _norm(value: Any) -> str:
    text = unicodedata.normalize("NFKD", str(value or ""))
    text = "".join(c for c in text if not unicodedata.combining(c)).casefold()
    return re.sub(r"\s+", " ", text).strip()


def _digits(value: Any) -> str:
    return re.sub(r"\D", "", str(value or ""))


def _is_token_expiry(status: int | None, body: Any) -> bool:
    if status == 401:
        return True
    if status != 403:
        return False
    try:
        s = json.dumps(body or "").lower()
    except Exception:
        s = ""
    if any(p in s for p in ("explicit deny", "identity-based policy", "not authorized to access this resource")):
        return False
    return any(p in s for p in ("token", "expired", "invalid_grant", "invalid grant", "jwt", "forbidden"))


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def _is_transient_error(exc: Exception) -> bool:
    if isinstance(exc, (http.client.RemoteDisconnected, ConnectionResetError, ConnectionAbortedError, TimeoutError)):
        return True
    reason = getattr(exc, "reason", exc)
    if isinstance(reason, (http.client.RemoteDisconnected, ConnectionResetError, ConnectionAbortedError, TimeoutError)):
        return True
    msg = str(reason or exc).lower()
    return any(p in msg for p in ("remote end closed", "connection reset", "socket hang up", "timed out", "temporary failure in name resolution"))


def request_json(method: str, url: str, headers: dict[str, str], data: bytes | None = None, max_retries: int = 3) -> tuple[int, Any]:
    req_headers = {"User-Agent": "SenderoAgentScope/1.0", **(headers or {})}
    for attempt in range(max_retries + 1):
        request = urllib.request.Request(url, data=data, headers=req_headers, method=method)
        try:
            with urllib.request.build_opener(_NoRedirect()).open(request, timeout=35) as response:
                status, raw = response.status, response.read()
            break
        except urllib.error.HTTPError as exc:
            status, raw = exc.code, exc.read()
            break
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            if attempt < max_retries and _is_transient_error(exc):
                time.sleep(1.5 * (attempt + 1))
                continue
            reason = getattr(exc, "reason", exc)
            raise AssertivaError(message=f"Falha de transporte Assertiva: {reason}.") from None
    try:
        body = json.loads(raw)
    except (ValueError, UnicodeError):
        raise AssertivaError(status, "Resposta Assertiva não contém JSON válido.") from None
    return status, body


class AssertivaClient:
    """Cliente Localize V3 (OAuth2 client_credentials) com cache em disco e controle de cota."""

    def __init__(
        self,
        client_id: str,
        secret: str,
        *,
        base_url: str = "https://api.assertivasolucoes.com.br",
        finalidade: int = 1,
        max_calls: int = 300,
        interval: float = 0.5,
        cache_dir: Path | None = None,
        transport=request_json,
        clock=time.monotonic,
        sleep=time.sleep,
    ):
        if not client_id or not secret:
            raise ValueError("Configure ASSERTIVA_CLIENT_ID e ASSERTIVA_CLIENT_SECRET no .env.")
        parsed = urllib.parse.urlsplit(base_url)
        if parsed.scheme != "https" or parsed.username or parsed.password or parsed.query or parsed.fragment:
            raise ValueError("A URL Assertiva deve usar HTTPS sem credenciais.")
        self.base = base_url.rstrip("/")
        self.client_id = client_id
        self.secret = secret
        self.finalidade = int(finalidade)
        self.max_calls = int(max_calls)
        self.interval = float(interval)
        self.cache_dir = Path(cache_dir) if cache_dir else None
        self.transport = transport
        self.clock = clock
        self.sleep = sleep
        self.token: str | None = None
        self.renew_at = 0.0
        self.last_call: float | None = None
        self.calls = 0
        self.cached_hits = 0
        self.calls_by_endpoint: dict[str, int] = {}
        self.disabled = False

    def _token(self) -> str:
        if self.token and self.clock() < self.renew_at:
            return self.token
        basic = base64.b64encode(f"{self.client_id}:{self.secret}".encode()).decode()
        status, body = self.transport(
            "POST",
            self.base + "/oauth2/v3/token",
            {"Authorization": "Basic " + basic, "Content-Type": "application/x-www-form-urlencoded"},
            b"grant_type=client_credentials",
        )
        if status != 200 or not isinstance(body, dict) or not body.get("access_token"):
            raise AssertivaError(status, "Não foi possível obter token OAuth2 da Assertiva.")
        self.token = body["access_token"]
        self.renew_at = self.clock() + max(1.0, float(body.get("expires_in", 1800)) * 0.8)
        return self.token

    def get(self, endpoint: str, **params: Any) -> dict[str, Any]:
        if endpoint not in ("cnpj", "cpf", "mais-telefones", "nome-endereco", "pessoas-de-referencia"):
            raise ValueError(f"Endpoint Assertiva não permitido: {endpoint}")
        if endpoint != "mais-telefones":
            params.setdefault("idFinalidade", self.finalidade)
        clean_params: dict[str, Any] = {}
        for k, v in params.items():
            if v is True:
                clean_params[k] = "true"
            elif v is False:
                clean_params[k] = "false"
            elif v is not None and str(v).strip() != "":
                clean_params[k] = v

        cache_file: Path | None = None
        if self.cache_dir is not None:
            key = hashlib.sha256(
                json.dumps([endpoint, sorted(clean_params.items())], ensure_ascii=False).encode()
            ).hexdigest()
            cache_file = self.cache_dir / f"{endpoint}-{key}.json"
            if cache_file.is_file():
                try:
                    self.cached_hits += 1
                    return json.loads(cache_file.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    pass

        if self.disabled or self.calls >= self.max_calls:
            raise AssertivaError(message="Limite de consultas Assertiva atingido ou cliente desativado.")

        for attempt in range(2):
            token = self._token()
            if self.last_call is not None:
                self.sleep(max(0.0, self.interval - (self.clock() - self.last_call)))
            self.calls += 1
            self.calls_by_endpoint[endpoint] = self.calls_by_endpoint.get(endpoint, 0) + 1
            self.last_call = self.clock()
            status, body = self.transport(
                "GET",
                self.base + "/localize/v3/" + endpoint + "?" + urllib.parse.urlencode(clean_params),
                {"Authorization": "Bearer " + token},
            )
            if _is_token_expiry(status, body) and attempt == 0:
                self.token = None
                continue
            if status != 200:
                raise AssertivaError(status, body=body)
            if not isinstance(body, dict) or not isinstance(body.get("resposta"), dict):
                raise AssertivaError(message="Resposta Assertiva incompatível com Localize V3.")
            if cache_file is not None:
                cache_file.parent.mkdir(parents=True, exist_ok=True)
                tmp = cache_file.with_suffix(f".{os.getpid()}.tmp")
                tmp.write_text(json.dumps(body, ensure_ascii=False), encoding="utf-8")
                tmp.replace(cache_file)
            return body
        raise AssertivaError(401)


def build_assertiva_client_from_env(cache_dir: Path | None = None) -> AssertivaClient | None:
    """Cria AssertivaClient a partir do .env do projeto (ou fallback de assertiva-web/.env)."""
    from .gemini import load_project_env

    load_project_env()
    cid = os.getenv("ASSERTIVA_CLIENT_ID", "").strip()
    secret = os.getenv("ASSERTIVA_CLIENT_SECRET", "").strip()
    if not cid or not secret:
        # Fallback seguro caso as credenciais ainda estejam apenas em assertiva-web/.env
        fallback_env = Path(__file__).resolve().parents[2] / "assertiva-web" / ".env"
        if fallback_env.is_file():
            for raw_line in fallback_env.read_text(encoding="utf-8").splitlines():
                line = raw_line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                k = k.strip()
                v = v.strip().strip('"').strip("'")
                if k == "ASSERTIVA_CLIENT_ID" and not cid:
                    cid = v
                elif k == "ASSERTIVA_CLIENT_SECRET" and not secret:
                    secret = v
    if not cid or not secret:
        return None
    base_url = os.getenv("ASSERTIVA_BASE_URL", "https://api.assertivasolucoes.com.br").strip()
    finalidade = int(os.getenv("ASSERTIVA_FINALIDADE", "1") or "1")
    max_calls = int(os.getenv("ASSERTIVA_MAX_CALLS", "300") or "300")
    interval = float(os.getenv("ASSERTIVA_INTERVAL", "0.5") or "0.5")
    return AssertivaClient(
        cid,
        secret,
        base_url=base_url,
        finalidade=finalidade,
        max_calls=max_calls,
        interval=interval,
        cache_dir=cache_dir,
    )


def extract_phones_and_emails(body: dict[str, Any]) -> tuple[list[str], list[str]]:
    """Extrai telefones (móveis primeiro, depois fixos) e e-mails deduplicados de PF ou PJ."""
    resposta = body.get("resposta") or {}
    moveis: list[str] = []
    fixos: list[str] = []
    for source in ("telefones", "telefonesAdicionados"):
        tels = resposta.get(source) or {}
        if isinstance(tels, dict):
            for t in tels.get("moveis") or []:
                if isinstance(t, dict) and t.get("numero"):
                    moveis.append(str(t["numero"]).strip())
            for t in tels.get("fixos") or []:
                if isinstance(t, dict) and t.get("numero"):
                    fixos.append(str(t["numero"]).strip())
    phones: list[str] = []
    seen_p: set[str] = set()
    for num in moveis + fixos:
        key = _digits(num) or num
        if key not in seen_p:
            seen_p.add(key)
            phones.append(num)

    emails: list[str] = []
    seen_e: set[str] = set()
    for source in ("emails", "emailsAdicionados"):
        for item in resposta.get(source) or []:
            if isinstance(item, dict) and item.get("email"):
                val = str(item["email"]).strip()
                k = val.casefold()
                if val and k not in seen_e:
                    seen_e.add(k)
                    emails.append(val)
    return phones, emails


def extract_professional_history(body: dict[str, Any]) -> list[str]:
    """Extrai lista resumida do histórico profissional retornado pelo endpoint /cpf."""
    resposta = body.get("resposta") or {}
    hist = resposta.get("possivelHistoricoProfissional") or []
    lines: list[str] = []
    for h in hist:
        if not isinstance(h, dict):
            continue
        empresa = h.get("razaoSocial") or h.get("nomeEmpresa") or h.get("empresa") or h.get("nomeOuRazaoSocial") or ""
        cargo = h.get("cargo") or ""
        cnpj = h.get("cnpj") or h.get("documento") or ""
        parts = [p for p in (empresa, cargo, cnpj) if str(p).strip()]
        if parts:
            lines.append(" | ".join(str(p).strip() for p in parts))
    return lines


def _extract_candidate_city(body: dict[str, Any]) -> str:
    resposta = body.get("resposta") or {}
    enderecos = resposta.get("enderecos") or []
    for end in enderecos:
        if isinstance(end, dict) and end.get("cidade"):
            return str(end["cidade"]).strip()
    dados = resposta.get("dadosCadastrais") or {}
    return str(dados.get("cidade") or dados.get("municipio") or "").strip()


def resolve_bankrupt_company_location(
    client: AssertivaClient,
    case_document: Any = None,
    explicit_city: str = "",
) -> tuple[str, str]:
    """Determina (cidade, uf) da empresa falida (informada explicitamente ou via CNPJ da falida)."""
    city_out = explicit_city.strip() if explicit_city else ""
    uf_out = ""
    cnpj = _digits(case_document)
    if len(cnpj) == 14:
        try:
            body = client.get("cnpj", cnpj=cnpj)
            resposta = body.get("resposta") or {}
            dados = resposta.get("dadosCadastrais") or {}
            end = resposta.get("endereco") or {}
            city = (
                end.get("cidade")
                or end.get("municipio")
                or dados.get("cidade")
                or dados.get("municipio")
                or ""
            )
            uf = end.get("uf") or dados.get("uf") or ""
            if not str(city).strip():
                for e in resposta.get("enderecos") or []:
                    if isinstance(e, dict) and (e.get("cidade") or e.get("municipio")):
                        city = e.get("cidade") or e.get("municipio")
                        uf = uf or e.get("uf") or ""
                        break
            if not city_out and str(city).strip():
                city_out = str(city).strip()
            if str(uf).strip():
                uf_out = str(uf).strip().upper()
        except AssertivaError:
            pass
    if not uf_out and _norm(city_out) == "sao paulo":
        uf_out = "SP"
    return city_out, uf_out


def resolve_bankrupt_company_city(
    client: AssertivaClient,
    case_document: Any = None,
    explicit_city: str = "",
) -> str:
    city, _ = resolve_bankrupt_company_location(client, case_document=case_document, explicit_city=explicit_city)
    return city


def _history_matches_bankruptcy(
    campaign: str,
    candidate_name: str,
    history_lines: list[str],
    identity_reviewer: Any = None,
) -> bool:
    """Verifica se o histórico profissional é compatível com a falência (empresa ou setor)."""
    if not history_lines or not campaign:
        return False
    camp_norm = _norm(campaign)
    joined_hist = _norm(" ; ".join(history_lines))

    # 1. Match direto com o nome distintivo da empresa falida (ex.: "crefisul", "kaiowa")
    ignored = {"banco", "massa", "falida", "falencia", "sa", "ltda", "frigorifico", "industria", "comercio", "cia", "grupo"}
    camp_tokens = [tok for tok in re.findall(r"[a-z0-9]+", camp_norm) if tok not in ignored and len(tok) >= 4]
    if camp_tokens and all(tok in joined_hist for tok in camp_tokens):
        return True

    # 2. Match de setor via Gemini (quando disponível) ou heurística clara de setor
    if identity_reviewer is not None and hasattr(identity_reviewer, "api_key") and not getattr(identity_reviewer, "disabled", False):
        from .gemini import _generate, _strip_json_fences, MODELS

        search_model = "gemini-4-neon" if "gemini-4-neon" in MODELS else identity_reviewer.model
        prompt = (
            f'Analise se o histórico profissional abaixo é CLARAMENTE compatível com a empresa falida "{campaign}" '
            f'(por exemplo: se a falida é um banco/financeira como BANCO CREFISUL, a pessoa trabalhou em bancos, financeiras, corretoras ou no próprio Crefisul; '
            f'se a falida é um frigorífico como FRIGORIFICO KAIOWA, a pessoa trabalhou em frigoríficos, açougues ou setor de carnes). '
            f'Candidato: "{candidate_name}". Histórico profissional:\n'
            + "\n".join(f"- {line}" for line in history_lines[:15])
            + '\nRetorne APENAS JSON: {"compatible": true ou false, "confidence": "high" | "medium" | "low", "reason": "curta"}'
        )
        try:
            res = _generate(
                identity_reviewer.api_key,
                search_model,
                identity_reviewer.allow_hydrogen,
                {
                    "contents": [{"role": "user", "parts": [{"text": prompt}]}],
                    "generationConfig": {"maxOutputTokens": 1024, "responseMimeType": "application/json"},
                },
                fallback_models=("gemini-4-argon",),
                timeout=45,
            )
            parsed = json.loads(_strip_json_fences(res.get("text", "")))
            return bool(parsed.get("compatible")) and str(parsed.get("confidence", "")).casefold() == "high"
        except Exception:
            pass

    # Fallback determinístico por setor evidente
    sector_keywords = {
        "banco": ("banco", "financeira", "credito", "corretora", "dtvm", "ctvm", "investimento", "leasing", "seguradora"),
        "frigorifico": ("frigorifico", "acougue", "carnes", "abatedouro", "bovino", "pecuaria", "alimentos"),
    }
    for trigger, words in sector_keywords.items():
        if trigger in camp_norm:
            hits = sum(1 for line in history_lines if any(w in _norm(line) for w in words))
            if hits >= 2 or (hits >= 1 and len(history_lines) <= 2):
                return True
    return False


def resolve_cpf_last_resort(
    client: AssertivaClient,
    creditor_name: str,
    campaign: str,
    bankrupt_city: str = "",
    bankrupt_uf: str = "",
    identity_reviewer: Any = None,
    progress: Callable[[str], None] | None = None,
) -> dict[str, Any] | None:
    """Busca CPF na Assertiva em ÚLTIMO CASO, autorizando inserção APENAS nos 3 casos definidos."""
    from .enrichment import is_valid_cpf_cnpj

    clean_name = re.sub(r"^\s*esp[oó]lio\s+(?:de\s+)?", "", str(creditor_name or ""), flags=re.IGNORECASE).strip()
    if not clean_name:
        return None

    def _query_name(name_val: str, *, uf: str = "", cidade: str = "") -> tuple[list[dict[str, str]], bool]:
        params: dict[str, Any] = {"buscarPor": "pessoas", "nomeOuRazaoSocial": name_val}
        if uf:
            params["uf"] = uf.strip().upper()
        if cidade:
            params["cidade"] = _norm(cidade).upper()
        try:
            body = client.get("nome-endereco", **params)
        except AssertivaError as exc:
            if exc.status in (400, 404, 422):
                return [], False
            raise
        raw_list = (body.get("resposta") or {}).get("pessoaFisica") or []
        alerta = str(body.get("alerta") or "").lower()
        trunc = bool(re.search(r"at[eé]\s*10\s*resultados?", alerta))
        out: list[dict[str, str]] = []
        seen: set[str] = set()
        for item in raw_list:
            if not isinstance(item, dict):
                continue
            cpf = _digits(item.get("cpf"))
            if len(cpf) != 11 or not is_valid_cpf_cnpj(cpf) or cpf in seen:
                continue
            seen.add(cpf)
            out.append({
                "cpf": cpf,
                "nome": str(item.get("nome") or "").strip(),
                "cidade": str(item.get("cidade") or "").strip(),
                "uf": str(item.get("uf") or "").strip().upper(),
            })
        return out, trunc

    candidates, truncated = _query_name(clean_name)

    # Se não achou nada e o nome contém inicial abreviada (ex.: "T. Piza"), tenta sem a inicial isolada
    if not candidates and re.search(r"\b[A-Za-z]\.", clean_name):
        no_initial = re.sub(r"\b[A-Za-z]\.\s*", "", clean_name).strip()
        if no_initial and no_initial != clean_name:
            candidates, truncated = _query_name(no_initial)

    # Se a busca nacional veio truncada em 10 resultados e temos cidade/UF da falida, refina pela cidade/UF
    if truncated and (bankrupt_city or bankrupt_uf):
        refined, refined_trunc = _query_name(clean_name, uf=bankrupt_uf, cidade=bankrupt_city)
        if not refined and bankrupt_uf and bankrupt_city:
            refined, refined_trunc = _query_name(clean_name, uf=bankrupt_uf)
        if refined:
            candidates, truncated = refined, refined_trunc

    if not candidates:
        return None

    # Filtra correspondência exata de nome quando há apenas 1 exato entre variações (ex.: "JUNIOR", "DONADIO")
    clean_norm = _norm(re.sub(r"\b[A-Za-z]\.\s*", "", clean_name))
    exact_matches = [c for c in candidates if _norm(c["nome"]) == _norm(clean_name)]
    if not exact_matches and clean_norm != _norm(clean_name):
        exact_matches = [
            c for c in candidates
            if _norm(c["nome"]).startswith(clean_norm.split()[0] + " ")
            and _norm(c["nome"]).endswith(" " + clean_norm.split()[-1])
        ]

    # Caso 1: Único CPF retornado para aquele nome (ou único match exato quando não truncado)
    if not truncated and (len(candidates) == 1 or len(exact_matches) == 1):
        cand = candidates[0] if len(candidates) == 1 else exact_matches[0]
        if progress:
            progress(f"Assertiva (Caso 1 - único retorno): {creditor_name} → {cand['cpf']}")
        return {
            "cpf": cand["cpf"],
            "obs_reason": OBS_CASE_1,
            "case": 1,
            "matched_name": cand["nome"],
            "city": cand["cidade"],
        }

    # Caso 2: Único CPF retornado para a mesma cidade da empresa falida
    if bankrupt_city and not truncated:
        target_city = _norm(bankrupt_city)
        pool = exact_matches if exact_matches else candidates
        same_city = [c for c in pool if _norm(c.get("cidade")) == target_city]
        if len(same_city) == 1:
            cand = same_city[0]
            if progress:
                progress(f"Assertiva (Caso 2 - cidade {bankrupt_city}): {creditor_name} → {cand['cpf']}")
            return {
                "cpf": cand["cpf"],
                "obs_reason": OBS_CASE_2,
                "case": 2,
                "matched_name": cand["nome"],
                "city": cand["cidade"],
            }

    # Caso 3: Histórico profissional condizente com a falência (consulta /cpf de até 5 candidatos)
    pool_c3 = exact_matches if exact_matches else candidates
    if len(pool_c3) <= 5 and not truncated:
        compatible: list[tuple[dict[str, str], list[str]]] = []
        for cand in pool_c3:
            try:
                cpf_body = client.get("cpf", cpf=cand["cpf"])
            except AssertivaError as exc:
                if exc.status in (400, 404, 422):
                    continue
                raise
            hist = extract_professional_history(cpf_body)
            if _history_matches_bankruptcy(campaign, cand["nome"] or clean_name, hist, identity_reviewer=identity_reviewer):
                compatible.append((cand, hist))
        if len(compatible) == 1:
            cand, hist = compatible[0]
            if progress:
                progress(f"Assertiva (Caso 3 - histórico profissional): {creditor_name} → {cand['cpf']}")
            return {
                "cpf": cand["cpf"],
                "obs_reason": OBS_CASE_3,
                "case": 3,
                "matched_name": cand["nome"],
                "city": cand["cidade"],
                "history": hist[:5],
            }

    return None


def enrich_contacts_via_assertiva(
    client: AssertivaClient,
    document_digits: str,
) -> dict[str, Any]:
    """Busca telefones (até 3) e e-mails (até 2) na Assertiva para um CPF ou CNPJ confirmado."""
    doc = _digits(document_digits)
    if len(doc) == 11:
        endpoint, param = "cpf", {"cpf": doc}
    elif len(doc) == 14:
        endpoint, param = "cnpj", {"cnpj": doc}
    else:
        return {"phones": [], "emails": []}

    try:
        body = client.get(endpoint, **param)
    except AssertivaError as exc:
        if exc.status in (400, 404, 422):
            return {"phones": [], "emails": [], "error": str(exc)}
        raise
    phones, emails = extract_phones_and_emails(body)
    return {
        "phones": phones[:3],
        "emails": emails[:2],
        "city": _extract_candidate_city(body),
    }
