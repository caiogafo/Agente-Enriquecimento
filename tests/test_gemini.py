import io
import json
import unittest
import tempfile
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError

from sendero_enriquecimento.gemini import test_connection, EvidenceReviewer


def success():
    return io.BytesIO(json.dumps({'candidates': [{'content': {'parts': [{'text': 'OK'}]}}],
                                 'modelVersion': 'gemini-4-carbon'}).encode())


class GeminiConnectionTests(unittest.TestCase):
    def test_uses_header_without_documents_or_key_in_url(self):
        with patch('sendero_enriquecimento.gemini.urlopen', return_value=success()) as call:
            result = test_connection('test-secret')
        request = call.call_args.args[0]
        self.assertNotIn('test-secret', request.full_url)
        self.assertEqual(request.get_header('X-goog-api-key'), 'test-secret')
        self.assertNotIn('test-secret', str(result))
        payload = json.loads(request.data)
        self.assertEqual(payload['contents'][0]['parts'], [{'text': 'Responda apenas OK.'}])
        self.assertFalse(result['documents_sent'])

    def test_fallback_only_after_unavailable_carbon(self):
        error = HTTPError('https://example.invalid', 404, 'not found', {}, io.BytesIO())
        with patch('sendero_enriquecimento.gemini.urlopen', side_effect=[error, success()]) as call:
            result = test_connection('test-secret')
        self.assertEqual(call.call_count, 2)
        self.assertEqual(result['model'], 'gemini-4-neon')
        self.assertTrue(result['fallback_used'])

    def test_carbon_fallback_does_not_drop_to_hydrogen_automatically(self):
        error = HTTPError('https://example.invalid', 404, 'not found', {}, io.BytesIO())
        with patch('sendero_enriquecimento.gemini.urlopen', side_effect=[error, error, error]) as call:
            with self.assertRaises(ValueError):
                test_connection('test-secret')
        self.assertEqual(call.call_count, 3)
        called_urls = [c.args[0].full_url for c in call.call_args_list]
        self.assertEqual(
            called_urls,
            [
                'https://generativelanguage.googleapis.com/v1beta/models/gemini-4-carbon:generateContent',
                'https://generativelanguage.googleapis.com/v1beta/models/gemini-4-neon:generateContent',
                'https://generativelanguage.googleapis.com/v1beta/models/gemini-4-argon:generateContent',
            ],
        )

    def test_quota_failure_does_not_retry_or_expose_raw_error(self):
        error = HTTPError('https://example.invalid', 429, 'test-secret', {}, io.BytesIO(b'test-secret'))
        with patch('sendero_enriquecimento.gemini.urlopen', side_effect=error) as call:
            with self.assertRaises(ValueError) as caught:
                test_connection('test-secret')
        self.assertEqual(call.call_count, 1)
        self.assertNotIn('test-secret', str(caught.exception))

    def test_empty_or_reasoning_only_reply_is_not_success(self):
        response = io.BytesIO(json.dumps({'candidates': [{'content': {'parts': [{'text': 'OK', 'thought': True}]}}]}).encode())
        with patch('sendero_enriquecimento.gemini.urlopen', return_value=response):
            with self.assertRaises(ValueError):
                test_connection('test-secret')

    def test_invalid_model_is_rejected_before_network_call(self):
        with patch('sendero_enriquecimento.gemini.urlopen') as call:
            with self.assertRaises(ValueError):
                test_connection('test-secret', '../arbitrary')
        call.assert_not_called()


class GeminiEvidenceTests(unittest.TestCase):
    def evidence(self, text='Fulano Silva CPF 529.982.247-25'):
        return [{'document': '/authorized/source.txt', 'page': 7, 'snippet': text}]

    def response(self, quote='Fulano Silva CPF 529.982.247-25', identifier='52998224725', index=0):
        return {'text': json.dumps({'evidence_id': index, 'cpf_cnpj': identifier, 'quote': quote}),
                'model': 'gemini-4-carbon', 'reported_model': 'gemini-4-carbon', 'usage': {}}

    def test_cited_source_and_checksum_are_required_and_secret_not_persisted(self):
        with tempfile.TemporaryDirectory() as directory:
            reviewer = EvidenceReviewer('secret-not-for-disk')
            with patch('sendero_enriquecimento.gemini._generate', return_value=self.response()) as call:
                result = reviewer.review('Fulano Silva', self.evidence(), directory)
            self.assertEqual(result['status'], 'VALIDADO')
            self.assertEqual(result['evidence']['page'], 7)
            self.assertNotIn('secret-not-for-disk', ''.join(p.read_text() for p in Path(directory).glob('*.json')))
            payload = call.call_args.args[3]
            self.assertIn('responseMimeType', payload['generationConfig'])

    def test_identical_evidence_resumes_from_cache_but_changed_source_is_reanalyzed(self):
        with tempfile.TemporaryDirectory() as directory:
            with patch('sendero_enriquecimento.gemini._generate', side_effect=lambda *args: self.response()) as call:
                EvidenceReviewer('secret').review('Fulano Silva', self.evidence(), directory)
                second = EvidenceReviewer('secret')
                second.review('Fulano Silva', self.evidence(), directory)
                self.assertEqual(second.calls, 0)
                second.review('Fulano Silva', self.evidence('Fulano Silva CPF 529.982.247-25 nova versão'), directory)
            self.assertEqual(call.call_count, 2)

    def test_invented_quote_and_invalid_number_cannot_confirm(self):
        for response in [self.response(quote='texto inventado'), self.response(identifier='11111111111'), self.response(index=9)]:
            with tempfile.TemporaryDirectory() as directory, patch('sendero_enriquecimento.gemini._generate', return_value=response):
                result = EvidenceReviewer('secret').review('Fulano Silva', self.evidence(), directory)
                self.assertNotEqual(result['status'], 'VALIDADO')

    def test_related_party_cannot_be_hidden_by_cutting_quote(self):
        with tempfile.TemporaryDirectory() as directory, patch('sendero_enriquecimento.gemini._generate', return_value=self.response()):
            result = EvidenceReviewer('secret').review('Fulano Silva', self.evidence('Sucessor de Fulano Silva CPF 529.982.247-25'), directory)
        self.assertEqual(result['status'], 'PROPOSTA_PARA_REVISAO')

    def test_api_error_stops_further_paid_attempts_and_budget_is_enforced(self):
        with tempfile.TemporaryDirectory() as directory, patch('sendero_enriquecimento.gemini._generate', side_effect=ValueError('quota')) as call:
            reviewer = EvidenceReviewer('secret')
            self.assertEqual(reviewer.review('Fulano Silva', self.evidence(), directory)['status'], 'ERRO_IA')
            reviewer.review('Fulano Silva', self.evidence('Fulano Silva CPF 529.982.247-25 novo'), directory)
            self.assertEqual(call.call_count, 1)
        with tempfile.TemporaryDirectory() as directory, patch('sendero_enriquecimento.gemini._generate', side_effect=lambda *args: self.response()) as call:
            reviewer = EvidenceReviewer('secret', max_calls=1)
            reviewer.review('Fulano Silva', self.evidence(), directory)
            reviewer.review('Fulano Silva', self.evidence('Fulano Silva CPF 529.982.247-25 novo'), directory)
            self.assertEqual(call.call_count, 1)

    def test_forbidden_file_is_not_sent_to_google(self):
        evidence = self.evidence()
        evidence[0]['document'] = '/source/(BANCO CREFISUL- RESTITUIÇÃO)PLANILHA DE CARGA 10_11_2026.xlsx'
        with tempfile.TemporaryDirectory() as directory, patch('sendero_enriquecimento.gemini._generate') as call:
            result = EvidenceReviewer('secret').review('Fulano Silva', evidence, directory)
        self.assertEqual(result['status'], 'SEM_EVIDENCIA_PARA_IA')
        call.assert_not_called()

    def test_abbreviation_match_promotes_without_catch22(self):
        evidence = [{'document': '/authorized/analitico.xls', 'page': 4224,
                     'snippet': 'NOME: L A FALCAO BAUER CENTRO TECNOLOGICO DE CONTROLE DA QUALIDADE LTDA | CPF/CNPJ: 53020152000112'}]
        reply = {
            'text': json.dumps({
                'evidence_id': 0,
                'cpf_cnpj': '53020152000112',
                'quote': 'NOME: L A FALCAO BAUER CENTRO TECNOLOGICO DE CONTROLE DA QUALIDADE LTDA | CPF/CNPJ: 53020152000112',
                'match_type': 'abbreviation_or_ocr',
                'confidence': 'high',
            }),
            'model': 'gemini-4-carbon',
        }
        with tempfile.TemporaryDirectory() as directory, patch('sendero_enriquecimento.gemini._generate', return_value=reply):
            result = EvidenceReviewer('secret').review('La Falcao Bauer C.T C Qual Lt.', evidence, directory)
        self.assertEqual(result['status'], 'VALIDADO')
        self.assertEqual(result['cpf_cnpj'], '53020152000112')

    def test_local_path_is_rejected_in_review_pdf_page(self):
        with tempfile.TemporaryDirectory() as directory:
            local_pdf = Path(directory) / 'local.pdf'
            local_pdf.write_bytes(b'%PDF-1.4')
            with self.assertRaises(ValueError):
                EvidenceReviewer('secret').review_pdf_page('Fulano Silva', local_pdf, 1, directory)

    def test_agentscope_make_model_supports_gemini(self):
        from sendero_enriquecimento.agentscope_analysis import _make_model
        from agentscope.model import GeminiChatModel
        with patch.dict('os.environ', {'AGENTSCOPE_PROVIDER': 'gemini', 'AGENTSCOPE_MODEL': 'gemini-4-carbon', 'GEMINI_API_KEY': 'test-key'}):
            model = _make_model()
        self.assertIsInstance(model, GeminiChatModel)
        self.assertEqual(model.model, 'gemini-4-carbon')
