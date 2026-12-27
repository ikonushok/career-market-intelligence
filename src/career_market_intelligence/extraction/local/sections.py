"""Source offsets, responsibility windows and heading inheritance."""
import re

from ..context import clauses, context_kind, _print_edge_spans
from ...domain.models import Vacancy

def normal(s):
    s = re.sub('https?://\\S+|\\bwww\\.\\S+|[\\w.+-]+@[\\w.-]+\\.[A-Za-zА-Яа-я]{2,}|(?<!\\d)(?:(?:\\+7|8)[ -]*(?:\\(\\d{3}\\)|\\d{3})[ -]*\\d{3}[ -]*\\d{2}[ -]*\\d{2})(?!\\d)', ' ', s, flags=re.I)
    return ' '.join(s.casefold().split())[:850]

LEVELS = ['required','preferred','unknown']

def spans(record, rule):
    v = Vacancy.model_validate(record)
    text = v.payload.description
    parts = list(clauses(text, rule._continues_term, _print_edge_spans(v), lambda h: any((rule._skill_key(m) for m in rule.pattern.finditer(h))), pdf_layout=True))
    phrases = []
    for offset, chunk, kind, default, heading in parts:
        for i in range(0, len(chunk), 500):
            q = chunk[i:i + 500]
            if not normal(q):
                continue
            aliases = {rule._skill_key(m) for m in rule.pattern.finditer(q)} - {None}
            phrases.append(dict(start=offset + i, quote=q, kind=context_kind(q, kind), section=heading.quote if heading else '', aliases=aliases, flags={}))
    for m in rule.extract_mentions(v, parts):
        if m.context.kind != 'candidate_requirement':
            continue
        c = m.context
        for p in phrases:
            if p['start'] <= m.start < p['start'] + len(p['quote']):
                p['flags'][m.label] = (m.polarity, bool(c.condition))
                break
    return phrases

def decode_level(p, skill, scores, limits):
    polarity, condition = p['flags'].get(skill, ('positive', False))
    return dict(skill=skill, start=p['start'], quote=p['quote'], polarity=polarity, level=LEVELS[max(range(3), key=lambda j: scores[j])], conditional=condition, alternative=bool(scores[3] >= limits[0]), qualified=bool(scores[4] >= limits[1]))

def hierarchy(parts):
    """Isolate unrelated sections, including adjacent but differently headed lists."""
    unit = -1
    used = 0
    last = None
    sub = ''
    for p in parts:
        kind = p['kind']
        title = p['section']
        boundary = (kind, title)
        if boundary != last or used + len(p['quote']) + 1 > 1000:
            unit += 1
            used = 0
            if boundary != last:
                sub = ''
        text = p['quote'].strip()
        if len(text) <= 85 and text.endswith(':'):
            sub = text
        p['parent'] = unit
        p['path'] = title + (' > ' + sub if sub and sub != title and (sub != text) else '')
        used += len(text) + 1
        last = boundary

def role_windows(parts):
    use = [p for p in parts if p['kind'] == 'responsibility' and len(p['quote']) >= 12]
    if not use:
        use = [p for p in parts if p['kind'] == 'unknown' and len(p['quote']) >= 18]
    result = []
    batch = []
    size = 0
    for p in use:
        n = len(p['quote']) + 1
        if batch and size + n > 800:
            result.append((normal(' '.join((t['quote'] for t in batch))), batch))
            batch = []
            size = 0
        batch.append(p)
        size += n
    if batch:
        result.append((normal(' '.join((t['quote'] for t in batch))), batch))
    return result

PLUS = r'(?:(?:что |это )?буд(?:ет|ут) (?:[а-яё]+ ){0,3}(?:плюсом|преимуществом|плюсами|преимуществами)|(?:плюсом|преимуществом)(?: будет)?|приветству(?:ется|ются)|желательно)'

OPTION = re.compile(rf'(?:{PLUS}(?:,? если(?: вы| ты)?)?|желательные (?:требования|навыки)|nice to have|дополнительным преимуществом будет)')

REQUIRED = re.compile(r'(?:(?:основные |обязательные |ключевые )?(?:квалификационные )?требования(?: к .*)?|обязательно|(?:что )?(?:(?:для нас|нам) )?важно(?: для нас| в работе)?|(?:что )?(?:мы )?(?:жд[её]м|ожидаем)(?: от (?:вас|тебя|кандидата))?|необходимые навыки|must have)')

STOP = re.compile(r'(?:задачи|обязанности|чем (?:вам |тебе )?предстоит заниматься|что (?:мы )?предлагаем|о (?:нас|компании|проекте|команде)|условия|ключевые навыки|наш стек|описание вакансии|преимущества|наши преимущества|откликнуться|контакты|что (?:нужно|предстоит) (?:будет )?делать)')

CHOICE = re.compile(r'\b(?:или|либо|од(?:но|ин|на|ной|ного|ним) из|на выбор|любо\w+ из)\b', re.I)
INLINE = re.compile(r'^(?:' + PLUS + r'|как плюс)\b',re.I)

def normalize(line):
    return ' '.join(line.lower().split()).strip(' —-–•*:.!?')

def headings(text):
    state = None
    for line in re.finditer('[^\\n]+', text):
        h = normalize(line.group())
        if not h or len(h) > 85:
            continue
        if OPTION.fullmatch(h):
            state = 'preferred'
        elif REQUIRED.fullmatch(h):
            state = 'required'
        elif STOP.fullmatch(h) or (h.endswith('мы предлагаем') or (line.group().rstrip().endswith(':') and (not CHOICE.search(h)) and (len(h.split()) <= 6) and (not re.match('(?:опыт|знани|умени|владени)', h)))):
            state = None
        else:
            continue
        yield (line.end(), state)

def annotate(text, parts):
    body = re.search('(?im)^\\s*описание вакансии\\s*$', text)
    profile_end = body.start() if body and 'хабр карьера' in text[:body.start()].lower() else 0
    events = list(headings(text))
    last = None
    j = 0
    for p in parts:
        at = p['start']
        if text[at:at + len(p['quote'])] != p['quote']:
            raise ValueError("invalid_evidence_offset")
        while j < len(events) and events[j][0] <= at:
            last = events[j]
            j += 1
        section = normalize(p['section'])
        p['tag'] = 'ключев' in section and 'навык' in section or at < profile_end
        p['inherit'] = last[1] if last and at - last[0] < 2400 else None

def modality(e, p):
    h = normalize(e['quote'])
    if e['polarity'] != 'positive':
        return e
    if INLINE.match(h) or (len(p['aliases']) <= 1 and re.search('\\bбудет (?:плюсом|преимуществом)$', h)):
        return dict(e, level='preferred')
    if re.search('\\b(?:плюсом|желательно|преимуществом|приветствуется|необязательно|обязательно)\\b', h):
        return e
    if p['inherit'] and p['kind'] != 'responsibility':
        return dict(e, level=p['inherit'])
    return e

BONUS = re.compile(r'(?:[а-яё]+ ){0,2}преимуществ(?:ом|ами) (?:будут|будет|являются|является)|(?:дополнительные|желательные) (?:компетенции|знания)|плюсом (?:станет|будут)')

NEED = re.compile(r'(?:что )?нам (?:особенно )?важно(?: видеть)?|обязательные (?:знания|компетенции)|что необходимо знать|что нужно уметь')

NEUTRAL = re.compile(r'(?:условия работы|почему мы|о вакансии|наш проект|зона ответственности|твои задачи|ваши задачи|ключевые задачи|наши преимущества|мы предлагаем|бонусы|стек технологий)')

TRAILING = re.compile(r'(?:плюсом|преимуществом|плюсами|преимуществами)')

def boundaries(text):
    events = dict(headings(text))
    prior = ''
    for line in re.finditer('[^\\n]+', text):
        raw = line.group().strip()
        h = normalize(raw)
        if not h:
            continue
        if BONUS.fullmatch(h):
            events[line.end()] = 'preferred'
        if NEED.fullmatch(h):
            events[line.end()] = 'required'
        if NEUTRAL.fullmatch(h):
            events[line.end()] = None
        if events.get(line.end()) and (raw.endswith(('.', ';', ',')) or (TRAILING.fullmatch(h) and (not raw.endswith(':'))) or (h.startswith(('будет ', 'будут ')) and raw[0].islower() and prior and (not prior.endswith(('.', ':', ';', '!', '?'))) and (not raw.endswith(':')))):
            del events[line.end()]
        prior = raw
    return sorted(events.items())

def section_map(text, parts):
    events = boundaries(text)
    i, last = (0, None)
    result = {}
    for p in parts:
        at = p['start']
        while i < len(events) and events[i][0] <= at:
            last = events[i]
            i += 1
        result[at] = dict(p, inherit=last[1] if last and at - last[0] < 2400 else None)
    return result

CUE = re.compile(r'\b(?:опыт\w*|знани\w*|знаете|знаешь|уме\w*|владе\w*|понима\w*|навык\w*|способн\w*|требу\w*|обязательн\w*|желательн\w*|плюсом|преимуществом|знаком\w*|разбира\w*)\b',re.I)

AD = re.compile(r'ключевые слова (?:для поиска|вакансии)|похожие вакансии|курсы по теме|english club|обучение за сч[её]т компании|оплачива\w* (?:курсы|обучение)|корпоративн\w* (?:английск\w*|курс\w*)|доступ к (?:онлайн[- ]?)?курсам',re.I)

EMPLOYER = re.compile(r'^(?:мы |в команде )?(?:пишем|используем|применяем|разрабатываем|занимаемся|работаем|развиваем|строим|созда[её]м)\b|^(?:технологический стек|наш стек|стек проекта|наши технологии|стек команды)\s*:',re.I)
