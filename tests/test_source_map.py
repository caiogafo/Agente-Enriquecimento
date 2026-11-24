import json
import fcntl
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from openpyxl import Workbook
from sendero_enriquecimento.source_map import register, reread, locations
from sendero_enriquecimento.enrichment import enrich_queue_from_panel, resolve_identity
from sendero_enriquecimento.document_search import search_many_documents


class GeneralSourceMapTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.working = self.base / 'working'
        self.campaign = self.working / 'falencia-nova'
        self.campaign.mkdir(parents=True)
        self.server = self.base / 'server'
        self.server.mkdir()
        self.database = self.working / 'mapa-fontes.sqlite'

    def workbook(self, name='base.xlsx', creditor='Fulano Silva', cpf='52998224725'):
        path = self.server / name
        book = Workbook()
        book.active.append(['NOME', 'CPF'])
        book.active.append([creditor, cpf])
        book.save(path)
        book.close()
        return path

    def route(self, path, name='Fulano Silva', page=2):
        register(self.database, {name: [{'document': str(path), 'page': page,
                 'snippet': '[Sheet] NOME: Fulano Silva | CPF/CNPJ: 01234567890'}]}, 'outra-falencia')

    def run_enrichment(self, names, map_only=False, reviewer=None):
        queue = self.campaign / 'fila.json'
        queue.write_text(json.dumps({'records': [{'creditor_name': name, 'campaign': 'FALÊNCIA INÉDITA'} for name in names]}))
        original_glob = Path.glob
        def glob(path, pattern, **kwargs):
            if str(path).endswith('/gvfs'):
                return iter([self.server])
            return original_glob(path, pattern, **kwargs)
        with patch.object(Path, 'glob', glob), patch('sendero_enriquecimento.enrichment._server_reference_roots', return_value=[]):
            return enrich_queue_from_panel(self.server, queue, self.campaign / 'result.json', map_only=map_only, identity_reviewer=reviewer)

    def test_gemini_is_used_for_pending_identity_and_keeps_name_variant_for_review(self):
        from sendero_enriquecimento.gemini import EvidenceReviewer
        path = self.workbook(creditor='Fulano Pereira da Silba')
        self.route(path)
        reply = {'text': json.dumps({'evidence_id': 0, 'cpf_cnpj': '52998224725',
                 'quote': 'NOME: Fulano Pereira da Silba | CPF/CNPJ: 52998224725'}), 'model': 'gemini-4-carbon'}
        with patch('sendero_enriquecimento.gemini._generate', return_value=reply) as call:
            result = self.run_enrichment(['Fulano Silva'], map_only=True, reviewer=EvidenceReviewer('secret'))
        call.assert_called_once()
        self.assertEqual(result['gemini']['analyzed'], 1)
        record = json.loads((self.campaign / 'result.json').read_text())['records'][0]
        self.assertEqual(record['gemini_review']['status'], 'PROPOSTA_PARA_REVISAO')
        self.assertIsNone(record['cpf_cnpj_confirmed'])
        self.assertEqual(record['gemini_review']['evidence']['document'], str(path))

    def test_cross_campaign_rereads_changed_document_instead_of_cached_cpf(self):
        path = self.workbook()
        self.route(path)
        result = self.run_enrichment(['Fulano Silva'], map_only=True)
        self.assertEqual(result['confirmed_identities'], 1)
        record = json.loads((self.campaign / 'result.json').read_text())['records'][0]
        self.assertEqual(record['cpf_cnpj_confirmed'], '52998224725')
        self.assertTrue(record['evidence'][0]['source_reread'])

    def test_changed_name_at_mapped_row_cannot_confirm_previous_person(self):
        path = self.workbook(creditor='Outra Pessoa')
        self.route(path)
        self.assertEqual(self.run_enrichment(['Fulano Silva'], map_only=True)['confirmed_identities'], 0)

    def test_new_campaign_discovers_new_creditor_without_any_initial_map(self):
        self.workbook(creditor='Beltrano Pereira')
        result = self.run_enrichment(['Beltrano Pereira'])
        self.assertEqual(result['confirmed_identities'], 1)
        self.assertTrue(locations(self.database, 'Beltrano Pereira', 'terceira-campanha'))

    def test_new_creditor_is_found_in_source_learned_from_another_campaign(self):
        path = self.workbook(creditor='Beltrano Pereira')
        self.route(path)
        with patch('sendero_enriquecimento.enrichment.search_many_documents', wraps=search_many_documents) as search:
            result = self.run_enrichment(['Beltrano Pereira'])
        self.assertEqual(search.call_args_list[0].args[0], path)
        self.assertEqual(search.call_count, 1)
        self.assertEqual(result['confirmed_identities'], 1)

    def test_automatic_mode_waits_then_resumes_without_user_intervention(self):
        self.workbook(creditor='Pessoa Nova')
        with (self.working / 'descoberta-fontes.lock').open('a') as lease:
            fcntl.flock(lease, fcntl.LOCK_EX)
            with patch('sendero_enriquecimento.enrichment.time.sleep', side_effect=lambda _: fcntl.flock(lease, fcntl.LOCK_UN)) as wait:
                result = self.run_enrichment(['Pessoa Nova'])
        wait.assert_called_once()
        self.assertEqual(result['confirmed_identities'], 1)
        self.assertFalse(result['discovery_deferred'])

    def test_map_only_is_explicit_and_does_not_start_discovery(self):
        with patch('sendero_enriquecimento.enrichment.search_many_documents', side_effect=AssertionError('unexpected discovery')):
            result = self.run_enrichment(['Pessoa Desconhecida'], map_only=True)
        self.assertEqual(result['pending_identities'], 1)
        self.assertTrue(result['discovery_deferred'])

    def test_forbidden_source_never_enters_catalog(self):
        path = self.workbook(name='(BANCO CREFISUL- RESTITUIÇÃO)PLANILHA DE CARGA 10_11_2026.xlsx')
        self.route(path)
        self.assertFalse(locations(self.database, 'Fulano Silva'))

    def test_original_sqlite_page_is_read_directly_and_missing_source_reported(self):
        path = self.server / 'index.sqlite'
        with sqlite3.connect(path) as connection:
            connection.execute('CREATE TABLE paginas (pagina_num INTEGER, texto TEXT)')
            connection.execute('INSERT INTO paginas VALUES (7, ?)', ('Fulano Silva CPF 529.982.247-25',))
        self.route(path, page=7)
        hits, errors = reread(self.database, ['Fulano Silva'])
        self.assertFalse(errors)
        self.assertEqual(resolve_identity('Fulano Silva', hits['Fulano Silva'])['cpf_cnpj_confirmed'], '52998224725')
        path.unlink()
        hits, errors = reread(self.database, ['Fulano Silva'])
        self.assertTrue(errors)
        self.assertFalse(hits['Fulano Silva'])

    def test_file_search_retains_exclusion_and_checks_new_names(self):
        path = self.workbook()
        self.assertTrue(search_many_documents(path, ['Fulano Silva'])['Fulano Silva'])


if __name__ == '__main__':
    unittest.main()
