"""Parallel map/search preparation. Only the ordered producer may publish."""
import argparse
import hashlib
import json
import os
import re
import tempfile
from pathlib import Path
from datetime import timedelta
import build as b

STAGE_PLAN = 'map-preparation-plan.json'
READY = 'map-preparation-ready.json'

def has(row, name):
    return any(a.get('name') == name and a.get('state') == 'uploaded' for a in row.get('assets', []))

def verify_components(plan):
    c, gen = plan['country'], plan['generation']
    for rid, cfg in sorted(plan['regions'].items()):
        tag = b.region_tag(c, rid, gen)
        row = b.d.release_by_tag(tag)
        if not row.get('draft'):
            raise RuntimeError('Preparation must remain a draft')
        meta = b.checked_json(tag, 'map-search.json')
        if (meta.get('region') != rid or meta.get('generation') != gen
            or len(meta.get('files', [])) != 2 or {f['role'] for f in meta['files']} != {'map', 'search'}
            or meta.get('source', {}).get('url') != cfg['source']):
            raise RuntimeError('Invalid prepared component: ' + rid)
        for f in meta['files']:
            if f['url'] != b.d.url(tag, f['filename']):
                raise RuntimeError('Invalid prepared component URL')
            b.d.verified_asset(row, f)

def checked_stage(raw, country, gen):
    p = b.check_plan_bytes(raw, hashlib.sha256(raw).hexdigest(), country, gen)
    if p['nations'] != {country:p['national']} or p['graph_regions'] != p['regions']:
        raise RuntimeError('Preparation plan must only contain its own country')
    if len(p['regions']) != (b.ADMIN[country][2] if b.COUNTRY[country]['split'] else 1):
        raise RuntimeError('Invalid prepared region count')
    if not b.COUNTRY[country]['split'] and p['regions'] != {country:p['national']}:
        raise RuntimeError('Incorrect prepared national region')
    return p

def prepare(country):
    if country not in b.COUNTRY:
        raise RuntimeError('Unknown country')
    gen = os.environ['GITHUB_RUN_ID'] + '-1'
    tag = b.marker(country, gen)
    rows = b.d.releases()
    waiting = [r for r in rows if re.fullmatch('eu-'+country+r'-all-\d+-\d+', r['tag_name']) and r.get('draft')
               and has(r, READY) and not has(r, b.PLAN_NAME) and r.get('created_at')
               and timedelta(0) <= b.d.now()-b.d.date(r['created_at']) <= timedelta(days=7)]
    if waiting:
        b.output(due='false', country=country, generation=gen, matrix='[]')
        print('Map and search are already finished and waiting; nothing is downloaded again:', waiting[0]['tag_name'], flush=True)
        return
    existing = next((r for r in rows if r['tag_name'] == tag), None)
    if existing and (not existing.get('draft') or has(existing, READY) or has(existing, b.PLAN_NAME)):
        b.output(due='false', country=country, generation=gen, matrix='[]')
        print('Already prepared or adopted; no changes made', flush=True)
        return
    if existing and has(existing, STAGE_PLAN):
        raw = b.read_release_asset(tag, STAGE_PLAN)
    else:
        with tempfile.TemporaryDirectory() as td:
            p = Path(td)/'index.json'
            b.d.download(b.INDEX,p)
            national,regions = b.country_regions(country,json.loads(p.read_text())['features'])
        raw = (json.dumps(dict(schema_version=1,country=country,generation=gen,created_at=b.d.now().isoformat(),
                 national=national,regions=regions,nations={country:national},graph_regions=regions),
                 ensure_ascii=False,indent=2)+'\n').encode()
    plan = checked_stage(raw,country,gen)
    b.create_draft(tag,b.COUNTRY[country]['name']+' offline preparation '+gen)
    for rid,cfg in plan['regions'].items():
        if rid!=country: b.create_draft(b.region_tag(country,rid,gen),cfg['name']+' offline preparation '+gen)
    if not has(b.d.release_by_tag(tag),STAGE_PLAN):
        with tempfile.TemporaryDirectory() as td:
            p=Path(td)/STAGE_PLAN;p.write_bytes(raw);b.d.upload(tag,p)
    if b.read_release_asset(tag,STAGE_PLAN)!=raw:
        raise RuntimeError('Preparation plan changed')
    digest=b.stage_plan(raw)
    b.output(due='true',country=country,generation=gen,plan_sha256=digest,
             artifact='chargeplan-preparation-'+os.environ['GITHUB_RUN_ID']+'-'+os.environ['GITHUB_RUN_ATTEMPT'],
             matrix=json.dumps(b.region_batches(plan['regions']),separators=(',',':')))

def ready(country,gen):
    tag=b.marker(country,gen)
    row=b.d.release_by_tag(tag)
    if not row.get('draft') or has(row,READY) or has(row,b.PLAN_NAME):
        return
    raw=b.read_release_asset(tag,STAGE_PLAN)
    p=checked_stage(raw,country,gen)
    verify_components(p)
    record=dict(country=country,generation=gen,sha256=hashlib.sha256(raw).hexdigest())
    with tempfile.TemporaryDirectory() as td:
        f=Path(td)/READY
        f.write_text(json.dumps(record)+'\n')
        b.d.upload(tag,f)
    if b.checked_json(tag,READY)!=record: raise RuntimeError('Preparation marker mismatch')
    print('Map and search verified. Awaiting ordered routing and publication.',flush=True)

def adopt(country,rows):
    """Only take a complete, verified recent preparation. No draft is published here."""
    for r in sorted(rows,key=lambda x:x.get('created_at') or '',reverse=True):
        match=re.fullmatch(r'eu-'+country+r'-all-(\d+-\d+)',r.get('tag_name',''))
        if not match or not r.get('draft') or not r.get('created_at'): continue
        if not timedelta(0)<=b.d.now()-b.d.date(r['created_at'])<=timedelta(days=7): continue
        if not has(r,STAGE_PLAN) or not has(r,READY) or has(r,b.PLAN_NAME): continue
        gen=match[1]
        try:
            raw=b.read_release_asset(r['tag_name'],STAGE_PLAN)
            record=b.checked_json(r['tag_name'],READY)
            if record != dict(country=country,generation=gen,sha256=hashlib.sha256(raw).hexdigest()):
                raise RuntimeError('Preparation marker does not match plan')
            p=checked_stage(raw,country,gen)
            verify_components(p)
            print('Adopting verified parallel map/search preparation',country,gen,flush=True)
            return p
        except (RuntimeError, ValueError, KeyError) as err:
            print('Ignoring unusable preparation:',str(err),flush=True)
    return None

if __name__=='__main__':
    parser=argparse.ArgumentParser()
    parser.add_argument('mode',choices=('prepare','ready'))
    parser.add_argument('country',choices=b.ORDER)
    parser.add_argument('generation',nargs='?')
    a=parser.parse_args()
    if a.mode=='prepare': prepare(a.country)
    elif re.fullmatch(r'\d+-\d+',a.generation or ''): ready(a.country,a.generation)
    else: raise RuntimeError('Invalid generation')
