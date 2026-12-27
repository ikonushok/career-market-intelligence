"""Sparse token, conditionality and qualification heads."""
import re
from zlib import crc32

import numpy as np

from .encoder import sigmoid
from .sections import normal

BUCKETS = 2**18
FLAGS=('alternative','conditional','qualified')

CUES={
    'or':r'\b(?:или|либо|and/or|or|одн\w* из|люб\w* из|на выбор|аналог\w*|хотя бы)\b',
    'slash':r'(?<!ci)/(?!(?:cd|ml)\b)',
    'cond':r'\b(?:если|при наличии|при условии|в случае|для (?:middle|senior|junior))\b',
    'years':r'\b(?:год[ауов]*|лет|месяц\w*|years?|yrs?|мес)\b',
    'scale':r'\b(?:не менее|не ниже|минимум|от \d|более \d|уров\w+|выше|[abc][12])\b',
    'depth':r'\b(?:базов|глубок|уверенн|продвинут|отличн|хорош|экспертн|свободн|профессиональн|практическ|коммерческ|промышленн)\w*',
    'prod':r'\b(?:прод\w*|production|highload|реальн\w*)\b'
}

def features(q, skill, rule):
    txt = normal(q)
    matches = [m for m in rule.pattern.finditer(q) if rule._skill_key(m) == skill]
    words = re.findall('[a-zа-яё]+|\\d+|[/(),;+:]', txt)
    tokens = ['#' if w.isdecimal() else w[:6] for w in words]
    f = {'w' + w: 0.6 for w in tokens}
    f.update({'b' + x + ' ' + y: 0.45 for x, y in zip(tokens, tokens[1:])})
    f['s=' + skill] = 0.5
    f['n=' + str(min(5, len(tokens) // 6))] = 0.55
    f['anchor=' + str(bool(matches))] = 0.5
    for key, regex in CUES.items():
        if re.search(regex, txt):
            f['c=' + key] = 2.0
    for m in matches:
        left, right = (normal(q[:m.start()]), normal(q[m.end():]))
        for side, slice_ in [('l', left[-48:]), ('r', right[:48])]:
            for key, regex in CUES.items():
                if re.search(regex, slice_):
                    f[side + '=' + key] = 1.0
        for w in left.split()[-2:]:
            f['pre' + w[:6]] = 0.55
        for w in right.split()[:2]:
            f['post' + w[:6]] = 0.55
    return {crc32(k.encode()) % BUCKETS: v for k, v in f.items()}

def logits(a, w):
    row, col, x, n = a
    return np.stack([np.bincount(row, weights=x * coef[col], minlength=n) + coef[-1] for coef in w], axis=1)

LEVELS=('basic','intermediate','strong','advanced','expert')

DURATION=re.compile(r'(?<![\d.])(\d{1,3}(?:[.,]\d)?)\s*\+?\s*(лет|год\w*|мес\w*|years?|months?)\b',re.I)

PROD=re.compile(r'\b(?:промышленн\w*|продакш\w*|проде|production|prod|боев\w+|эксплуатаци\w*)\b',re.I)

WORD=re.compile(r'\w+(?:[+#]+)?|[^\s\w]')

def idx(key):
    return crc32(key.encode()) % BUCKETS

def anchor(q, skill, rule):
    return [m for m in rule.pattern.finditer(q) if rule._skill_key(m) == skill]

def nearest_months(q, skill, rule):
    found = list(DURATION.finditer(q))
    if not found:
        return None
    names = anchor(q, skill, rule)
    if len(found) > 1 and (not names):
        return None
    best = min(found, key=lambda m: min((abs(m.start() - a.start()) for a in names), default=0))
    x = float(best[1].replace(',', '.'))
    val = round(x * (1 if best[2].lower().startswith(('мес', 'month')) else 12))
    return val if 0 < val <= 600 else None

def qual_features(q, skill, rule):
    f = features(q, skill, rule)
    txt = normal(q)
    matches = anchor(q, skill, rule)
    sections = [txt] + [normal(q[max(0, m.start() - 65):m.end() + 65]) for m in matches]
    for j, t in enumerate(sections):
        prefix = 'near' if j else 'whole'
        cues = [k for k, regex in CUES.items() if re.search(regex, t)]
        if PROD.search(t):
            cues.append('industry')
        if DURATION.search(t):
            cues.append('duration')
        for key in cues:
            f[idx(prefix + '|' + key)] = 1.4
            f[idx(skill + '|' + key)] = 0.55
        for word in re.findall('\\w+', t):
            if len(word) > 4:
                f[idx(prefix + word[:4])] = 0.4
    f[idx('len' + str(min(len(q) // 32, 8)))] = 0.6
    return f

def qualify(entries, model, rule):
    if not entries:
        return []
    xs = [qual_features(e['quote'], e['skill'], rule) for e in entries]
    out = []
    for e, p in zip(entries, score(xs, model), strict=True):
        q, months, level, prod = p[:4] >= model['limits']
        out.append(dict(e, qualified=bool(q), minimum_months=nearest_months(e['quote'], e['skill'], rule) if months else None, proficiency=LEVELS[int(p[4:].argmax())] if level else None, production_cue=bool(prod and PROD.search(e['quote']))))
    return out

def tokens(q):
    return [(m[0].casefold(), m.start(), m.end()) for m in WORD.finditer(q)]

def spans(q, tt, rule, aliases, skills):
    occupied = set()
    ans = []
    for m in rule.pattern.finditer(q):
        sk = rule._skill_key(m)
        if sk not in skills:
            continue
        ix = [i for i, (_, a, b) in enumerate(tt) if a < m.end() and b > m.start()]
        if not ix or occupied.intersection(ix):
            continue
        occupied.update(ix)
        ans.append((sk, ix, False))
    for n in (2, 1):
        for i in range(len(tt) - n + 1):
            sk = aliases.get(' '.join((t[0] for t in tt[i:i + n])))
            ix = list(range(i, i + n))
            if sk and (not occupied.intersection(ix)):
                occupied.update(ix)
                ans.append((sk, ix, True))
    return ans

def word_features(p, tt, i, token):
    sk, tag, novel = token
    w = tt[i][0]
    f = {idx('kind' + p['kind']): 1.8, idx('heading' + normal(p['section'])[:35]): 0.8, idx('canonical' + sk): 1.0, idx('type' + tag): 1.8, idx('expanded' + str(novel)): 0.7, idx('kindskill' + p['kind'] + sk): 1.0, idx('word' + w): 0.8, idx('suffix' + w[-3:]): 0.4}
    for d in (-2, -1, 1, 2):
        if 0 <= i + d < len(tt):
            f[idx(str(d) + '=' + tt[i + d][0][:6])] = 0.6
    for word, _, _ in tt:
        if len(word) > 2:
            f[idx('sentence' + word[:5])] = 0.4
    return f


def score(rows, model):
    """Project hashed features onto the columns present in this model."""
    lookup = np.full(BUCKETS, -1, dtype=int)
    lookup[model['keys']] = np.arange(len(model['keys']))
    row, col, weight = np.asarray([
        (i, k, v) for i, x in enumerate(rows) for k, v in x.items()
    ]).T
    cols = lookup[col.astype(int)]
    use = cols >= 0
    matrix = row[use].astype(int), cols[use], weight[use], len(rows)
    return sigmoid(logits(matrix, model['w']))


def assign(entries, flags, qualification, rule):
    if not entries:
        return []
    rows = [features(e['quote'], e['skill'], rule) for e in entries]
    labels = (score(rows, flags) >= flags['limits']).tolist()
    tagged = [dict(e, **dict(zip(FLAGS, f, strict=True)))
              for e, f in zip(entries, labels, strict=True)]
    return qualify(tagged, qualification, rule)


def additions(parts, present, model, rule, skills):
    """Recover at most one new span per missing document/skill pair."""
    aliases = dict(zip(model['alias'].tolist(), model['skill'].tolist(), strict=True))
    rows, matches = [], []
    for key, phrases in parts.items():
        for phrase in phrases:
            words = tokens(phrase['quote'])
            for skill, indices, novel in spans(phrase['quote'], words, rule, aliases, skills):
                if skill in present[key]:
                    continue
                refs = []
                for j, i in enumerate(indices):
                    refs.append((len(rows), int(j > 0)))
                    label = (skill, 'I' if j else 'B', novel)
                    rows.append(word_features(phrase, words, i, label))
                matches.append((key, phrase, skill, words[indices[0]][1], words[indices[-1]][2], refs))
    best = {}
    if rows:
        prob = score(rows, model)
        for key, phrase, skill, start, end, refs in matches:
            confidence = float(np.mean([prob[i, j] for i, j in refs]))
            pair = key, skill
            if confidence >= float(model['threshold']) and (
                pair not in best or confidence > best[pair][0]
            ):
                best[pair] = confidence, phrase, start, end
    return best
