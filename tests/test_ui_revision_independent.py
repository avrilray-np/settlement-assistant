"""Independent API acceptance; isolated temporary databases only."""
import copy, sqlite3
from pathlib import Path
import pytest
from fastapi.testclient import TestClient
from app.main import create_app
ROOT=Path('/Users/avril/Documents/Codex/settlement-assistant')
H={'X-Local-Client':'settlement'}
@pytest.fixture
def c(tmp_path):
    with TestClient(create_app(tmp_path/'db')) as c: yield c

def new(c,ch='CH001',month='2026-08'):
    r=c.post('/api/tasks',headers=H,json=dict(channel_id=ch,month=month));assert r.status_code==200;return r.json()
def upload(c,t):
    files={k:(n,(ROOT/'样例数据'/'CH001'/n).read_bytes()) for k,n in [('internal','内部交易.csv'),('settlement','渠道结算.csv'),('contract','合同.pdf')]}
    r=c.post('/api/tasks/'+t['task_id']+'/inputs',headers=H,files=files);assert r.status_code==200;return r.json()['task'],files

def body(t):return dict(input_version=t['versions'][-1]['input_version'],terms=copy.deepcopy(t['versions'][-1]['contract']['terms']))

def test_filters_edit_and_permanent_delete(c):
    a=new(c);b=new(c,'CH003');d=new(c,'CH001','2026-07');p='/api/tasks/'+b['task_id']
    assert len(c.get('/api/tasks').json())==3
    assert len(c.get('/api/tasks?channel_id=CH001').json())==2
    assert len(c.get('/api/tasks?channel_id=CH001&month=2026-08').json())==1
    r=c.patch(p,headers=H,json=dict(channel_id=' CH002 ',month='2026-09'));assert r.status_code==200
    assert r.json()['channel_id']=='CH002' and r.json()['period_end']=='2026-09-30'
    assert c.delete(p,headers=H).status_code==200
    assert {x['task_id'] for x in c.get('/api/tasks').json()}=={a['task_id'],d['task_id']}
    assert c.get(p).status_code==400
    assert c.post(p+'/restore',headers=H,json={}).status_code==404
    with sqlite3.connect(c.app.state.db) as db:
        assert db.execute('SELECT count(*) FROM tasks WHERE id=?',(b['task_id'],)).fetchone()[0]==0

@pytest.mark.parametrize('month',['2026-13','bad','2026-2'])
def test_invalid_edit_atomic(c,month):
    t=new(c);p='/api/tasks/'+t['task_id'];r=c.patch(p,headers=H,json=dict(channel_id='CH002',month=month));assert r.status_code in [400,422];assert c.get(p).json()==t

def test_uploaded_edit_blocked_and_deleted_all_operations(c):
    t,f=upload(c,new(c));other,unused=upload(c,new(c));p='/api/tasks/'+t['task_id'];data=body(t)
    assert c.patch(p,headers=H,json=dict(channel_id='CH002',month='2026-09')).status_code==400
    t=c.post(p+'/confirm',headers=H,json=data).json();t=c.post(p+'/runs',headers=H,json={'input_version':1}).json()
    fid=t['versions'][0]['files']['contract']['file_id'];raw=c.get('/api/files/'+fid).content
    assert c.delete(p,headers=H).status_code==200
    responses=[c.get(p),c.get(p+'/export'),c.get('/api/files/'+fid),c.patch(p,headers=H,json=dict(channel_id='CH002',month='2026-09')),c.post(p+'/inputs',headers=H,files=f),c.post(p+'/confirm',headers=H,json=data),c.post(p+'/match-contract',headers=H,json=data),c.post(p+'/runs',headers=H,json={'input_version':1}),c.delete(p,headers=H)]
    assert all(r.status_code==400 for r in responses)
    assert c.post(p+'/restore',headers=H,json={}).status_code==404
    assert c.get('/api/tasks/'+other['task_id']).json()==other
    for file in other['versions'][0]['files'].values():assert c.get('/api/files/'+file['file_id']).status_code==200
    with sqlite3.connect(c.app.state.db) as db:
        assert db.execute('SELECT count(*) FROM tasks WHERE id=?',(t['task_id'],)).fetchone()[0]==0
        assert db.execute('SELECT count(*) FROM files WHERE task_id=?',(t['task_id'],)).fetchone()[0]==0
        assert db.execute('SELECT count(*) FROM files WHERE task_id=?',(other['task_id'],)).fetchone()[0]==3

def test_auto_evidence_and_idempotence(c):
    t,_=upload(c,new(c));p='/api/tasks/'+t['task_id'];data=body(t)
    r=c.post(p+'/match-contract',headers=H,json=data);assert r.status_code==200 and r.json()['unmatched']==[]
    assert r.json()['evidence']==t['versions'][0]['contract']['evidence']
    confirmed=c.post(p+'/confirm',headers=H,json=data);assert confirmed.status_code==200
    assert confirmed.json()['versions'][0]['contract']['confirmed_evidence']==r.json()['evidence']
    assert c.post(p+'/confirm',headers=H,json=data).json()==confirmed.json()

@pytest.mark.parametrize('field,value',[('commission_rate','0.12'),('commission_rate','NaN'),('commission_rate','Infinity'),('commission_rate','garbage'),('contract_id','fake'),('channel_id','CH002'),('currency','USD'),('effective_from','2026-09-01'),('commission_base','GROSS'),('settlement_cycle','WEEK')])
def test_unbacked_values_never_confirm(c,field,value):
    t,_=upload(c,new(c));p='/api/tasks/'+t['task_id'];data=body(t);data['terms'][field]=value;data['reason']='independent test'
    r=c.post(p+'/match-contract',headers=H,json=data);assert r.status_code==200 and field in r.json()['unmatched']
    assert field not in r.json()['evidence'];assert c.post(p+'/confirm',headers=H,json=data).status_code==400
    assert c.get(p).json()==t

def test_numeric_rate_equivalence_and_stale(c):
    t,_=upload(c,new(c));p='/api/tasks/'+t['task_id'];data=body(t);data['terms']['commission_rate']='0.1000';data['reason']='format'
    assert c.post(p+'/match-contract',headers=H,json=data).json()['unmatched']==[]
    assert c.post(p+'/confirm',headers=H,json=data).status_code==200
    data['input_version']=99
    assert c.post(p+'/match-contract',headers=H,json=data).status_code==400
    assert c.post(p+'/confirm',headers=H,json=data).status_code==400

@pytest.mark.parametrize('method,path',[('patch',''),('delete',''),('post','/match-contract')])
def test_new_mutations_require_header(c,method,path):
    t=new(c);assert getattr(c,method)('/api/tasks/'+t['task_id']+path).status_code==403

def test_delete_transaction_rolls_back_on_failure(c):
    t,_=upload(c,new(c));tid=t['task_id']
    with sqlite3.connect(c.app.state.db) as db:
        db.execute("CREATE TRIGGER block_delete BEFORE DELETE ON tasks BEGIN SELECT RAISE(ABORT, 'test interruption'); END;")
    with pytest.raises(Exception):c.delete('/api/tasks/'+tid,headers=H)
    with sqlite3.connect(c.app.state.db) as db:
        assert db.execute('SELECT count(*) FROM files WHERE task_id=?',(tid,)).fetchone()[0]==3
        assert db.execute('SELECT count(*) FROM tasks WHERE id=?',(tid,)).fetchone()[0]==1
    assert c.get('/api/tasks/'+tid).json()==t
