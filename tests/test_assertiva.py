import tempfile
import unittest
from pathlib import Path

from sendero_enriquecimento.assertiva import (
    AssertivaClient,
    OBS_CASE_1,
    OBS_CASE_2,
    OBS_CASE_3,
    enrich_contacts_via_assertiva,
    resolve_cpf_last_resort,
)


class FakeTransport:
    def __init__(self, responses):
        self.responses = responses
        self.calls = []

    def __call__(self, method, url, headers, data=None):
        self.calls.append((method, url))
        if url.endswith("/oauth2/v3/token"):
            return 200, {"access_token": "tok-test", "expires_in": 1800}
        for pattern, payload in self.responses:
            if pattern in url:
                return 200, payload
        return 404, {"erro": "not found"}


class AssertivaRulesTests(unittest.TestCase):
    def _client(self, responses, cache_dir):
        return AssertivaClient(
            "id-test",
            "sec-test",
            interval=0,
            cache_dir=cache_dir,
            transport=FakeTransport(responses),
            sleep=lambda _: None,
        )

    def test_case_1_unique_cpf_return(self):
        with tempfile.TemporaryDirectory() as tmp:
            client = self._client(
                [("nome-endereco", {"resposta": {"pessoaFisica": [
                    {"cpf": "52998224725", "nome": "Fulano Silva", "cidade": "Campinas", "uf": "SP"}
                ]}})],
                Path(tmp),
            )
            hit = resolve_cpf_last_resort(client, "Fulano Silva", "BANCO CREFISUL", bankrupt_city="São Paulo")
            self.assertIsNotNone(hit)
            self.assertEqual(hit["cpf"], "52998224725")
            self.assertEqual(hit["obs_reason"], OBS_CASE_1)

    def test_case_2_unique_cpf_in_bankrupt_city(self):
        with tempfile.TemporaryDirectory() as tmp:
            client = self._client(
                [("nome-endereco", {"resposta": {"pessoaFisica": [
                    {"cpf": "52998224725", "nome": "Fulano Silva", "cidade": "São Paulo", "uf": "SP"},
                    {"cpf": "74820885804", "nome": "Fulano Silva", "cidade": "Curitiba", "uf": "PR"},
                ]}})],
                Path(tmp),
            )
            hit = resolve_cpf_last_resort(client, "Fulano Silva", "BANCO CREFISUL", bankrupt_city="Sao Paulo")
            self.assertIsNotNone(hit)
            self.assertEqual(hit["cpf"], "52998224725")
            self.assertEqual(hit["obs_reason"], OBS_CASE_2)

    def test_case_3_compatible_professional_history(self):
        with tempfile.TemporaryDirectory() as tmp:
            client = self._client(
                [
                    ("nome-endereco", {"resposta": {"pessoaFisica": [
                        {"cpf": "52998224725", "nome": "Fulano Silva", "cidade": "Campinas", "uf": "SP"},
                        {"cpf": "74820885804", "nome": "Fulano Silva", "cidade": "Santos", "uf": "SP"},
                    ]}}),
                    ("cpf=52998224725", {"resposta": {"possivelHistoricoProfissional": [
                        {"razaoSocial": "PADARIA CENTRAL LTDA", "cargo": "PADEIRO"},
                    ]}}),
                    ("cpf=74820885804", {"resposta": {"possivelHistoricoProfissional": [
                        {"razaoSocial": "BANCO ITAU S.A.", "cargo": "GERENTE"},
                        {"razaoSocial": "FINANCEIRA CREDITO SA", "cargo": "ANALISTA"},
                    ]}}),
                ],
                Path(tmp),
            )
            hit = resolve_cpf_last_resort(client, "Fulano Silva", "BANCO CREFISUL", bankrupt_city="Curitiba")
            self.assertIsNotNone(hit)
            self.assertEqual(hit["cpf"], "74820885804")
            self.assertEqual(hit["obs_reason"], OBS_CASE_3)

    def test_ambiguous_candidates_are_not_inserted(self):
        with tempfile.TemporaryDirectory() as tmp:
            client = self._client(
                [
                    ("nome-endereco", {"resposta": {"pessoaFisica": [
                        {"cpf": "52998224725", "nome": "Fulano Silva", "cidade": "São Paulo", "uf": "SP"},
                        {"cpf": "74820885804", "nome": "Fulano Silva", "cidade": "São Paulo", "uf": "SP"},
                    ]}}),
                    ("cpf=52998224725", {"resposta": {"possivelHistoricoProfissional": []}}),
                    ("cpf=74820885804", {"resposta": {"possivelHistoricoProfissional": []}}),
                ],
                Path(tmp),
            )
            hit = resolve_cpf_last_resort(client, "Fulano Silva", "BANCO CREFISUL", bankrupt_city="São Paulo")
            self.assertIsNone(hit)

    def test_contacts_extracts_top_3_phones_and_2_emails(self):
        with tempfile.TemporaryDirectory() as tmp:
            client = self._client(
                [("cnpj=52406857000100", {"resposta": {
                    "telefones": {
                        "moveis": [{"numero": "(11) 99999-0001"}, {"numero": "(11) 99999-0002"}],
                        "fixos": [{"numero": "(11) 3107-2802"}, {"numero": "(11) 3107-2803"}],
                    },
                    "emails": [
                        {"email": "a@empresa.com.br"},
                        {"email": "b@empresa.com.br"},
                        {"email": "c@empresa.com.br"},
                    ],
                }})],
                Path(tmp),
            )
            info = enrich_contacts_via_assertiva(client, "52.406.857/0001-00")
            self.assertEqual(info["phones"], ["(11) 99999-0001", "(11) 99999-0002", "(11) 3107-2802"])
            self.assertEqual(info["emails"], ["a@empresa.com.br", "b@empresa.com.br"])


if __name__ == "__main__":
    unittest.main()
