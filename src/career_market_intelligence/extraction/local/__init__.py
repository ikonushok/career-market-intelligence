"""Local evidence extraction from a trusted, versioned model bundle."""
import hashlib
import json
from pathlib import Path
import re

from ..context import ContextRuleProvider, ContextVocabulary, RoleRubric
from . import sections

TASKS = ('role', 'skill', 'level')
HEADS = ('tokens', 'qualification', 'flags')
FILES = {'tokenizer.json', 'config.json', 'roles.json', 'taxonomy.json'} | {
    name + '.safetensors' for name in TASKS
} | {name + '.npz' for name in HEADS}


def verify_bundle(directory):
    manifest = json.loads((directory / 'manifest.json').read_text(encoding='utf-8'))
    if manifest.get('version') != 1 or set(manifest['files']) != FILES:
        raise ValueError('invalid_bundle_manifest')
    for name in sorted(FILES):
        with (directory / name).open('rb') as stream:
            if hashlib.file_digest(stream, 'sha256').hexdigest() != manifest['files'][name]:
                raise ValueError('invalid_bundle_checksum')
    return manifest


def _patterns(table):
    return {key: [re.compile(rx, re.I) for rx in values] for key, values in table.items()}


def _evidence(phrase, start, end):
    return dict(token_start=phrase['start'] + start, token_quote=phrase['quote'][start:end])


def _extra(phrases, seen, forms, lexicon):
    """First recover literal forms, then rank contextual matches for remaining skills."""
    for p in phrases:
        if p['tag'] or p['kind'] != 'candidate_requirement':
            continue
        for skill, patterns in forms.items():
            if skill in seen or skill in p['aliases']:
                continue
            for pattern in patterns:
                match = pattern.search(p['quote'])
                if match:
                    seen.add(skill)
                    yield p, skill, _evidence(p, *match.span())
                    break
    for skill, patterns in lexicon.items():
        if skill in seen:
            continue
        options = []
        for p in phrases:
            q = p['quote']
            if p['tag'] or p['kind'] == 'responsibility' or sections.AD.search(q):
                continue
            if sections.EMPLOYER.search(sections.normalize(q)):
                continue
            cue = bool(sections.CUE.search(q))
            if p['kind'] != 'candidate_requirement' and not (p['inherit'] and cue):
                continue
            for pattern in patterns:
                match = pattern.search(q)
                if match:
                    options.append(((cue, bool(p['inherit']), -p['start']), p, match))
                    break
        if options:
            _, p, match = max(options, key=lambda item: item[0])
            yield p, skill, _evidence(p, *match.span())


class LocalExtractor:
    """Offline batch extraction. No label store, training engine or HTTP client."""

    def __init__(self, directory: Path):
        directory = self.directory = Path(directory)
        manifest = verify_bundle(self.directory)
        import numpy as np
        from tokenizers import Tokenizer

        self.tokenizer = Tokenizer.from_file(str(directory / 'tokenizer.json'))
        self.tokenizer.no_padding()
        self.tokenizer.enable_truncation(max_length=512)
        self.config = json.loads((directory / 'config.json').read_text(encoding='utf-8'))
        self.thresholds = manifest['thresholds']
        self.forms = _patterns(manifest['forms'])
        self.lexicon = _patterns(manifest['lexicon'])
        vocab = ContextVocabulary.load(directory / 'taxonomy.json')
        rubric = RoleRubric.load(directory / 'roles.json')
        self.rule = ContextRuleProvider(rubric, vocab.taxonomy(), vocab.categories)
        self.skills = sorted(vocab.categories)
        self.roles = dict(zip('ABCDEFGH', (r.role for r in rubric.roles), strict=True))
        self.heads = {}
        for name in HEADS:
            with np.load(directory / (name + '.npz'), allow_pickle=False) as model:
                self.heads[name] = dict(model)

    def _infer(self, task, rows):
        from .encoder import infer
        return infer(self.directory / (task + '.safetensors'), self.tokenizer,
                     self.config, rows, aliases=task == 'skill')

    def _roles(self, parts, results):
        windows = [(text, k, spans) for k, ps in parts.items()
                   for text, spans in sections.role_windows(ps)]
        best = {}
        for (_, k, spans), scores in zip(windows, self._infer('role', windows), strict=True):
            for role, value, cutoff in zip(self.roles, scores, self.thresholds['role'], strict=True):
                if value >= cutoff and value > best.get((k, role), -1):
                    best[k, role] = value
                    results[k]['role_evidence'][role] = [[p['start'], p['quote']] for p in spans]
        for item in results.values():
            item['roles'] = sorted(item['role_evidence'])

    def predict(self, records):
        """Return evidence by canonical ID, preserving candidates even without a role."""
        from . import attributes
        parts, results, seen = {}, {}, {}
        for v in records:
            k = v.canonical_id
            if k in parts:
                raise ValueError('duplicate_vacancy')
            text = v.payload.description
            phrases = sections.spans(v, self.rule)
            sections.hierarchy(phrases)
            sections.annotate(text, phrases)
            for p in phrases:
                heading = sections.normal(p['path'])[:120] or {
                    'candidate_requirement': 'Требования', 'responsibility': 'Обязанности'
                }.get(p['kind'], '')
                p['input'] = sections.normal(p['kind'] + ' | ' + heading + ' | ' + p['quote'])
            parts[k] = list(sections.section_map(text, phrases).values())
            results[k] = dict(role_evidence={}, requirements=[], mentions=[])
            seen[k] = set()
        self._roles(parts, results)
        rows = [(p['input'], [s in p['aliases'] for s in self.skills], k, p)
                for k, ps in parts.items() for p in ps]
        targets = []
        for (_, aliases, k, p), scores in zip(rows, self._infer('skill', rows), strict=True):
            for skill, alias, score in zip(self.skills, aliases, scores, strict=True):
                if score >= self.thresholds['skill'][int(alias)]:
                    targets.append((k, p, skill, {}))
                    seen[k].add(skill)
        more = attributes.additions(parts, seen, self.heads['tokens'], self.rule, self.skills)
        for (k, skill), (_, p, start, end) in more.items():
            seen[k].add(skill)
            targets.append((k, p, skill, _evidence(p, start, end)))
        for k, phrases in parts.items():
            # Tags are mentions and do not prevent stronger evidence in the text.
            found = {sk for key, p, sk, _ in targets if key == k and not p['tag']}
            for p, sk, extra in _extra(phrases, seen[k], self.forms, {}):
                targets.append((k, p, sk, extra))
                found.add(sk)
            for p, sk, extra in _extra(phrases, found, {}, self.lexicon):
                targets.append((k, p, sk, extra))
        levels = [(sk + ' | ' + p['input'],) for _, p, sk, _ in targets]
        entries = [dict(sections.decode_level(p, sk, scores, self.thresholds['level']), **extra)
                   for (_, p, sk, extra), scores in zip(targets, self._infer('level', levels), strict=True)]
        tagged = attributes.assign(entries, self.heads['flags'], self.heads['qualification'], self.rule)
        for (k, p, _, _), entry in zip(targets, tagged, strict=True):
            if p['tag']:
                results[k]['mentions'].append(entry)
            else:
                results[k]['requirements'].append(sections.modality(entry, p))
        return results
