import copy
import json
from pathlib import Path
import pytest
from fastapi.testclient import TestClient
from app.main import create_app
from app.domain import parse_csv, period, reconcile

ROOT=Path(__file__).resolve().parents[1]
DATA=ROOT/'样例数据'
ANS=json.loads((ROOT/'测试/标准答案.json').read_text())
HEAD={'X-Local-Client':'settlement'}

@pytest.fixture
def client(tmp_path):
    with TestClient(create_app(tmp_path)) as c:yield c

def new(c,ch='CH001'):
    r=c.post('/api/tasks',headers=HEAD,json={'channel_id':ch,'month':'2026-08'});assert r.status_code==200,r.text
    return r.json()
def upload(c,t,folder,pdf='CH001/合同.pdf',override=None):
    inputs={'internal':('内部交易.csv',(DATA/folder/'内部交易.csv').read_bytes(),'text/csv'),'settlement':('渠道结算.csv',(DATA/folder/'渠道结算.csv').read_bytes(),'text/csv'),'contract':('合同.pdf',(DATA/pdf).read_bytes(),'application/pdf')}
    if override:inputs.update(override)
    r=c.post(f'/api/tasks/{t["task_id"]}/inputs',headers=HEAD,files=inputs);assert r.status_code==200,r.text
    return r.json()['task']
def confirm(c,t,terms=None,evidence=None):
    v=t['versions'][-1];contract=v['contract']
    return c.post(f'/api/tasks/{t["task_id"]}/confirm',headers=HEAD,json=dict(input_version=v['input_version'],terms=terms or contract['terms'],evidence=evidence or contract['evidence']))
def run(c,t):return c.post(f'/api/tasks/{t["task_id"]}/runs',headers=HEAD,json={'input_version':t['versions'][-1]['input_version']})

@pytest.mark.parametrize('ch',['CH001','CH002'])
def test_demo(client,ch):
    t=upload(client,new(client,ch),ch,ch+'/合同.pdf')
    assert not t['versions'][-1]['errors']
    assert run(client,t).status_code==400
    r=confirm(client,t);assert r.status_code==200,r.text
    assert r.json()['status']=='READY'
    r=run(client,r.json());assert r.status_code==200,r.text
    t=r.json();result=t['runs'][-1];a=ANS['demo_tasks'][ch]
    assert {k:result['summary'][k] for k in a['summary']}==a['summary']
    for expect in a['cases']:
        actual=next(x for x in result['cases'] if x['order_ids']==expect['order_ids'])
        for k,v in expect.items():
            assert (actual['missing'][0]['direction'] if k=='direction' else actual[k])==v
        assert actual['evidence_ids'] and all(e in result['evidence'] for e in actual['evidence_ids'])
    assert client.get('/api/tasks/'+t['task_id']).json()['runs']==t['runs']
    same=upload(client,t,ch,ch+'/合同.pdf');assert len(same['versions'])==1
    again=run(client,same).json();assert len(again['versions'])==1 and len(again['runs'])==2
    assert again['runs'][0]['run_id']!=again['runs'][1]['run_id']

@pytest.mark.parametrize('case',ANS['boundary_cases'],ids=lambda c:c['id'])
def test_boundary(client,case):
    t=upload(client,new(client),case['folder'],case['contract']);v=t['versions'][-1];e=case['expected']
    if e['blocked']:
        assert v['errors'] or v['contract']['issues']
        assert run(client,t).status_code==400
        assert confirm(client,t).status_code==400
        assert not t['runs'];return
    assert not v['errors'];r=confirm(client,t);assert r.status_code==200,r.text
    result=run(client,r.json()).json()['runs'][-1]
    relevant=[r for r in result['results'] if 'CONTROL' not in r['order_ids']]
    assert len(relevant)==1
    actual=relevant[0]
    for k in ['rules','delta_amount','check_codes','priority']:assert actual[k]==e[k]
    assert (actual['missing'][0]['direction'] if actual['missing'] else None)==e['direction']
    assert len(result['cases'])==(1 if e['rules'] else 0)

def test_contract_evidence_cannot_be_forged(client):
    t=upload(client,new(client),'CH001');v=t['versions'][-1]['contract']
    changed=copy.deepcopy(v['terms']);changed['commission_rate']='0.08'
    assert confirm(client,t,terms=changed).status_code==400
    ev=copy.deepcopy(v['evidence']);ev['commission_rate']['page']=2
    assert confirm(client,t,evidence=ev).status_code==400
    ev=copy.deepcopy(v['evidence']);ev['commission_rate']['quote']='不存在的原文'
    assert confirm(client,t,evidence=ev).status_code==400

def test_version_history_and_stale_requests(client):
    t=upload(client,new(client),'CH001');t=confirm(client,t).json();t=run(client,t).json();first=t['runs'][0]
    blob=(DATA/'CH001/渠道结算.csv').read_bytes()+b'\r\n'
    t=upload(client,t,'CH001',override={'settlement':('new.csv',blob,'text/csv')})
    assert len(t['versions'])==2 and t['status']=='NEEDS_INPUT'
    assert t['runs'][0]==first and not t['versions'][-1]['contract']['confirmed']
    assert run(client,t).status_code==400
    r=client.post(f'/api/tasks/{t["task_id"]}/runs',headers=HEAD,json={'input_version':1});assert r.status_code==400
    assert confirm(client,t).status_code==200
    assert client.get(f'/api/tasks/{t["task_id"]}/export').json()['versions'][0]['internal'][0]['source_row_id']

def test_csv_dates_headers_and_precision():
    task=period('CH001','2026-08');base='channel_id,order_id,order_date,currency,gross_amount,refund_amount\nCH001,0001,2026-08-01,CNY,100.00,0\n'
    rows,errs=parse_csv(base.encode(),'internal',task,'F');assert not errs and rows[0]['order_id']=='0001'
    for value,code in [('2026-08-32','INVALID_DATE'),('2026-07-31','PERIOD_MISMATCH')]:
        assert any(e['code']==code for e in parse_csv(base.replace('2026-08-01',value).encode(),'internal',task,'F')[1])
    assert parse_csv(base.replace('100.00','100.001').encode(),'internal',task,'F')[1]
    assert parse_csv(base.replace('gross_amount','order_id').encode(),'internal',task,'F')[1]
    assert not parse_csv(('\ufeff'+base+'\n').encode(),'internal',task,'F')[1]

def test_duplicate_chain_and_missing(client):
    t=upload(client,new(client),'CH001');c=confirm(client,t).json()['versions'][-1]['contract']
    task=period('CH001','2026-08')
    ir=b'channel_id,order_id,order_date,currency,gross_amount,refund_amount\nCH001,A,2026-08-01,CNY,100,0\nCH001,B,2026-08-01,CNY,100,0\n'
    header='settlement_id,channel_id,order_id,period_start,period_end,currency,gross_amount,refund_amount,commission_rate,commission_amount,net_amount\n'
    rows=[f'{s},CH001,{o},2026-08-01,2026-08-31,CNY,100,0,0.1,10,90' for s,o in [('S1','A'),('S1','B'),('S2','B'),('S2','C')]]
    ii,ie=parse_csv(ir,'internal',task,'I');ss,se=parse_csv((header+'\n'.join(rows)).encode(),'settlement',task,'S');assert not ie+se
    result=reconcile(ii,ss,c,'run_test');assert len(result['cases'])==1
    case=result['cases'][0];assert case['rules']==['R01','R02'] and case['primary_rule']=='R02'
    assert case['order_ids']==['A','B','C'] and case['delta_amount'] is None and not case['checks']
    assert case['missing']==[dict(channel_id='CH001',order_id='C',direction='MISSING_IN_INTERNAL')]

def test_local_access_controls(client):
    assert client.post('/api/tasks',json={'channel_id':'CH001','month':'2026-08'}).status_code==403
    assert client.post('/api/tasks',headers={**HEAD,'Origin':'https://example.com'},json={'channel_id':'CH001','month':'2026-08'}).status_code==403
    assert client.get('/api/tasks',headers={'host':'example.com'}).status_code==403
    assert client.get('/').status_code==200
