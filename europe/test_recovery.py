import datetime as dt, hashlib, json, os, sys, tempfile
from pathlib import Path
from unittest.mock import patch
sys.path.insert(0, str(Path.cwd()/'europe'))
import build as b
c='at'; gen='42-1'; tag=b.marker(c,gen)
region={'id':c,'name':'Austria','source':'https://download.geofabrik.de/europe/austria-latest.osm.pbf'}
plan={'schema_version':1,'country':c,'generation':gen,'created_at':'2026-12-30T00:00:00Z','national':region,'regions':{c:region},'nations':{c:region},'graph_regions':{c:region}}
raw=(json.dumps(plan,ensure_ascii=False,indent=2)+'\n').encode(); digest=hashlib.sha256(raw).hexdigest()
assert b.check_plan_bytes(raw,digest,c,gen)==plan
for data,checksum,cc,gg in [(raw+b'x',digest,c,gen),(raw,digest,'it',gen),(raw,digest,c,'99-1')]:
    try:b.check_plan_bytes(data,checksum,cc,gg)
    except RuntimeError:pass
    else:raise AssertionError('Corrupt/incorrect plan accepted')
asset={'id':123,'name':b.PLAN_NAME,'state':'uploaded','size':len(raw),'digest':'sha256:'+digest}
release={'tag_name':tag,'id':12,'draft':True,'assets':[asset]}
with patch.object(b.d,'release_by_tag',return_value=release), patch.object(b.subprocess,'check_output',return_value=raw) as cmd:
    assert b.read_release_asset(tag,b.PLAN_NAME)==raw
    assert cmd.call_args.args[0]==['gh','api',f'repos/{b.d.REPO}/releases/assets/123','-H','Accept: application/octet-stream']
with patch.object(b.d,'release_by_tag',return_value=release), patch.object(b.subprocess,'check_output',return_value=b'wrong'),patch.object(b.time,'sleep'):
    try:b.read_release_asset(tag,b.PLAN_NAME)
    except RuntimeError:pass
    else:raise AssertionError('Unverified asset accepted')
with tempfile.TemporaryDirectory() as td:
    td=Path(td); saved=td/'restored'/'chargeplan-plan-42-1'; saved.mkdir(parents=True)
    (saved/b.PLAN_NAME).write_bytes(raw); (saved/'plan.sha256').write_text(digest+'\n')
    fake_releases=[{'tag_name':'de-all-1-1','draft':False,'prerelease':False,'published_at':'2026-12-29T00:00:00Z'}]
    draft={'tag_name':tag,'draft':True,'prerelease':False,'published_at':None,'assets':[]}
    def create(t,title):
        assert t==tag; fake_releases.append(draft)
    def upload(t,*paths):
        assert t==tag and paths[0].read_bytes()==raw; draft['assets']=[asset]
    def bytag(t):return next(r for r in fake_releases if r['tag_name']==t)
    out=td/'outputs'
    with patch.object(b,'PLAN_DIR',td/'stage'),patch.object(b,'RESTORED_DIR',td/'restored'),patch.object(b.d,'releases',lambda:fake_releases.copy()),patch.object(b,'create_draft',create),patch.object(b.d,'release_by_tag',bytag),patch.object(b.d,'upload',upload),patch.object(b,'read_release_asset',lambda *a:raw),patch.dict(os.environ,{'GITHUB_RUN_ID':'42','GITHUB_RUN_ATTEMPT':'2','GITHUB_OUTPUT':str(out)}):
        assert b.restored_plan(gen)==raw
        b.prepare()
        assert (b.PLAN_DIR/b.PLAN_NAME).read_bytes()==raw
        assert 'plan_sha256='+digest in out.read_text() and 'artifact=chargeplan-plan-42-2' in out.read_text()
        assert tag==fake_releases[-1]['tag_name']
        with patch.dict(os.environ,{'PLAN_SHA256':digest}),patch.object(b,'checked_json',side_effect=AssertionError('worker must not read plan from release')):
            assert b.configure(c,gen)==plan
        other=td/'restored'/'chargeplan-plan-42-2'; other.mkdir()
        different=raw.replace(b'Austria',b'Oesterreich');(other/b.PLAN_NAME).write_bytes(different);(other/'plan.sha256').write_text(hashlib.sha256(different).hexdigest())
        try:b.restored_plan(gen)
        except RuntimeError:pass
        else:raise AssertionError('Conflicting retry plans accepted')
print('PASS: artifact recovery, missing draft recreation, immutable worker plan, asset-ID read, bad checksum, conflicting plans')

# Every region appears exactly once, batches stay bounded and share one source.
regions={f'it-{i:02}':{'source':'https://download.geofabrik.de/europe/italy-latest.osm.pbf','extract':True} for i in range(20)}
groups=b.region_batches(regions)
assert len(groups)==7
assert sorted(r for g in groups for r in g['regions'])==sorted(regions)
assert all(1<=len(g['regions'])<=3 for g in groups)
with tempfile.TemporaryDirectory() as td:
    root=Path(td); folder=root/'shared'; first=root/'one'; second=root/'two'; third=root/'three'
    def verified_download(url,path): path.write_bytes(b'checked source bytes')
    with patch.object(b.geofabrik,'download',side_effect=verified_download) as fetch:
        url=regions['it-00']['source']
        b.shared_parent(url,first,folder)
        b.shared_parent(url,second,folder)
        assert fetch.call_count==1 and first.read_bytes()==second.read_bytes()
        first.unlink(); second.unlink()
        next(folder.glob('*.pbf')).write_bytes(b'corrupt')
        b.shared_parent(url,third,folder)
        assert fetch.call_count==2 and third.read_bytes()==b'checked source bytes'
print('PASS: bounded 20-region batches, verified parent reuse and corruption recovery')

# New workflow versions continue a verified recent generation, not another
# fresh release. The exact plan bytes remain the identity of every asset.
now=b.d.now().isoformat()
candidate={'tag_name':tag,'draft':True,'created_at':now,'assets':[{'name':b.PLAN_NAME,'state':'uploaded'},{'name':'map-search.json','state':'uploaded'}]}
with patch.object(b,'read_release_asset',return_value=raw):
    assert b.recover_recent_generation(c,{},[candidate])==raw
    assert b.recover_recent_generation(c,{},[dict(candidate,draft=False)]) is None
    assert b.recover_recent_generation(c,{},[dict(candidate,created_at='2020-01-01T00:00:00Z')]) is None
print('PASS: verified recent draft recovery across workflow versions')
# Exercise the new storage and transport path before preparing production.
import shutil, unittest
from test_baseline_store import BaselineTest
suite=unittest.defaultTestLoader.loadTestsFromTestCase(BaselineTest)
if shutil.which('zstd'):
    from test_transport import TransportTest
    suite.addTests(unittest.defaultTestLoader.loadTestsFromTestCase(TransportTest))
if not unittest.TextTestRunner(verbosity=2).run(suite).wasSuccessful():
    raise SystemExit(1)
