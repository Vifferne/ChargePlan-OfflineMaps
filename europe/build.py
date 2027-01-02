"""Ordered, resumable European production. Existing DK/DE producers are unchanged.
A complete aggregate is the only discovery marker. Never mix graph IDs.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from datetime import timedelta
from urllib.parse import urlparse

# Make the CLI module available to the staging helper without reimporting
# and reapplying the shared producer wrappers.
if __name__ == '__main__':
    sys.modules.setdefault('build', sys.modules[__name__])

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'germany'))
import build_de as d
import geofabrik
import monthly_source
import source_checkpoint
import transport
from baseline_store import Store

# Geofabrik resilience is shared by every country in the European queue.
_original_download = d.download
def download_source(url, path):
    if geofabrik.trusted(url):
        if path.name == 'parent.osm.pbf' and os.environ.get('GEOFABRIK_SHARED_PBF_DIR'):
            return shared_parent(url, path, Path(os.environ['GEOFABRIK_SHARED_PBF_DIR']))
        if url.endswith('.osm.pbf'): return monthly_source.fetch(url, path)
        return geofabrik.download(url, path)
    return _original_download(url, path)
d.download = download_source

def shared_parent(url, path, folder):
    # This directory belongs to a single runner and batch, not a cross-run
    # mutable cache. Reuse only exactly the already verified source bytes.
    folder.mkdir(parents=True, exist_ok=True)
    key = hashlib.sha256(url.encode()).hexdigest()
    data, proof = folder/(key+'.pbf'), folder/(key+'.sha256')
    if not data.exists() or not proof.exists() or geofabrik.digest(data) != proof.read_text().strip():
        data.unlink(missing_ok=True)
        proof.unlink(missing_ok=True)
        monthly_source.fetch(url, data)
        proof.write_text(geofabrik.digest(data)+'\n')
    else:
        print('Reusing verified national extract for region:', url, flush=True)
    geofabrik.link_or_copy(data, path)

def region_batches(regions):
    # Bounded batches by exact parent URL; independent sources stay separate.
    sources = {}
    groups = []
    for rid,cfg in sorted(regions.items()):
        if cfg.get('extract'):
            sources.setdefault(cfg['source'], []).append(rid)
        else:
            groups.append([rid])
    for ids in sources.values():
        groups.extend(ids[i:i+3] for i in range(0,len(ids),3))
    return [{'id': ids[0], 'regions': ids} for ids in groups]

def map_batch(c,gen,regions):
    plan=configure(c,gen)
    if not isinstance(regions,list) or not regions or len(regions)>3 or len(set(regions))!=len(regions):
        raise RuntimeError('Invalid regional batch')
    groups=[g['regions'] for g in region_batches(plan['regions'])]
    if regions not in groups:
        raise RuntimeError('Batch does not match immutable plan')
    # The first batch of a national file downloads it; the others wait for its copy.
    source=plan['regions'][regions[0]]['source']
    first=next(g for g in groups if plan['regions'][g[0]]['source']==source)
    role='download' if regions==first else 'wait'
    failures=[]
    with tempfile.TemporaryDirectory(prefix='verified-parent-',dir=ROOT) as td:
        env={**os.environ,'GEOFABRIK_SHARED_PBF_DIR':td,'MONTHLY_SOURCE':role}
        for rid in regions:
            # One process per region keeps the original build and its globals isolated.
            # Remove only this runner's temporary work after each attempt.
            try:
                subprocess.run([sys.executable,__file__,'map',c,gen,rid],env=env,check=True)
            except subprocess.CalledProcessError:
                failures.append(rid)
            finally:
                for folder in (d.WORK,d.DIST):
                    if folder.exists():
                        shutil.rmtree(folder)
    if failures:
        raise RuntimeError('Regional batch incomplete: '+', '.join(failures))


# Order is a production contract, not the order of the GitHub Releases UI.
# split countries require a verified subdivision set; fail closed otherwise.
COUNTRIES = [
    ('at','austria','Österreich','Wien',[[48.2082,16.3738],[48.3069,14.2858]],False),
    ('it','italy','Italia','Roma',[[41.9028,12.4964],[43.7696,11.2558]],True),
    ('no','norway','Norge','Oslo',[[59.9139,10.7522],[59.7439,10.2045]],False),
    ('se','sweden','Sverige','Stockholm',[[59.3293,18.0686],[59.8586,17.6389]],False),
    ('fi','finland','Suomi','Helsinki',[[60.1699,24.9384],[60.4518,22.2666]],False),
    ('es','spain','España','Madrid',[[40.4168,-3.7038],[40.9701,-5.6635]],True),
    ('pt','portugal','Portugal','Lisboa',[[38.7223,-9.1393],[39.2362,-8.685]],True),
    ('nl','netherlands','Nederland','Amsterdam',[[52.3676,4.9041],[52.0907,5.1214]],False),
    ('be','belgium','België','Brussel',[[50.8503,4.3517],[51.2194,4.4025]],False),
    ('lu','luxembourg','Luxembourg','Luxembourg',[[49.6116,6.1319],[49.847,6.099]],False),
    ('pl','poland','Polska','Warszawa',[[52.2297,21.0122],[51.7592,19.456]],True),
    ('fr','france','France','Paris',[[48.8566,2.3522],[49.2583,4.0317]],True),
    # Remaining EU members, appended without changing existing priorities.
    # Mainland countries grow the connected graph before the island packs.
    ('cz','czech-republic','Tjekkiet','Praha',[[50.0755,14.4378],[49.1951,16.6068]],False),
    ('sk','slovakia','Slovakiet','Bratislava',[[48.1486,17.1077],[48.3064,18.0764]],False),
    ('hu','hungary','Ungarn','Budapest',[[47.4979,19.0402],[47.6875,17.6504]],False),
    ('si','slovenia','Slovenien','Ljubljana',[[46.0569,14.5058],[46.5547,15.6459]],False),
    ('hr','croatia','Kroatien','Zagreb',[[45.8150,15.9819],[45.4929,15.5553]],False),
    ('ro','romania','Rumænien','București',[[44.4268,26.1025],[44.8565,26.0256]],False),
    ('bg','bulgaria','Bulgarien','София',[[42.6977,23.3219],[42.1354,24.7453]],False),
    ('gr','greece','Grækenland','Αθήνα',[[37.9838,23.7275],[37.9386,22.9322]],False),
    ('lt','lithuania','Litauen','Vilnius',[[54.6872,25.2797],[54.8985,23.9036]],False),
    ('lv','latvia','Letland','Rīga',[[56.9496,24.1052],[56.6511,23.7214]],False),
    ('ee','estonia','Estland','Tallinn',[[59.4370,24.7536],[58.3780,26.7290]],False),
    ('ie','ireland-and-northern-ireland','Irland (inkl. Nordirland)','Dublin',[[53.3498,-6.2603],[53.4018,-6.3045]],False),
    ('mt','malta','Malta','Valletta',[[35.8920,14.5058],[35.9099,14.4256]],False),
    ('cy','cyprus','Cypern','Λευκωσία',[[35.1461,33.3410],[34.9229,33.6233]],False),
    # England, Scotland and Wales. Northern Ireland is part of the Irish package.
    ('gb','united-kingdom','Storbritannien','London',[[51.5074,-0.1278],[52.2053,0.1218]],True),
]
ORDER = [x[0] for x in COUNTRIES]
COUNTRY = {c:dict(slug=s,name=n,city=t,route=r,split=b) for c,s,n,t,r,b in COUNTRIES}
GERMAN_REGIONS = dict(d.REGIONS)
GERMAN_TESTS = list(d.CROSS)
ORIGINAL_SEARCH = d.search_check
ORIGINAL_RELEASE = d.release_by_tag
ORIGINAL_GH = d.gh
INDEX = 'https://download.geofabrik.de/index-v1.json'
CROSS = [
    ('de','at','München–Innsbruck',[[48.1374,11.5755],[47.2692,11.4041]]),
    ('at','it','Innsbruck–Bolzano',[[47.2692,11.4041],[46.4983,11.3548]]),
    ('dk','se','København–Malmö',[[55.6761,12.5683],[55.6049,13.0038]]),
    ('se','no','Göteborg–Oslo',[[57.7089,11.9746],[59.9139,10.7522]]),
    ('se','fi','Luleå–Tornio',[[65.5848,22.1547],[65.8481,24.1466]]),
    ('es','pt','Badajoz–Elvas',[[38.8794,-6.9707],[38.8815,-7.1628]]),
    ('de','nl','Kleve–Nijmegen',[[51.7893,6.1381],[51.8126,5.8372]]),
    ('de','be','Aachen–Eupen',[[50.7753,6.0839],[50.6309,6.0319]]),
    ('de','lu','Trier–Luxembourg',[[49.7499,6.6371],[49.6116,6.1319]]),
    ('de','pl','Frankfurt Oder–Słubice',[[52.3471,14.5506],[52.3509,14.5606]]),
    ('de','fr','Saarbrücken–Metz',[[49.2402,6.9969],[49.1193,6.1757]]),
    ('fr','es','Perpignan–Girona',[[42.6887,2.8948],[41.9794,2.8214]]),
    ('fr','it','Nice–Ventimiglia',[[43.7102,7.2620],[43.7912,7.6076]]),
    ('de','cz','Dresden–Praha',[[51.0504,13.7373],[50.0755,14.4378]]),
    ('at','sk','Wien–Bratislava',[[48.2082,16.3738],[48.1486,17.1077]]),
    ('sk','hu','Bratislava–Győr',[[48.1486,17.1077],[47.6875,17.6504]]),
    ('at','si','Graz–Maribor',[[47.0707,15.4395],[46.5547,15.6459]]),
    ('si','hr','Ljubljana–Zagreb',[[46.0569,14.5058],[45.8150,15.9819]]),
    ('hu','ro','Szeged–Arad',[[46.2530,20.1414],[46.1866,21.3123]]),
    ('ro','bg','Giurgiu–Ruse',[[43.9037,25.9699],[43.8356,25.9657]]),
    ('bg','gr','Blagoevgrad–Thessaloniki',[[42.0209,23.0943],[40.6401,22.9444]]),
    ('pl','lt','Suwałki–Kaunas',[[54.1115,22.9300],[54.8985,23.9036]]),
    ('lt','lv','Šiauliai–Jelgava',[[55.9349,23.3137],[56.6511,23.7214]]),
    ('lv','ee','Valmiera–Tartu',[[57.5385,25.4264],[58.3780,26.7290]]),
]

def valid_source(u):
    p = urlparse(u)
    if p.scheme not in ('http','https') or p.netloc != 'download.geofabrik.de' or not (p.path.startswith('/europe/') or p.path in ('/africa/canary-islands-latest.osm.pbf','/africa/canary-islands/canary-islands-latest.osm.pbf')) or not p.path.endswith('-latest.osm.pbf'):
        raise RuntimeError('Unapproved source: '+u)
    return 'https://download.geofabrik.de'+p.path

def marker(c, gen): return 'eu-'+c+'-all-'+gen

def region_tag(c, rid, gen):
    return marker(c,gen) if rid == c else 'eu-'+rid+'-'+gen

def public(r): return not r['draft'] and not r['prerelease'] and bool(r.get('published_at'))

def completed(releases):
    out = {}
    for c in ORDER:
        rows = [r for r in releases if public(r) and re.fullmatch('eu-'+c+r'-all-\d+-\d+',r['tag_name'])]
        if rows: out[c] = max(rows, key=lambda r:d.date(r['published_at']))
    return out

def choose(done, now, requested=(), ready=(), busy=()):
    # Finish the initial coverage before refreshing already published countries.
    # With a shared graph, countries are independent: publish a prepared country
    # first and do not duplicate maps that another job is already building.
    missing=[c for c in ORDER if c not in done]
    for c in missing:
        if c in ready: return c
    for c in missing:
        if c not in busy: return c
    if missing: return None
    # A user-requested preparation can trigger an early update after initial coverage.
    for c in requested:
        if c in ORDER: return c
    due = [c for c in ORDER if now-d.date(done[c]['published_at']) >= timedelta(days=30)]
    return min(due,key=lambda c:d.date(done[c]['published_at'])) if due else None

def requested_updates(done, rows, now):
    """Distinguish manual ready drafts from normal production and old preparations."""
    requests = []
    for r in rows:
        m = re.fullmatch(r'eu-([a-z]{2})-all-(\d+-\d+)',r.get('tag_name',''))
        if not m or not r.get('draft') or not r.get('created_at'): continue
        c = m[1]
        if c not in done: continue
        created = d.date(r['created_at'])
        if not d.date(done[c]['published_at']) < created <= now: continue
        assets = {a.get('name') for a in r.get('assets',[]) if a.get('state')=='uploaded'}
        if {'map-preparation-plan.json','map-preparation-ready.json'} <= assets:
            requests.append((created,c))
    return list(dict.fromkeys(c for _,c in sorted(requests)))

def resumable(rows, now):
    """Countries with a fresh prepared or partly produced draft."""
    found=set()
    for r in rows:
        m=re.fullmatch(r'eu-([a-z]{2})-all-\d+-\d+',r.get('tag_name',''))
        if not m or not r.get('draft') or not r.get('created_at'): continue
        if not timedelta(0)<=now-d.date(r['created_at'])<=timedelta(days=7): continue
        assets={a.get('name') for a in r.get('assets',[]) if a.get('state')=='uploaded'}
        if 'map-preparation-ready.json' in assets: found.add(m[1])
        elif PLAN_NAME in assets and ('map-search.json' in assets or 'routing-index.json' in assets): found.add(m[1])
    return found

def active_preparations():
    """Countries whose independent map job is queued or running right now."""
    found=set()
    try:
        rows=json.loads(ORIGINAL_GH('api',f'repos/{d.REPO}/actions/workflows/prepare-europe-country.yml/runs?branch=main&per_page=100'))['workflow_runs']
    except (subprocess.CalledProcessError,ValueError,KeyError) as err:
        print('Preparation status unavailable:',str(err),flush=True)
        return found
    for r in rows:
        m=re.fullmatch(r'Prepare maps · ([a-z]{2})',r.get('display_title') or '')
        if m and r.get('status')!='completed': found.add(m[1])
    return found

def graph_pending(now):
    """Is the one shared calculation under way, or due for an automatic retry?"""
    try:
        rows=json.loads(ORIGINAL_GH('api',f'repos/{d.REPO}/actions/workflows/build-europe-graph.yml/runs?branch=main&per_page=1'))['workflow_runs']
    except (subprocess.CalledProcessError,ValueError,KeyError) as err:
        print('Shared graph status unavailable:',str(err),flush=True)
        return False
    return bool(rows) and (rows[0]['status']!='completed' or (rows[0]['conclusion']!='success' and now-d.date(rows[0]['updated_at'])<timedelta(hours=48)))

def wait_release(tag):
    # New draft releases are eventually consistent in GitHub list/download APIs.
    # Do not recreate a release because one immediately following read misses it.
    for delay in (1,2,4,8,15,20,30,30):
        try: return ORIGINAL_RELEASE(tag)
        except (RuntimeError,subprocess.CalledProcessError) as err:
            print('Waiting for release '+tag+': '+str(err),flush=True)
            time.sleep(delay)
    return ORIGINAL_RELEASE(tag)

def retry_read(*args):
    for delay in (2,4,8,15,30):
        try: return ORIGINAL_GH(*args)
        except subprocess.CalledProcessError as err:
            print('Retrying release metadata read:',str(err),flush=True); time.sleep(delay)
    return ORIGINAL_GH(*args)

d.gh=retry_read
d.release_by_tag=wait_release
d.upload=transport.upload_draft

def read_release_asset(tag, name):
    """Fetch by immutable asset ID, including authenticated draft releases.

    Never depend on the public/tag download endpoint for a draft. Verify exact
    bytes (not a decoded/re-encoded string), and retry eventual consistency.
    """
    for delay in (0, 2, 4, 8, 15, 30):
        if delay: time.sleep(delay)
        try:
            r=d.release_by_tag(tag)
            matches=[a for a in r['assets'] if a['name']==name and a.get('state')=='uploaded']
            if len(matches)!=1: raise RuntimeError('Missing unique uploaded asset '+tag+'/'+name)
            aid=int(matches[0]['id'])
            raw=subprocess.check_output(['gh','api',f'repos/{d.REPO}/releases/assets/{aid}',
                '-H','Accept: application/octet-stream'],timeout=120)
            d.verified_asset(r,{'filename':name,'bytes':len(raw),'sha256':hashlib.sha256(raw).hexdigest()})
            return raw
        except (RuntimeError,subprocess.CalledProcessError,subprocess.TimeoutExpired) as err:
            print('Retrying verified asset ID read:',tag,name,str(err),flush=True)
            last=err
    raise RuntimeError('Cannot read verified asset '+tag+'/'+name) from last

def checked_json(tag, name):
    return json.loads(read_release_asset(tag,name))

PLAN_DIR=ROOT/'workflow-plan'
RESTORED_DIR=ROOT/'restored-plans'
PLAN_NAME='production-plan.json'

def check_plan_bytes(raw, digest, c, gen):
    if not re.fullmatch(r'[a-f0-9]{64}',digest) or hashlib.sha256(raw).hexdigest()!=digest:
        raise RuntimeError('Production plan checksum mismatch')
    plan=json.loads(raw)
    if plan.get('schema_version')!=1 or plan.get('country')!=c or plan.get('generation')!=gen:
        raise RuntimeError('Immutable build plan identity mismatch')
    if not plan.get('regions') or not plan.get('national') or c not in plan.get('nations',{}):
        raise RuntimeError('Incomplete immutable production plan')
    if set(plan['regions'])-set(plan.get('graph_regions',{})):
        raise RuntimeError('Incomplete graph region registry')
    return plan

def restored_plan(gen=None):
    """All previous successful attempts in this run must agree byte for byte."""
    copies=[]
    for p in sorted(RESTORED_DIR.glob('chargeplan-plan-*/'+PLAN_NAME)):
        raw=p.read_bytes(); digest=(p.parent/'plan.sha256').read_text().strip()
        plan=json.loads(raw)
        if plan.get('country') not in COUNTRY: raise RuntimeError('Unknown restored plan country')
        selected=plan.get('generation')
        if not re.fullmatch(r'\d+-\d+',selected or ''): raise RuntimeError('Invalid restored generation')
        check_plan_bytes(raw,digest,plan['country'],gen or selected)
        copies.append(raw)
    if copies and any(raw!=copies[0] for raw in copies):
        raise RuntimeError('Conflicting immutable workflow plans; refusing to build')
    return copies[0] if copies else None

def stage_plan(raw):
    PLAN_DIR.mkdir(parents=True,exist_ok=True)
    digest=hashlib.sha256(raw).hexdigest()
    (PLAN_DIR/PLAN_NAME).write_bytes(raw)
    (PLAN_DIR/'plan.sha256').write_text(digest+'\n',encoding='ascii')
    return digest

# Verified administrative coverage, not Geofabrik macro-region counts.
# GeoBoundaries gbOpen metadata points to versioned, licensed geometry files.
ADMIN = {
    'it': ('ITA','ADM2',20,'Creative Commons Attribution 3.0 License'),
    'es': ('ESP','ADM1',19,'Creative Commons Attribution 4.0 International (CC BY 4.0)'),
    'pt': ('PRT','ADM1',20,'Open Data Commons Open Database License 1.0'),
    'pl': ('POL','ADM1',16,'Open Data Commons Open Database License 1.0'),
    'fr': ('FRA','ADM1',13,'Etalab Open License 2.0'),
    'gb': ('GBR','ADM1',3,'Open Data Commons Open Database License 1.0'),
}

# Each nation is its own Geofabrik extract, so no boundary file is needed.
GB_NATIONS = {
    'gb-england': ('england','England','London',[[51.5074,-0.1278],[52.2053,0.1218]]),
    'gb-scotland': ('scotland','Skotland','Edinburgh',[[55.9533,-3.1883],[55.8642,-4.2518]]),
    'gb-wales': ('wales','Wales','Cardiff',[[51.4816,-3.1791],[51.6214,-3.9436]]),
}
GB_LOCAL_TESTS = [
    ('Carlisle–Glasgow',[[54.8925,-2.9329],[55.8642,-4.2518]]),
    ('Bristol–Cardiff',[[51.4545,-2.5879],[51.4816,-3.1791]]),
]
CHANNEL_TEST = ('Calais–Dover',[[50.9513,1.8587],[51.1279,1.3134]])

# The region registry and all five geometry editions passed the live preflight
# on 2026-12-30. Do not follow a mutable /api/current pointer: it can change
# the administrative level, license, or region IDs without warning. Road/map
# extracts still update normally. Upgrade this pinned snapshot only after the
# same coverage, identity and licensing checks have passed for every country.
BOUNDARY_SNAPSHOT='1c423398df24ddf6e730b116567d2181c9782778d0459c3f3b76ca2f9f12b6bc'
BOUNDARY_METADATA={
    'it': ('ISTAT, National Institute of Statistics','http://www.istat.it/it/archivio/222527','https://www.istat.it/it/note-legali','2023'),
    'es': ('Instituto Geografico Nacional','http://centrodedescargas.cnig.es/CentroDescargas/index.jsp','http://centrodedescargas.cnig.es/CentroDescargas/index.jsp#','2017'),
    'pt': ('DG Territory','https://snig.dgterritorio.gov.pt/rndg/srv/por/catalog.search#/metadata/5e3debf1-6cde-4ff2-8301-a86799231907','https://opendatacommons.org/licenses/odbl/1-0/','2016'),
    'pl': ('OpenStreetMap contributors, Wambacher','https://wambachers-osm.website/boundaries/','https://opendatacommons.org/licenses/odbl/1-0/','2017'),
    'fr': ('Institut national de l’information géographique et forestière (IGN-F)','https://geoservices.ign.fr/adminexpress','https://geoservices.ign.fr/sites/default/files/2021-11/IGNF_ADMIN_EXPRESS_3-1.html','2022'),
}

def official_regions(c,national,features,country_id):
    import unicodedata
    from shapely.geometry import shape, mapping, MultiPoint, Point
    from shapely.ops import unary_union, voronoi_diagram
    iso,level,count,license_name=ADMIN[c]
    source,source_url,license_url,year=BOUNDARY_METADATA[c]
    u='https://www.geoboundaries.org/data/snapshots/'+BOUNDARY_SNAPSHOT+'/gbOpen/'+iso+'/'+level+'/geoBoundaries-'+iso+'-'+level+'_simplified.geojson'
    with tempfile.TemporaryDirectory() as td:
        p=Path(td)/'boundaries.geojson'; d.download(u,p); boundary_sha=d.sha(p); rows=json.loads(p.read_text())['features']
    if len(rows)!=count: raise RuntimeError('Incomplete administrative geometry '+c)
    if any(f.get('properties',{}).get('shapeGroup')!=iso or f.get('properties',{}).get('shapeType')!=level for f in rows):
        raise RuntimeError('Pinned boundary identity mismatch '+c)
    attribution={'provider':'geoBoundaries gbOpen','source':source,'source_url':source_url,'license':license_name,'license_url':license_url,'boundary_id':iso+'-'+level+'@'+BOUNDARY_SNAPSHOT,'year':year,'snapshot':BOUNDARY_SNAPSHOT,'download_url':u,'sha256':boundary_sha,'transformation':'Buffered administrative polygons; remaining national extract coverage assigned to nearest regional representative cell.'}
    country_poly=shape(national['geometry']).buffer(0)
    extras={rid:shape(g).buffer(0) for rid,g in national.get('additional_geometries',{}).items()}
    official={}; names={}
    for f in rows:
        name=f['properties'].get('shapeName')
        if not isinstance(name,str) or not name.strip(): raise RuntimeError('Missing administrative region name '+c)
        # The Portuguese source has several legacy double-encoded names.
        if c=='pt' and ('Ã' in name or 'Â' in name):
            try: name=name.encode('latin-1').decode('utf-8')
            except (UnicodeEncodeError,UnicodeDecodeError): raise RuntimeError('Invalid Portuguese region encoding')
        slug=re.sub('[^a-z0-9]+','-',unicodedata.normalize('NFKD',name).encode('ascii','ignore').decode().lower()).strip('-')
        if c=='es' and slug.endswith('-ceuta'): slug='ceuta'
        if c=='es' and slug.endswith('-melilla'): slug='melilla'
        rid=c+'-'+slug; geom=shape(f['geometry']).buffer(0)
        if rid in official or not slug or geom.is_empty or not geom.is_valid: raise RuntimeError('Invalid or duplicate administrative region '+name)
        # The two small autonomous cities have dedicated Geofabrik extracts.
        # Use the authoritative extraction footprint and validate the actual city,
        # not offshore/disputed geometry in a different boundary edition.
        if rid in ('es-ceuta','es-melilla'):
            anchor={'es-ceuta':(-5.316,35.889),'es-melilla':(-2.938,35.292)}[rid]
            if rid not in extras or not extras[rid].covers(Point(*anchor)):
                raise RuntimeError('Dedicated city extract does not cover '+name)
            print('Dedicated extraction footprint',rid,extras[rid].bounds,'administrative bounds',geom.bounds,flush=True)
            geom=extras[rid]
        elif geom.difference(country_poly.buffer(.035)).area>geom.area*.02: raise RuntimeError('National extract does not cover administrative region '+name)
        official[rid]=geom; names[rid]=name
    # Small overlap makes local searches and map rendering stable at borders.
    buffered={rid:poly.buffer(.015) for rid,poly in official.items()}
    union=unary_union(list(buffered.values()))
    # Allocate mainland data only to regions having that mainland source.
    # Dedicated island/city packs must never claim mainland data they cannot read.
    for rid,g in extras.items():
        if rid not in buffered: raise RuntimeError('Unmatched dedicated source '+rid)
        buffered[rid]=g
    union=unary_union(list(buffered.values()))
    remaining=country_poly.difference(union)
    points={rid:g.representative_point() for rid,g in official.items() if rid not in extras}
    cells=voronoi_diagram(MultiPoint(list(points.values())),envelope=country_poly.envelope.buffer(1))
    effective=dict(buffered)
    for cell in cells.geoms:
        match=[rid for rid,pt in points.items() if cell.covers(pt)]
        if len(match)!=1: raise RuntimeError('Unambiguous regional coverage cell required')
        rid=match[0]; effective[rid]=effective[rid].union(remaining.intersection(cell)).buffer(0)
    if country_poly.difference(unary_union(list(effective.values())).buffer(.00001)).area>max(1e-8,country_poly.area*1e-7):
        raise RuntimeError('National map coverage gap: '+c)
    # Prefer a smaller official Geofabrik source only if it covers the entire
    # requested extraction polygon; otherwise use the complete national PBF.
    candidates=[]
    for f in features:
        prop=f['properties']; url=prop.get('urls',{}).get('pbf')
        if prop.get('parent')!=country_id or not url: continue
        try: source=valid_source(url)
        except RuntimeError: continue
        geom=shape(f['geometry']).buffer(0)
        if not geom.is_empty: candidates.append((geom.area,geom,source))
    regions={}
    for rid,geom in effective.items():
        source=national.get('additional_sources',{}).get(rid,national['source'])
        if rid not in national.get('additional_sources',{}):
            for _,child,u in sorted(candidates,key=lambda x:x[0]):
                if child.covers(geom): source=u; break
        regions[rid]={'id':rid,'country':c,'name':names[rid],'source':source,'bounds':list(official[rid].bounds),'geometry':mapping(geom),'admin_geometry':mapping(official[rid]),'city':None,'route':None,'extract':True,'boundary_attribution':attribution}
    if extras: attribution['dedicated_extracts']='Canary Islands, Ceuta and Melilla use their official Geofabrik extraction footprints; dedicated city location verified.'
    national['boundary_attribution']=attribution
    print('Verified administrative registry',c,len(regions),', '.join(sorted(names.values())),flush=True)
    return national,regions

def country_regions(c, features):
    from shapely.geometry import shape
    cfg = COUNTRY[c]
    url = d.BASE+cfg['slug']+'-latest.osm.pbf'
    # Catalog entries historically use HTTP or HTTPS and can have URL aliases.
    # Match the canonical country identifier or exact path, then use HTTPS only.
    def fid(f): return str(f['properties'].get('id') or f.get('id') or '')
    def pbf(f): return f['properties'].get('urls',{}).get('pbf') or ''
    hit=[f for f in features if urlparse(pbf(f)).path==urlparse(url).path]
    if not hit: hit=[f for f in features if fid(f).split('/')[-1]==cfg['slug'] and f['properties'].get('parent')=='europe']
    if len(hit)!=1:
        print('Catalog candidates:',[(fid(f),pbf(f)) for f in features if cfg['slug'] in fid(f).lower()][:15],flush=True)
        raise RuntimeError('Missing unique Geofabrik country '+c)
    country = hit[0]
    poly = shape(country['geometry']).buffer(0)
    if poly.is_empty: raise RuntimeError('Missing country polygon '+c)
    def make(f,rid,city=None,route=None):
        p=f['properties']; geom=shape(f['geometry']).buffer(0)
        u=valid_source(url if rid==c else p['urls']['pbf'])
        return {'id':rid,'country':c,'name':p.get('name',rid),'source':u,'bounds':list(geom.bounds),'geometry':f['geometry'],'city':city,'route':route}
    national = make(country,c,cfg['city'],cfg['route'])
    if c=='es':
        from shapely.geometry import mapping
        from shapely.ops import unary_union
        full=poly
        sources={}; footprints={}
        for rid,slug,base in (
            ('es-canarias','canary-islands','https://download.geofabrik.de/africa/canary-islands/'),
            ('es-ceuta','ceuta','https://download.geofabrik.de/europe/spain/ceuta/'),
            ('es-melilla','melilla','https://download.geofabrik.de/europe/spain/melilla/'),
        ):
            extra=[f for f in features if urlparse(pbf(f)).path.endswith('/'+slug+'-latest.osm.pbf') or fid(f).split('/')[-1]==slug]
            extra_url=valid_source(pbf(extra[0])) if len(extra)==1 else valid_source(base+slug+'-latest.osm.pbf')
            if len(extra)==1: extra_geo=shape(extra[0]['geometry']).buffer(0)
            else:
                with tempfile.TemporaryDirectory() as td:
                    path=Path(td)/'extra.geojson'; d.download(base+slug+'.geojson',path)
                    data=json.loads(path.read_text())
                    extra_geo=unary_union([shape(f['geometry']).buffer(0) for f in data['features']]) if data['type']=='FeatureCollection' else shape(data['geometry'] if data['type']=='Feature' else data).buffer(0)
            if extra_geo.is_empty or not extra_geo.is_valid: raise RuntimeError('Invalid extract polygon for '+rid)
            full=full.union(extra_geo).buffer(0)
            sources[rid]=extra_url
            footprints[rid]=mapping(extra_geo)
        national.update(geometry=mapping(full),bounds=list(full.bounds),additional_sources=sources,additional_geometries=footprints)
    if c=='gb':
        from shapely.geometry import mapping
        from shapely.ops import unary_union
        regions={}
        for rid,(slug,name,city,route) in GB_NATIONS.items():
            found=[f for f in features if f['properties'].get('parent')==fid(country) and fid(f).split('/')[-1]==slug and pbf(f)]
            if len(found)!=1: raise RuntimeError('Missing unique British extract '+slug)
            regions[rid]={**make(found[0],rid,city,route),'name':name}
        full=unary_union([shape(r['geometry']).buffer(0) for r in regions.values()])
        # The same three files serve maps and routes: nothing is downloaded twice.
        national.update(source=regions['gb-england']['source'],geometry=mapping(full),bounds=list(full.bounds),
                        additional_sources={rid:r['source'] for rid,r in regions.items() if rid!='gb-england'})
        return national,regions
    if not cfg['split']: return national,{c:national}
    return official_regions(c,national,features,fid(country))


def create_draft(tag, title):
    # Always tag the current main. GitHub answers HTTP 403 when a tag would point
    # to an older commit whose workflow files have since changed.
    existing=[r for r in d.releases() if r['tag_name']==tag]
    if existing:
        if len(existing)!=1: raise RuntimeError('Duplicate tag '+tag)
        return
    d.run('gh','release','create',tag,'--repo',d.REPO,'--target','main','--draft','--latest=false','--title',title,'--notes','Independent offline map/search and coordinated routing. The complete aggregate manifest is published last.')
    wait_release(tag)

def output(**values):
    with open(os.environ['GITHUB_OUTPUT'],'a') as f:
        for k,v in values.items(): print(k+'='+str(v),file=f)

def verify_marker(r,c):
    m=checked_json(r['tag_name'],'manifest.json')
    if m.get('region',{}).get('id')!=c or m.get('version')!=r['tag_name'] or m.get('package_type')!='aggregate' or not m.get('graph_id') or not m.get('files'):
        raise RuntimeError('Invalid complete marker '+r['tag_name'])
    if COUNTRY[c]['split'] and len(m.get('regions',[]))!=ADMIN[c][2]: raise RuntimeError('Wrong administrative subdivision count '+c)
    hosts={r['tag_name']:d.release_by_tag(r['tag_name'])}
    for item in m['files']:
        t=item['url'].split('/releases/download/',1)[1].split('/',1)[0]
        if item['url']!=d.url(t,item['filename']): raise RuntimeError('Invalid asset URL')
        if t not in hosts: hosts[t]=d.release_by_tag(t)
        if not public(hosts[t]): raise RuntimeError('Asset host not published '+t)
        d.verified_asset(hosts[t],item)
    for e in m.get('regions',[]):
        t=e['release_tag']; rr=hosts.get(t) or d.release_by_tag(t)
        if not public(rr): raise RuntimeError('Regional manifest unpublished '+t)
        raw=read_release_asset(t,'manifest.json')
        h=hashlib.sha256(raw).hexdigest()
        d.verified_asset(rr,{'filename':'manifest.json','bytes':len(raw),'sha256':h})
        rm=json.loads(raw)
        if h!=e['manifest_sha256'] or rm['graph_id']!=m['graph_id'] or rm['region']['id']!=e['id']: raise RuntimeError('Invalid child manifest '+t)
    for key in ('routing_index','validation','production_plan'): d.verified_asset(hosts[r['tag_name']],m[key])
    return m

def recover_recent_generation(c,done,rows):
    """Continue an existing checked draft after a workflow code update.

    Reuse the exact immutable plan, never move assets between generations.
    Only a recent unpublished generation of the next ordered country qualifies.
    Each worker still checks the exact file identities before reusing a result.
    """
    candidates=[]
    for r in rows:
        m=re.fullmatch(r'eu-'+c+r'-all-(\d+-\d+)',r.get('tag_name',''))
        if not m or not r.get('draft') or not r.get('created_at'): continue
        if not timedelta(0)<=d.now()-d.date(r['created_at'])<=timedelta(hours=36): continue
        gen=m.group(1)
        if not any(a.get('name')==PLAN_NAME and a.get('state')=='uploaded' for a in r.get('assets',[])): continue
        related=[x for x in rows if x.get('draft') and re.fullmatch(r'eu-'+c+r'(?:-all|-[a-z0-9-]+)-'+gen,x.get('tag_name',''))]
        progress=sum(any(a.get('name')=='map-search.json' and a.get('state')=='uploaded' for a in x.get('assets',[])) for x in related)
        graph=any(a.get('name')=='routing-index.json' and a.get('state')=='uploaded' for a in r.get('assets',[]))
        partial = any(a.get('state')=='uploaded' and re.fullmatch(r'routing-[0-9a-f]{64}\.tar\.zst',a.get('name','')) for a in r.get('assets',[]))
        if progress or graph or partial: candidates.append((progress+int(graph),r['created_at'],gen))
    for _,__,gen in sorted(candidates,reverse=True):
        try:
            raw=read_release_asset(marker(c,gen),PLAN_NAME)
            plan=check_plan_bytes(raw,hashlib.sha256(raw).hexdigest(),c,gen)
            if set(plan['nations'])!={c,*done}: continue
            if COUNTRY[c]['split'] and len(plan['regions'])!=ADMIN[c][2]: continue
            # Verify compatibility with all previously published national plans.
            for old in done:
                if old==c: continue
                prior=checked_json(done[old]['tag_name'],PLAN_NAME)
                if plan['nations'][old]!=prior['national'] or any(plan['graph_regions'].get(rid)!=cfg for rid,cfg in prior['regions'].items()):
                    raise RuntimeError('Previous national plan changed')
            print('Recovering checked incomplete generation',c,gen,flush=True)
            return raw
        except (RuntimeError,ValueError,KeyError) as err:
            print('Ignoring incompatible incomplete generation',gen,str(err),flush=True)
    return None

def prepare():
    rows=d.releases()
    if not any(public(r) and re.fullmatch(r'de-all-\d+-\d+',r['tag_name']) for r in rows):
        raise RuntimeError('Germany must be fully published before Europe production')
    done=completed(rows)
    # Keep every last-good generation. Prune only strictly older releases of
    # the same country after all replacement assets and manifests are verified.
    for cc,latest in done.items():
        older=[r for r in rows if public(r) and re.fullmatch('eu-'+cc+r'-all-\d+-\d+',r['tag_name']) and d.date(r['published_at'])<d.date(latest['published_at'])]
        if older and d.now()-d.date(latest['published_at'])>=timedelta(hours=24):
            verify_marker(latest,cc)
            for old in older:
                om=checked_json(old['tag_name'],'manifest.json')
                if om['region']['id']!=cc or om['version']!=old['tag_name']: raise RuntimeError('Old release identity mismatch')
                oldgen=om['generation']
                for e in om.get('regions',[]):
                    tag=e['release_tag']
                    if tag!=region_tag(cc,e['id'],oldgen) or not e['id'].startswith(cc+'-'): raise RuntimeError('Invalid old regional release')
                    if any(r['tag_name']==tag and public(r) for r in rows): d.run('gh','release','delete',tag,'--repo',d.REPO,'--yes','--cleanup-tag')
                d.run('gh','release','delete',old['tag_name'],'--repo',d.REPO,'--yes','--cleanup-tag')
    current_time=d.now()
    requested=requested_updates(done,rows,current_time)
    import shared_graph
    if graph_pending(current_time) and restored_plan() is None:
        output(due='false',country='',generation='',matrix='[]')
        print('Waiting for the shared road graph instead of downloading and calculating every country again.'); return
    graph=shared_graph.find(rows,current_time)
    if graph:
        # A country added later waits for the next shared calculation. It must never
        # trigger the old build, which downloads every earlier country again.
        uncovered=set(ORDER)-shared_graph.covered(graph)
        if uncovered: print('Waiting for the next shared calculation:',sorted(uncovered),flush=True)
        c=choose(done,current_time,requested,resumable(rows,current_time)-uncovered,active_preparations()|uncovered)
    else:
        c=choose(done,current_time,requested)
    # A retry keeps its own immutable country; the dynamic order must not change it.
    previous=restored_plan()
    if previous is not None:
        old=json.loads(previous)
        if not (old['country'] in done and done[old['country']]['tag_name']==marker(old['country'],old['generation'])):
            c=old['country']
    if c is None:
        output(due='false',country='',generation='',matrix='[]')
        print('No European country needs production right now.'); return
    gen=os.environ['GITHUB_RUN_ID']+'-1' # default for a fresh country generation
    restored=restored_plan()
    if restored is None and os.environ.get('GITHUB_RUN_ATTEMPT','1')=='1':
        restored=recover_recent_generation(c,done,rows)
    staged=None
    if restored is None and os.environ.get('GITHUB_RUN_ATTEMPT','1')=='1':
        # The independent draft has no routing plan until the strict queue adopts it.
        from staging import adopt
        staged=adopt(c,rows)
        if staged is not None: gen=staged['generation']
    if restored is not None:
        gen=json.loads(restored)['generation']
    if restored is not None:
        old_country=json.loads(restored)['country']
        if old_country in done and done[old_country]['tag_name']==marker(old_country,gen):
            verify_marker(done[old_country],old_country)
            output(due='false',country='',generation='',matrix='[]')
            print('This generation is already verified and published.'); return
        if old_country!=c: raise RuntimeError('Restored plan does not match the ordered queue')
    t=marker(c,gen)
    draft=[r for r in rows if r['tag_name']==t]
    if len(draft)>1: raise RuntimeError('Duplicate generation release '+t)
    raw=restored
    # Prefer the independent artifact, but compare any surviving release copy.
    if draft:
        r=d.release_by_tag(t)
        if not r['draft']: raise RuntimeError('Refusing to overwrite published generation '+t)
        if any(a['name']==PLAN_NAME and a.get('state')=='uploaded' for a in r['assets']):
            release_raw=read_release_asset(t,PLAN_NAME)
            if raw is not None and raw!=release_raw:
                raise RuntimeError('Release and workflow plan disagree')
            raw=release_raw
    if raw is None:
        # Never construct a replacement plan for surviving partial output.
        # A fresh queue generation can be started if both immutable copies are lost.
        related=[r for r in rows if re.fullmatch(r'eu-'+c+r'(?:-all|-[a-z0-9-]+)-'+gen,r['tag_name'])]
        if staged is None:
            if any(d.release_by_tag(r['tag_name'])['assets'] for r in related):
                raise RuntimeError('No verified plan remains for existing generation assets; refusing to mix generations')
            with tempfile.TemporaryDirectory() as td:
                index=Path(td)/'index.json'; d.download(INDEX,index)
                features=json.loads(index.read_text())['features']
            national,regions=country_regions(c,features)
        else:
            national,regions=staged['national'],staged['regions']
        graph_regions={}; nations={}
        for old in ORDER:
            if old==c:
                nations[c]=national; graph_regions.update(regions)
            elif old in done:
                verify_marker(done[old],old)
                prior=checked_json(done[old]['tag_name'],PLAN_NAME)
                nations[old]=prior['national']; graph_regions.update(prior['regions'])
        plan={'schema_version':1,'country':c,'generation':gen,'created_at':d.now().isoformat(),'national':national,'regions':regions,'nations':nations,'graph_regions':graph_regions}
        raw=(json.dumps(plan,ensure_ascii=False,indent=2)+'\n').encode('utf-8')
    digest=hashlib.sha256(raw).hexdigest()
    plan=check_plan_bytes(raw,digest,c,gen)
    stage_plan(raw)
    # Always re-establish required drafts on full retries, using the same plan.
    # A missing draft is not permission to change the generation or boundaries.
    create_draft(t,COUNTRY[c]['name']+' offline data '+gen)
    for rid,cfg in plan['regions'].items():
        if rid!=c: create_draft(region_tag(c,rid,gen),cfg['name']+' offline data '+gen)
    # The independent plan is staged even if creating/uploading a draft fails.
    # The artifact remains available to the next full retry.
    r=d.release_by_tag(t)
    if not any(a['name']==PLAN_NAME and a.get('state')=='uploaded' for a in r['assets']):
        d.upload(t,PLAN_DIR/PLAN_NAME)
    if read_release_asset(t,PLAN_NAME)!=raw:
        raise RuntimeError('Production plan release copy does not match staged plan')
    if plan['country']!=c or plan['generation']!=gen: raise RuntimeError('Plan mismatch')
    output(due='true',country=c,generation=gen,plan_sha256=digest,artifact='chargeplan-plan-'+os.environ['GITHUB_RUN_ID']+'-'+os.environ.get('GITHUB_RUN_ATTEMPT','1'),matrix=json.dumps(region_batches(plan['regions']),separators=(',',':')))
    print('Selected country:',c,'regions:',list(plan['regions']),'graph countries:',list(plan['nations']),flush=True)

def configure(c,gen):
    expected=os.environ.get('PLAN_SHA256')
    if expected is not None:
        # The verified prepare artifact is the worker's immutable source of truth.
        raw=(PLAN_DIR/PLAN_NAME).read_bytes()
        plan=check_plan_bytes(raw,expected,c,gen)
    else:
        # Backwards compatibility only for older workflow definitions.
        plan=checked_json(marker(c,gen),PLAN_NAME)
        if plan['country']!=c or plan['generation']!=gen: raise RuntimeError('Immutable build plan mismatch')
    d.GEN=gen
    d.REGIONS={**GERMAN_REGIONS,**plan['graph_regions']}
    d.STATES=sorted(plan['regions'])
    d.tag=lambda r: marker(c,gen) if r=='all' else region_tag(c,r,gen)
    d.source=lambda r: plan['graph_regions'][r]['source'] if r in plan['graph_regions'] else d.BASE+('denmark-latest.osm.pbf' if r=='dk' else 'germany/'+GERMAN_REGIONS[r]['slug']+'-latest.osm.pbf')
    return plan

def generic_search(path,city):
    if city: return ORIGINAL_SEARCH(path,city)
    db=sqlite3.connect(path)
    try:
        db.execute('CREATE VIRTUAL TABLE temp.tokens USING fts5vocab(main, search, row)')
        words=[r[0] for r in db.execute('SELECT term FROM tokens WHERE length(term)>=4 ORDER BY doc DESC LIMIT 100')]
        for w in words:
            if w.isalpha():
                try: return ORIGINAL_SEARCH(path,w)
                except RuntimeError as err:
                    if not str(err).startswith(('Missing city','Missing fuzzy')): raise
        raise RuntimeError('No verified regional exact/fuzzy search token')
    finally: db.close()

def maps(c,gen,rid):
    plan=configure(c,gen)
    if rid not in plan['regions']: raise RuntimeError('Unknown region')
    t=d.tag(rid); r=d.release_by_tag(t)
    if any(a['name']=='map-search.json' for a in r['assets']):
        try:
            m=checked_json(t,'map-search.json')
            if m['region']!=rid or m['generation']!=gen or {f['role'] for f in m['files']}!={'map','search'}: raise RuntimeError('Wrong component')
            for f in m['files']: d.verified_asset(r,f)
            print('Reusing verified map/search '+rid); return
        except RuntimeError:
            if not r['draft']: raise
    d.search_check=generic_search
    d.compressed=transport.package_component
    cfg=plan['regions'][rid]
    if cfg.get('extract'):
        original_download=d.download; original_write=d.write; provenance={}
        def extract_download(u,p):
            if u!=cfg['source'] or p.name!=rid+'.osm.pbf': return original_download(u,p)
            parent=p.with_name('parent.osm.pbf'); original_download(u,parent)
            stamp=d.snapshot(parent); provenance.update(parent_sha256=d.sha(parent),parent_url=u,replication_timestamp=stamp,boundary_attribution=cfg['boundary_attribution'])
            poly=p.with_name('extract.geojson'); original_write(poly,{'type':'Feature','properties':{},'geometry':cfg['geometry']})
            d.run('osmium','extract','--polygon',poly,'--strategy=smart','-S','types=multipolygon','--output-header=osmosis_replication_timestamp='+stamp,'-o',p,parent)
            if not p.exists() or p.stat().st_size==0 or d.snapshot(p)!=stamp: raise RuntimeError('Regional extraction timestamp/coverage invalid '+rid)
            parent.unlink(); poly.unlink()
        def write_component(path,obj):
            if path.name=='map-search.json': obj['source'].update(provenance)
            original_write(path,obj)
        d.download=extract_download; d.write=write_component
    d.build_state(rid)

# Urban centre coordinates can lie on pedestrian areas, service roads or
# isolated edges. Keep the requested points and all original tests; try bounded
# correlation alternatives only for routing/location failures. The decoded
# route geometry must actually reach the requested points within the limit.
# Do not change routing access restrictions or skip a failed test.
ROUTE_CORRELATION = (
    ({}, 1500),
    ({'radius':200,'search_cutoff':500,'minimum_reachability':50}, 500),
    ({'radius':500,'search_cutoff':1000,'minimum_reachability':100}, 1000),
    ({'radius':1000,'search_cutoff':1500,'minimum_reachability':200,
      'search_filter':{'min_road_class':'residential'}}, 1500),
)
AT_LOCAL_TESTS = [
    ('Linz–Wien (reverse)',[(48.3069,14.2858),(48.2082,16.3738)]),
    ('Salzburg–Linz',[(47.8095,13.045),(48.3069,14.2858)]),
]
AT_CROSS_TESTS = [
    ('München–Salzburg',[(48.1374,11.5755),(47.8095,13.045)]),
    ('Agedrup–Wien',[(55.4308,10.4731),(48.2082,16.3738)]),
]

def route_location_failure(err):
    msg=str(err).lower()
    return type(err).__name__=='ValhallaError' and (
        'no path could be found' in msg or 'no suitable edges' in msg or
        'no edges found' in msg or 'failed to correlate' in msg)

def route_shape_ends(encoded):
    # Valhalla native JSON leg shapes use encoded polyline precision 6.
    i=0; lat=lon=0; first=last=None; count=0
    def read_delta():
        nonlocal i
        value=shift=0
        while True:
            if i>=len(encoded) or shift>35:
                raise RuntimeError('Malformed Valhalla route shape')
            n=ord(encoded[i])-63; i+=1
            if not 0<=n<=63: raise RuntimeError('Invalid Valhalla route shape')
            value|=(n&31)<<shift
            if n<32: return ~(value>>1) if value&1 else value>>1
            shift+=5
    while i<len(encoded):
        lat+=read_delta(); lon+=read_delta()
        last=(lat/1e6,lon/1e6)
        if not (-90<=last[0]<=90 and -180<=last[1]<=180):
            raise RuntimeError('Valhalla route shape outside coordinate bounds')
        if first is None: first=last
        count+=1
    if count<2: raise RuntimeError('Missing Valhalla route geometry')
    return first,last

def named_route_test(tiles,tests):
    from valhalla import Actor,get_config
    config=get_config(tile_dir=str(tiles.resolve()),tile_extract='')
    config['mjolnir'].update(tile_url='',max_cache_size=250000000)
    actor=Actor(config); results=[]
    for name,points in tests:
        print('ROUTE TEST',name,json.dumps(points),flush=True)
        straight=sum(d.distance(a,b) for a,b in zip(points,points[1:]))
        failures=[]
        for options,snap_limit in ROUTE_CORRELATION:
            request={'locations':[{'lat':lat,'lon':lon,'type':'break',**options}
                                  for lat,lon in points],
                     'costing':'auto','language':'da-DK','units':'kilometers'}
            try:
                reply=actor.route(request)
            except Exception as err:
                if not route_location_failure(err): raise
                failures.append({'options':options,'error':str(err)})
                print('ROUTE CORRELATION FAILED',name,json.dumps(failures[-1]),flush=True)
                # Recreate the actor after an exception to avoid residual request state.
                del actor
                actor=Actor(config)
                continue
            if isinstance(reply,str): reply=json.loads(reply)
            trip=reply['trip']; km=trip['summary']['length']; legs=trip['legs']
            if not max(.1,straight*.8)<=km<=straight*3+30 or len(legs)!=len(points)-1 or any(not leg.get('maneuvers') for leg in legs):
                raise RuntimeError('Invalid route '+name+': '+str(km))
            offsets=[]
            for leg,a,b in zip(legs,points,points[1:]):
                start,end=route_shape_ends(leg['shape'])
                offsets.extend([round(d.distance(a,start)*1000,3),round(d.distance(b,end)*1000,3)])
            if max(offsets)>snap_limit:
                failures.append({'options':options,'error':'route endpoints outside limit','offsets_m':offsets,'limit_m':snap_limit})
                print('ROUTE CORRELATION FAILED',name,json.dumps(failures[-1]),flush=True)
                continue
            result={'name':name,'points':points,'distance_km':km,'legs':len(legs),
                    'maneuvers':sum(len(l['maneuvers']) for l in legs),
                    'correlation':{'options':options,'offsets_m':offsets,'limit_m':snap_limit,
                                   'failed_attempts':failures}}
            results.append(result); print('ROUTE PASS',json.dumps(result),flush=True)
            break
        else:
            # Preserve a bounded offline endpoint diagnostic for the next incident.
            try:
                diagnostic=actor.locate({'locations':[{'lat':lat,'lon':lon,'radius':1000,
                                'search_cutoff':1500,'minimum_reachability':100} for lat,lon in points],
                                'costing':'auto','verbose':False})
                print('ROUTE LOCATE',name,json.dumps(diagnostic,default=str)[:12000],flush=True)
            except Exception as err:
                print('ROUTE LOCATE FAILED',name,str(err),flush=True)
            raise RuntimeError('Required route failed: '+name+' '+json.dumps(failures,ensure_ascii=False))
    return results

def sample_route(tiles,poly,label):
    # Deterministic interior samples; fail rather than advertise an untested region.
    from shapely.geometry import Point
    from valhalla import Actor,get_config
    cfg=get_config(tile_dir=str(tiles.resolve()),tile_extract=''); cfg['mjolnir']['tile_url']=''; cfg['mjolnir']['max_cache_size']=250000000
    actor=Actor(cfg)
    x0,y0,x1,y1=poly.bounds
    points=[(poly.representative_point().y,poly.representative_point().x)]
    for i in range(1,10):
        for j in range(1,10):
            x=x0+(x1-x0)*i/10; y=y0+(y1-y0)*j/10
            if poly.contains(Point(x,y)): points.append((y,x))
    for a in points[:24]:
        for b in sorted(points,key=lambda b:abs(d.distance(a,b)-30))[:4]:
            straight=d.distance(a,b)
            if not .8<straight<120: continue
            try:
                reply=actor.route({'locations':[{'lat':lat,'lon':lon,'type':'break','radius':5000,'search_cutoff':8000} for lat,lon in (a,b)],'costing':'auto','units':'kilometers'})
                if isinstance(reply,str): reply=json.loads(reply)
                trip=reply['trip']; km=trip['summary']['length']
                if straight*.6<=km<=straight*3+30 and len(trip['legs'])==1 and trip['legs'][0].get('maneuvers'):
                    return [{'name':label,'distance_km':km,'points':[a,b],'legs':1,'maneuvers':len(trip['legs'][0]['maneuvers'])}]
            except (RuntimeError, ValueError, KeyError): pass
    raise RuntimeError('No validated local route in '+label)

def check_graph(idx,report,plan):
    """Every region of this country must be covered and route-tested."""
    regions=set(plan['regions'])
    expected=regions if idx.get('shared_graph') else set(d.REGIONS)
    tested=set(report['single_region'])
    if (report['graph_id']!=idx['graph_id'] or not expected<=set(idx['regions']) or not expected<=tested
            or (not idx.get('shared_graph') and (set(idx['regions'])!=expected or tested!=expected))):
        raise RuntimeError('Incomplete routing validation')

def verify_parts(parts):
    hosts={}
    for p in parts:
        t=p['url'].split('/releases/download/',1)[1].split('/',1)[0]
        if p['url']!=d.url(t,p['filename']): raise RuntimeError('Invalid routing part URL')
        if t not in hosts: hosts[t]=d.release_by_tag(t)
        d.verified_asset(hosts[t],p)

def routing(c,gen):
    from shapely.geometry import shape
    from valhalla import get_config
    plan=configure(c,gen); t=d.tag('all'); rel=d.release_by_tag(t)
    if any(a['name']=='routing-index.json' for a in rel['assets']):
        try:
            idx=checked_json(t,'routing-index.json'); report=checked_json(t,'validation.json')
            check_graph(idx,report,plan)
            verify_parts(idx['parts'])
            print('Reusing verified routing graph'); return
        except RuntimeError:
            if not rel['draft']: raise
    import shared_graph
    if shared_graph.adopt(plan,c,gen): return
    # No usable shared graph: keep the original, independent cumulative build.
    d.clean_dirs(); sources=[]; paths=[]
    backup=Store() if os.environ.get('GITHUB_ACTIONS')=='true' and os.environ.get('GH_TOKEN') else None
    urls={'de':d.BASE+'germany-latest.osm.pbf','dk':d.BASE+'denmark-latest.osm.pbf',**{k:v['source'] for k,v in plan['nations'].items()}}
    for nation in plan['nations'].values(): urls.update(nation.get('additional_sources',{}))
    for k,u in urls.items():
        p=d.WORK/(k+'.osm.pbf'); mode=source_checkpoint.acquire(valid_source(u),p,backup); paths.append(p)
        sources.append({'region':k,'url':u,'snapshot':d.snapshot(p),'sha256':d.sha(p),'source_mode':mode})
    if len({s['snapshot'] for s in sources})!=1 and any(s['source_mode']!='full' for s in sources):
        print('Incremental snapshot mismatch; retrying with verified full extracts',flush=True)
        for s,p in zip(sources,paths):
            if s['source_mode']=='full': continue
            p.unlink()
            geofabrik.download(valid_source(s['url']),p)
            s.update(snapshot=d.snapshot(p),sha256=d.sha(p),source_mode='full')
    if len({s['snapshot'] for s in sources})!=1: raise RuntimeError('Mixed OSM snapshots; retry with synchronized extracts')
    merged=d.WORK/'europe.osm.pbf'; d.run('osmium','merge',*paths,'-o',merged)
    info=json.loads(subprocess.check_output(['osmium','fileinfo','-e','-j',str(merged)],text=True))['data']
    if info['objects_ordered'] is not True or info.get('multiple_versions') is not False: raise RuntimeError('Merged graph input not ordered/unique')
    merged_sha=d.sha(merged)
    for p in paths: p.unlink()
    source_checkpoint.trim_for_graph(d.WORK)
    tiles=d.WORK/'tiles'; tiles.mkdir()
    cfg=get_config(tile_dir=str(tiles.resolve()),tile_extract=''); cfg['mjolnir'].update({'admin':str((d.WORK/'admins.sqlite').resolve()),'concurrency':2,'max_cache_size':500000000,'tile_url':''})
    conf=d.WORK/'valhalla.json'; d.write(conf,cfg)
    d.run(sys.executable,'-m','valhalla','valhalla_build_admins','-c',conf,merged)
    d.run(sys.executable,'-m','valhalla','valhalla_build_tiles','-c',conf,merged); merged.unlink()
    polys={k:d.get_polygon(k) for k in GERMAN_REGIONS}
    polys.update({k:shape(v['geometry']).buffer(0) for k,v in plan['graph_regions'].items()})
    groups,hashes,membership,graph=d.assign_tiles(tiles,polys)
    tests=GERMAN_TESTS+[(('Wien–Linz' if k=='at' else v['name']),v['route']) for k,v in plan['nations'].items()]+[(name,pts) for a,b,name,pts in CROSS if a in urls and b in urls]
    if 'at' in urls: tests+=AT_LOCAL_TESTS+AT_CROSS_TESTS
    report={'graph_id':graph,'combined':named_route_test(tiles,tests),'single_region':{}}
    for rid,cfg in d.REGIONS.items():
        local=d.WORK/'test-region'; local.mkdir()
        for members,files in groups.items():
            if rid not in members: continue
            for p in files:
                dest=local/p.relative_to(tiles); dest.parent.mkdir(parents=True,exist_ok=True); os.link(p,dest)
        if cfg.get('route'):
            local_tests=[(('Wien–Linz' if rid=='at' else cfg['name']),cfg['route'])]
            if rid=='at': local_tests+=AT_LOCAL_TESTS
            report['single_region'][rid]=named_route_test(local,local_tests)
        else:
            report['single_region'][rid]=sample_route(local,shape(cfg['admin_geometry']).buffer(0) if cfg.get('admin_geometry') else polys[rid],cfg['name'])
        shutil.rmtree(local)
    folder=d.DIST/'publish'; folder.mkdir()
    index=transport.create_chunks(tiles,groups,hashes,membership,graph,folder,t)
    index.update(source={'sources':sources,'snapshot':sources[0]['snapshot'],'graph_input_sha256':merged_sha},validation=report)
    d.write(folder/'routing-index.json',index); d.write(folder/'validation.json',report)
    d.upload(t,folder/'routing-index.json',folder/'validation.json')

def upload_manifest(t,folder,m):
    folder.mkdir(parents=True,exist_ok=True); p=folder/'manifest.json'; d.write(p,m)
    r=d.release_by_tag(t)
    if r['draft']: d.upload(t,p,ROOT/'NOTICE.md')
    d.verified_asset(d.release_by_tag(t),d.asset_record(p,t,'manifest','json'))
    return {'id':m['region']['id'],'name':m['region']['name'],'release_tag':t,'manifest_url':d.url(t,'manifest.json'),'manifest_sha256':d.sha(p),'download_bytes':m['download_bytes'],'installed_bytes':m['installed_bytes']}

def publish(c,gen):
    plan=configure(c,gen); t=d.tag('all'); r=d.release_by_tag(t)
    if COUNTRY[c]['split'] and len(plan['regions'])!=ADMIN[c][2]: raise RuntimeError('Wrong administrative region count')
    idx=checked_json(t,'routing-index.json'); report=checked_json(t,'validation.json')
    check_graph(idx,report,plan)
    parts={p['filename']:p for p in idx['parts']}
    verify_parts(parts.values())
    d.DIST.mkdir(exist_ok=True)
    assets={}
    for n in ('routing-index.json','validation.json','production-plan.json'):
        p=d.DIST/n; p.write_bytes(read_release_asset(t,n))
        a=d.asset_record(p,t,'metadata','json'); d.verified_asset(r,a); assets[n]=a
    allfiles={}; entries=[]
    def base(rid,cfg,tag,files):
        return {'schema_version':3,'region':{'id':rid,'name':cfg['name'],'country_code':c.upper(),'bounds':cfg['bounds']},'version':tag,'generation':gen,'graph_id':idx['graph_id'],'built_at':plan['created_at'],'routing_source':idx['source'],'routing_coverage':{'compatible_regions':sorted(idx['regions']),'graph':'coordinated-shared-chunks','aggregate_manifest':d.url(t,'manifest.json'),'index':assets['routing-index.json']},'files':files,'download_bytes':sum(f['bytes'] for f in files),'installed_bytes':sum(f['installed_bytes'] for f in files),'attribution':d.ATTRIBUTION,'boundary_attribution':cfg.get('boundary_attribution')}
    for rid,cfg in sorted(plan['regions'].items()):
        rt=d.tag(rid); rr=d.release_by_tag(rt); meta=checked_json(rt,'map-search.json')
        if meta['region']!=rid or meta['generation']!=gen or {f['role'] for f in meta['files']}!={'map','search'}: raise RuntimeError('Invalid map/search '+rid)
        for f in meta['files']: d.verified_asset(rr,f)
        route=[parts[n] for n in idx['regions'][rid]]
        if not route or any(rid not in f['regions'] or f['graph_id']!=idx['graph_id'] for f in route): raise RuntimeError('Missing compatible route '+rid)
        files=meta['files']+route
        for f in files: allfiles[f['url']]=f
        if rid!=c:
            m=base(rid,cfg,rt,files); m.update(source=meta['source'],feature_counts=meta['feature_counts'],validation=report['single_region'][rid]); entries.append(upload_manifest(rt,d.DIST/rid,m))
    files=list(allfiles.values()); m=base(c,plan['national'],t,files)
    m.update(package_type='aggregate',regions=entries,source=idx['source'],routing_index=assets['routing-index.json'],validation=assets['validation.json'],production_plan=assets['production-plan.json'],download_plan='Deduplicate by immutable URL and SHA-256. Install routing only from one compatible graph ID.')
    upload_manifest(t,d.DIST/'aggregate',m)
    for e in entries:
        if d.release_by_tag(e['release_tag'])['draft']: d.run('gh','release','edit',e['release_tag'],'--repo',d.REPO,'--target','main','--draft=false','--latest=false')
    if d.release_by_tag(t)['draft']: d.run('gh','release','edit',t,'--repo',d.REPO,'--target','main','--draft=false','--latest=false')
    checked_json(t,'manifest.json')
    print('COMPLETE',c,gen,m['download_bytes'],m['installed_bytes'],flush=True)

def preflight():
    with tempfile.TemporaryDirectory() as td:
        p=Path(td)/'index.json'; d.download(INDEX,p); features=json.loads(p.read_text())['features']
    failures=[]
    for c in ORDER:
        try:
            national,regions=country_regions(c,features)
            expected=ADMIN[c][2] if c in ADMIN else 1
            if len(regions)!=expected: raise RuntimeError('Incorrect region count')
            print('PREFLIGHT OK',c,len(regions),national['source'],flush=True)
        except Exception as err:
            failures.append(c+': '+str(err)); print('PREFLIGHT FAILED',failures[-1],flush=True)
    if failures: raise RuntimeError('Regional registry checks failed: '+'; '.join(failures))

if __name__=='__main__':
    p=argparse.ArgumentParser(); p.add_argument('mode',choices=['prepare','map','map-batch','routing','publish','preflight']); p.add_argument('country',nargs='?'); p.add_argument('generation',nargs='?'); p.add_argument('region',nargs='?'); a=p.parse_args()
    if a.mode=='prepare': prepare()
    elif a.mode=='preflight': preflight()
    else:
        if a.country not in COUNTRY or not re.fullmatch(r'\d+-\d+',a.generation or ''): raise RuntimeError('Invalid production identity')
        if a.mode=='map': maps(a.country,a.generation,a.region)
        elif a.mode=='map-batch': map_batch(a.country,a.generation,json.loads(a.region))
        elif a.mode=='routing': routing(a.country,a.generation)
        else: publish(a.country,a.generation)



