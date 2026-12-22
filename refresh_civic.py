#!/usr/bin/env python3
"""Hate crimes and "Get involved" contact feeds.

  feeds/hate.json      NYPD Hate Crimes (bqiq-cu78): one compact row per confirmed hate-crime complaint
                       [year-month, precinct, bias group, bias motive, law class, offence] - no names, dates or places
                       beyond month and precinct (the dataset has nothing finer).
  feeds/involved.json  Community board offices (ruf7-3wgc), current City Council members (uvw5-9znb) and
                       precinct station-house phone numbers (as listed by the community boards).
"""
import os, re, sys, json, datetime, requests

BASE = 'https://data.cityofnewyork.us/resource/{}.json'
TOKEN = os.environ.get('SOCRATA_APP_TOKEN'); HEAD = {'X-App-Token': TOKEN} if TOKEN else {}
HERE = os.path.dirname(os.path.abspath(__file__))
TODAY = datetime.date.today()


def get(ds, **p):
    for t in range(3):
        try:
            r = requests.get(BASE.format(ds), params=dict({'$limit': 50000}, **p), headers=HEAD, timeout=300)
            r.raise_for_status(); return r.json()
        except Exception as e:
            err = e
    print(f'warn: {ds}: {err}', file=sys.stderr); return None


def meta(ds):
    try:
        return requests.get(f'https://data.cityofnewyork.us/api/views/{ds}.json', timeout=60).json()
    except Exception:
        return {}


def write(name, obj):
    path = os.path.join(HERE, 'feeds', name); os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path + '.tmp', 'w') as f:
        json.dump(obj, f, separators=(',', ':'))
    os.replace(path + '.tmp', path)


def hate():
    rows = get('bqiq-cu78', **{'$select': 'complaint_year_number as y, month_number as m, complaint_precinct_code as p, '
                                          'offense_category as c, bias_motive_description as b, law_code_category_description as l, '
                                          'offense_description as o, record_create_date as d'})
    if not rows:
        print('hate crimes unavailable; feed kept', file=sys.stderr); return
    lists = {'c': [], 'b': [], 'l': [], 'o': []}
    def ix(k, v):
        v = (v or 'Unknown').strip()
        L = lists[k]
        if v not in L: L.append(v)
        return L.index(v)
    out, thr = [], ''
    for r in rows:
        try:
            y, m = int(r['y']), int(r['m'])
        except Exception:
            continue
        if y < 2019:
            continue   # the dataset starts in 2019; a handful of earlier-dated complaints are dropped
        thr = max(thr, (r.get('d') or '')[:10])
        out.append([f'{y}-{m:02d}', str(r.get('p') or '').split('.')[0], ix('c', r.get('c')), ix('b', r.get('b')),
                    ix('l', r.get('l')), ix('o', r.get('o'))])
    out.sort()
    write('hate.json', {'generated': TODAY.isoformat(), 'data_through': thr, 'source': 'NYPD Hate Crimes (bqiq-cu78)',
                        'columns': ['month', 'precinct', 'group', 'motive', 'law', 'offense'],
                        'groups': lists['c'], 'motives': lists['b'], 'laws': lists['l'], 'offenses': lists['o'], 'rows': out})
    print(f'wrote feeds/hate.json: {len(out)} complaints through {thr}')


def phones(s):
    """'103 - (718) 657-8181 113 - (718) 712-7733' / '19: (212) 452-0600 CPP: ...' -> {'103': '(718) 657-8181', ...}"""
    out = {}
    for k, ph in re.findall(r'([0-9]{1,3}|CPP|MSP|MNP|PSA ?\d+)\s*[-:]\s*(\(\d{3}\)\s*\d{3}-\d{4})', s or ''):
        key = {'CPP': '22', 'MSP': '14', 'MNP': '18'}.get(k, k)
        out[key] = ph
    return out


def involved():
    cbs = get('ruf7-3wgc')
    cm = get('uvw5-9znb', **{'$where': f"term_end >= '{TODAY.isoformat()}' OR term_end IS NULL", '$order': 'term_start'})
    if not cbs or cm is None:
        print('contact data unavailable; feed kept', file=sys.stderr); return
    cb_out, pct_phone = {}, {}
    for r in cbs:
        cid = str(r.get('community_board_1') or '').strip()
        if not cid:
            continue
        web = r.get('cb_website'); web = web.get('url') if isinstance(web, dict) else web
        cb_out[cid] = {k: (r.get(f) or '').strip() for k, f in (
            ('name', 'community_board'), ('boro', 'borough'), ('hoods', 'neighborhoods'), ('address', 'cb_office_address'),
            ('phone', 'cb_office_phone'), ('email', 'cb_office_email'), ('chair', 'cb_chair'),
            ('dm', 'cb_district_manager'), ('meets', 'cb_board_meeting'), ('cabinet', 'cb_cabinet_meeting'))}
        cb_out[cid]['web'] = web or ''
        ph = phones(r.get('cb_precinct_phone_s'))
        if not ph and r.get('cb_precinct_s') and re.match(r'^\s*\d+\s*$', r['cb_precinct_s']):
            m = re.search(r'\(\d{3}\)\s*\d{3}-\d{4}', r.get('cb_precinct_phone_s') or '')
            if m: ph = {r['cb_precinct_s'].strip(): m.group(0)}
        pct_phone.update(ph)
    council = {}
    for r in cm:   # ordered by term start: the latest term wins
        d = str(r.get('district') or '').split('.')[0]
        if d and r.get('name'):
            council[d] = {'name': r['name'], 'term_end': (r.get('term_end') or '')[:10]}
    upd = lambda ds: datetime.datetime.fromtimestamp(meta(ds).get('rowsUpdatedAt', 0) or 0, datetime.timezone.utc).date().isoformat()
    write('involved.json', {'generated': TODAY.isoformat(), 'cb': cb_out, 'council': council, 'precinct_phone': pct_phone,
                            'sources': {'cb': ['NYC Community Boards (ruf7-3wgc)', upd('ruf7-3wgc')],
                                        'council': ['City Council Members (uvw5-9znb)', upd('uvw5-9znb')]}})
    print(f'wrote feeds/involved.json: {len(cb_out)} boards, {len(council)} council members, {len(pct_phone)} precinct phones')


if __name__ == '__main__':
    for f in (hate, involved):
        try:
            f()
        except Exception as e:
            print(f'warn: {f.__name__} failed: {e}', file=sys.stderr)
