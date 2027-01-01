import hashlib, json, os, tempfile
from pathlib import Path
from unittest.mock import patch
import build as b
import staging as s
c='se'; gen='432-1'; tag=b.marker(c,gen)
cfg=dict(id=c,source='https://download.geofabrik.de/europe/sweden-latest.osm.pbf',name='Sverige')
plan=dict(schema_version=1,country=c,generation=gen,created_at=b.d.now().isoformat(),
          national=cfg,regions={c:cfg},nations={c:cfg},graph_regions={c:cfg})
raw=(json.dumps(plan)+'\n').encode()
ready=dict(country=c,generation=gen,sha256=hashlib.sha256(raw).hexdigest())
row=dict(tag_name=tag,draft=True,created_at=b.d.now().isoformat(),assets=[
    dict(name=s.STAGE_PLAN,state='uploaded'),dict(name=s.READY,state='uploaded')])
files=[dict(role=r,filename=r,bytes=100,sha256='a'*64,url=b.d.url(tag,r)) for r in ('map','search')]
meta=dict(region=c,generation=gen,source=dict(url=cfg['source']),files=files)
def checks(t,n):
    assert t==tag
    return ready if n==s.READY else meta
with patch.object(b,'read_release_asset',return_value=raw),patch.object(b,'checked_json',side_effect=checks),patch.object(b.d,'release_by_tag',return_value=row),patch.object(b.d,'verified_asset') as verified:
    assert s.adopt(c,[row])==plan
    assert verified.call_count==2
    assert s.adopt(c,[dict(row,draft=False)]) is None
    assert s.adopt(c,[dict(row,assets=row['assets'][:1])]) is None
    assert s.adopt('fi',[row]) is None
    assert s.adopt(c,[dict(row,assets=row['assets']+[dict(name=b.PLAN_NAME,state='uploaded')])]) is None
    ready['sha256']='b'*64
    assert s.adopt(c,[row]) is None
    ready['sha256']=hashlib.sha256(raw).hexdigest()
    files[0]['url']='https://example.com/unsafe'
    assert s.adopt(c,[row]) is None
    files[0]['url']=b.d.url(tag,'map')
    with patch.object(b.d,'verified_asset',side_effect=RuntimeError('mismatch')):
        assert s.adopt(c,[row]) is None
# The normal producer still chooses only the next ordered country.
assert b.choose({},b.d.now())=='at'
# Test adoption creates a distinct immutable *production* plan while leaving the
# staging plan and generation unchanged.
at=dict(tag_name='eu-at-all-1-1',published_at=b.d.now().isoformat(),draft=False,prerelease=False)
it=dict(at,tag_name='eu-it-all-2-1')
no=dict(at,tag_name='eu-no-all-3-1')
de=dict(at,tag_name='de-all-4-1')
prev={r['tag_name']:dict(national={'id':k},regions={k:{'id':k}}) for k,r in zip(('at','it','no'),(at,it,no))}
with tempfile.TemporaryDirectory() as td:
    td=Path(td); uploaded={}
    def read(t,n):
        return uploaded[n]
    def upload(t,*paths):
        assert t==tag
        for p in paths: uploaded[p.name]=p.read_bytes()
    with patch.object(b,'PLAN_DIR',td/'plan'),patch.object(b,'RESTORED_DIR',td/'restored'),patch.object(b.d,'releases',return_value=[de,at,it,no,row]),patch.object(b,'recover_recent_generation',return_value=None),patch.object(b,'graph_pending',return_value=False),patch.object(s,'adopt',return_value=plan),patch.object(b,'verify_marker'),patch.object(b,'checked_json',side_effect=lambda t,n:prev[t]),patch.object(b,'create_draft'),patch.object(b.d,'release_by_tag',return_value=row),patch.object(b.d,'upload',side_effect=upload),patch.object(b,'read_release_asset',side_effect=read),patch.dict(os.environ,{'GITHUB_RUN_ID':'987','GITHUB_RUN_ATTEMPT':'1','GITHUB_OUTPUT':str(td/'outputs')}):
        b.prepare()
        actual=json.loads(uploaded[b.PLAN_NAME])
        assert actual['generation']==gen and actual['country']==c
        assert set(actual['nations'])=={'at','it','no','se'}
        assert actual['regions']==plan['regions']
        assert 'generation='+gen in (td/'outputs').read_text()
print('PASS: independently verified prepared assets, reject incomplete/tampered/other-country preparation, ordered adoption')
