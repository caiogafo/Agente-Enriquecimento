import unittest
import tempfile
from pathlib import Path
from openpyxl import Workbook
from sendero_enriquecimento.document_search import name_matches, _text_pages
from sendero_enriquecimento.enrichment import normalize_identifier, resolve_identity, _extract_fields
from sendero_enriquecimento.outputs import _unique_valid_identifiers


class IdentifierEvidenceTests(unittest.TestCase):
    def test_legacy_formats(self):
        self.assertEqual(normalize_identifier("012 345 678 0000 90"), "01234567890")
        self.assertEqual(normalize_identifier("011 222 333 0001 81"), "11222333000181")

    def test_masked_and_placeholder_documents_are_rejected(self):
        for value in ["A0002186", "***.123.456-**", "A01234567890"]:
            self.assertIsNone(normalize_identifier(value))

    def test_type_document_value_is_not_a_header(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "source.xlsx"
            book = Workbook()
            book.active.append(["nome_parte", "cpf_cnpj", "tipo_documento", "json_bruto_processo"])
            book.active.append(["Fulano Silva", "01234567890", "CPF", '{"outro_cpf":"52998224725"}'])
            book.save(path)
            text = list(_text_pages(path))[1][1]
            self.assertEqual(text, "[Sheet] NOME: Fulano Silva | CPF/CNPJ: 01234567890")

    def test_invalid_document_does_not_turn_phone_into_cpf(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "source.xlsx"
            book = Workbook()
            book.active.append(["NOME", "CPF", "TELEFONE"])
            book.active.append(["Fulano Silva", "A0002186", "52998224725"])
            book.save(path)
            text = list(_text_pages(path))[1][1]
            self.assertIsNone(resolve_identity("Fulano Silva", [{"snippet": text}])["cpf_cnpj_confirmed"])

    def test_excel_decimal_does_not_append_zero(self):
        self.assertEqual(normalize_identifier(1234567890.0, "CPF"), "01234567890")
        self.assertEqual(normalize_identifier("1234567890.0", "CPF"), "01234567890")

    def test_phone_is_not_document(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "source.xlsx"
            book = Workbook()
            book.active.append(["NOME", "CPF", "TELEFONE"])
            book.active.append(["Fulano Silva", 1234567890.0, "52998224725"])
            book.save(path)
            text = list(_text_pages(path))[1][1]
            self.assertIn("01234567890", text)
            self.assertNotIn("52998224725", text)

    def test_sendero_contact_name_with_duplicate_contact_header(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "source.xlsx"
            book = Workbook()
            book.active.append(["Campanha", "Cpf", "Contato", "Contato"])
            book.active.append(["Banco Crefisul", "01234567890", "Fulano Silva", 123])
            book.save(path)
            text = list(_text_pages(path))[1][1]
            self.assertIn("NOME: Fulano Silva | CPF/CNPJ: 01234567890", text)

    def test_name_variants_are_retrieved(self):
        self.assertTrue(name_matches("Fulano da Silva", "Fulano Pereira da Silba"))
        self.assertTrue(name_matches("Resinter Resinas Ternopl Ltda", "Resinter Resinas Termoplásticas Ltda"))
        self.assertTrue(name_matches("Iabras Antonio Mello", "larbas Antonio Mello"))
        self.assertTrue(name_matches("Fundo Invest Imob Tropical", "Fundo de Investimento Imobiliário Tropical"))
        self.assertFalse(name_matches("Fulano da Silva", "Fulano Pereira da Costa"))

    def test_successor_is_not_creditor(self):
        result = resolve_identity("Fulano Silva", [{"snippet":
            "Sucessor de Fulano Silva: Beltrano Souza CPF 012.345.678-90"}])
        self.assertIsNone(result["cpf_cnpj_confirmed"])

    def test_fund_administrator_is_not_fund(self):
        result = resolve_identity("Fundo Tropical", [{"snippet":
            "Fundo Tropical (administradora OUTRA EMPRESA CNPJ 11.222.333/0001-81)"}])
        self.assertIsNone(result["cpf_cnpj_confirmed"])

    def test_signature_after_mention_is_not_identity(self):
        result = resolve_identity("Fulano Silva", [{"snippet":
            "Fulano Silva. Para tanto conferem os poderes do mandato. Assina Beltrano Souza CPF 012.345.678-90"}])
        self.assertIsNone(result["cpf_cnpj_confirmed"])

    def test_name_preposition_variation(self):
        result = resolve_identity("Joao Antonio Cesar Motta", [{"snippet":
            "JOÃO ANTÔNIO CÉSAR DA MOTTA, brasileiro, CPF 012.345.678-90"}])
        self.assertEqual(result["cpf_cnpj_confirmed"], "01234567890")

    def test_estate_representative_is_not_deceased(self):
        result = resolve_identity("Espólio de Fulano da Silva", [{"snippet":
            "ESPÓLIO FULANO SILVA vem através de BELTRANO SOUZA, CPF 012.345.678-90"}])
        self.assertIsNone(result["cpf_cnpj_confirmed"])

    def test_only_confirmed_documents_reach_export(self):
        rows = [{"creditor_name": "Fulano Silva", "cpf_cnpj_confirmed": "01234567890",
                 "reference_cpf_cnpj": "11222333000181"},
                {"creditor_name": "Outra Pessoa", "cpf_cnpj_candidates": ["01234567890"]}]
        self.assertEqual(_unique_valid_identifiers(rows), {"01234567890"})

    def test_duplicate_document_for_different_names_is_blocked(self):
        rows = [{"creditor_name": name, "cpf_cnpj_confirmed": "01234567890"}
                for name in ["Fulano Silva", "Beltrano Souza"]]
        self.assertEqual(_unique_valid_identifiers(rows), set())

    def test_bank_header_is_excluded(self):
        fields = _extract_fields([{"snippet": "Banco Crefisul CNPJ 52.940.350/0001-31"}], None)
        self.assertEqual(fields["cpf_cnpj_candidates"], [])

    def test_conflicting_documents_remain_pending(self):
        result = resolve_identity("Fulano Silva", [{"snippet":
            "Fulano Silva CPF 012.345.678-90\nFulano Silva CPF 529.982.247-25"}])
        self.assertIsNone(result["cpf_cnpj_confirmed"])

    def test_cpf_valid_even_when_14digit_zero_padded_is_also_valid_cnpj(self):
        self.assertEqual(normalize_identifier("74820885804"), "74820885804")

    def test_death_certificate_cpf_before_name_confirms_espolio(self):
        snippet = "CPF 037.980.968-05 CERTIDÃO DE ÓBITO NOME CARMEN SILVIA DOS SANTOS REIS FERREIRA Matrícula 123"
        result = resolve_identity("Espólio de Carmen Silvia dos Santos Reis Ferreira", [{"snippet": snippet}])
        self.assertEqual(result["cpf_cnpj_confirmed"], "03798096805")

    def test_witness_signature_log_does_not_create_false_conflict(self):
        snippet = (
            "Termo - Ricardo Lealdo Eng.pdf Documento número #9a501b54 "
            "Assinaturas Amanda Sousa CPF: 467.971.038-19 Assinou como testemunha em 13 mai 2026 "
            "Ricardo Lealdo Eng CPF: 073.775.128-22 Assinou em 09 jun 2026"
        )
        result = resolve_identity("Ricardo Lealdo Eng.", [{"snippet": snippet}])
        self.assertEqual(result["cpf_cnpj_confirmed"], "07377512822")
        self.assertEqual(result["identity_conflicts"], {})

    def test_sheet_row_collapses_newline_in_name_and_matches_crm_suffix(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "analitico.xlsx"
            book = Workbook()
            book.active.append(["Contato", "Cpf"])
            book.active.append(["L A FALCAO BAUER CENTRO\nTECNOLOGICO LTDA", "53020152000112"])
            book.active.append(["IABRAS ANTONIO MELLO 2", "74820885804"])
            book.save(path)
            pages = list(_text_pages(path))
            self.assertEqual(pages[1][1], "[Sheet] NOME: L A FALCAO BAUER CENTRO TECNOLOGICO LTDA | CPF/CNPJ: 53020152000112")
            self.assertEqual(pages[2][1], "[Sheet] NOME: IABRAS ANTONIO MELLO 2 | CPF/CNPJ: 74820885804")
            self.assertEqual(
                resolve_identity("Iabras Antonio Mello", [{"snippet": pages[2][1]}])["cpf_cnpj_confirmed"],
                "74820885804",
            )

    def test_legacy_cgc_table_row_confirms_without_per_line_label(self):
        snippet = (
            "LISTA DE PRESENÇA ASSEMBLÉIA GERAL QUOTISTAS CGCICPF "
            "033 BURI ADM CONSORCIOS S/C LT ADM 038 890 653 0001 66 83.259,00"
        )
        result = resolve_identity("Buri Adm Consórcios S/C Lt Adm", [{"snippet": snippet}])
        self.assertEqual(result["cpf_cnpj_confirmed"], "38890653000166")

    def test_outputs_export_composite_creditor_members(self):
        from sendero_enriquecimento.outputs import _unique_valid_identifiers, _exported_identifier
        rows = [{
            "creditor_name": "Maria Cecília Lima Pizzo, Maria Helena Colabono Garaldi\ne Luciana Bernardelli Rodrigues",
            "member_documents_complete": True,
            "identity_members": [
                {"creditor_name": "Maria Cecília Lima Pizzo", "cpf_cnpj_confirmed": "89611624891"},
                {"creditor_name": "Maria Helena Colabono Garaldi", "cpf_cnpj_confirmed": "87249138804"},
                {"creditor_name": "Luciana Bernardelli Rodrigues", "cpf_cnpj_confirmed": "30153048875"},
            ],
        }]
        allowed = _unique_valid_identifiers(rows)
        self.assertEqual(_exported_identifier(rows[0], allowed), "896.116.248-91\n872.491.388-04\n301.530.488-75")


if __name__ == "__main__":
    unittest.main()
