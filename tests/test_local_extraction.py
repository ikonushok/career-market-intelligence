"""Exercise the optional model boundary with no weights and no external services."""
import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from career_market_intelligence.extraction.local import (
    FILES, _extra, _patterns, sections, verify_bundle,
)
from career_market_intelligence.extraction.core import ExtractionError
from career_market_intelligence.interfaces.local import snapshot
from career_market_intelligence.ingestion import ingest
from career_market_intelligence.domain.models import Query
from career_market_intelligence.sources.adapters import JSONFileAdapter
from career_market_intelligence.storage.sqlite import Repository


class LocalTests(unittest.TestCase):
    def test_integrity_precedes_model_loading(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name in FILES:
                (root / name).write_bytes(b'fixture')
            hashes = dict.fromkeys(FILES, hashlib.sha256(b'fixture').hexdigest())
            (root / 'manifest.json').write_text(json.dumps(dict(version=1, files=hashes)))
            self.assertEqual(verify_bundle(root)['version'], 1)
            (root / 'flags.npz').write_bytes(b'changed')
            with self.assertRaisesRegex(ValueError, 'checksum'):
                verify_bundle(root)

    def test_heading_scope_and_inline_preference(self):
        text = 'Нам важно:\nPython\nБудет плюсом:\nSQL\nНаш проект:\nGo'
        parts = [dict(start=text.index(s), quote=s, kind='candidate_requirement', aliases={s})
                 for s in ('Python', 'SQL', 'Go')]
        ctx = sections.section_map(text, parts)
        self.assertEqual([x['inherit'] for x in ctx.values()], ['required', 'preferred', None])
        entry = dict(polarity='positive', quote='Желательно знание Python', level='required')
        self.assertEqual(sections.modality(entry, ctx[parts[0]['start']])['level'], 'preferred')

    def test_skills_do_not_leak_from_tags_or_employer(self):
        options = [dict(tag=tag, start=i, kind='candidate_requirement', quote=q, inherit='required')
                   for i, (tag, q) in enumerate([(True, 'Python'), (False, 'Мы используем Python'),
                                                (False, 'Нужен опыт Python')])]
        lex = _patterns({'python': ['python']})
        self.assertFalse(list(_extra(options[:2], set(), {}, lex)))
        [(p, skill, proof)] = list(_extra(options, set(), {}, lex))
        self.assertEqual((p, skill, proof['token_quote']), (options[-1], 'python', 'Python'))
        self.assertFalse(list(_extra(options, {'python'}, {}, lex)))

    def test_snapshot_limit_and_exclusive_output(self):
        from types import SimpleNamespace
        from career_market_intelligence.interfaces.local import extract
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            db = root / 'market.sqlite3'
            fixture = Path(__file__).resolve().parents[1] / 'examples/vacancies.jsonl'
            run = ingest(JSONFileAdapter(fixture, 'synthetic'), Repository(db), Query(),
                         limit=3, page_size=3, max_pages=1)
            with self.assertRaises(ExtractionError):
                list(snapshot(db, run.run_id, 1))
            self.assertEqual(len(list(snapshot(db, run.run_id, 3))), 3)
            out = root / 'private.jsonl'
            out.write_bytes(b'protected')
            with patch('career_market_intelligence.interfaces.local.LocalExtractor') as loader:
                with self.assertRaises(ExtractionError):
                    extract(SimpleNamespace(output=out))
                loader.assert_not_called()
            self.assertEqual(out.read_bytes(), b'protected')
