"""Independent acceptance checks; does not modify application code."""
import copy, csv, io, json
from pathlib import Path
import pytest
from fastapi.testclient import TestClient
from app.main import create_app
from app.domain import parse_csv, period, extract_contract, validate_confirmation, Invalid, FIELDS
ROOT=Path('/Users/avril/Documents/Codex/settlement-assistant')
DATA=ROOT/'样例数据'; HEAD={'X-Local-Client':'settlement'}
@pytest.fixture
def client(tmp_path):
    with TestClient(create_app(tmp_path/'db')) as c: yield c

def setup(c,ch='CH001'):
    t=c.post('/api/tasks',headers=HEAD,json={'channel_id':ch,'month':'2026-08'}).json()
    files={k:(name,(DATA/ch/name).read_bytes()) for k,name in [('internal','内部交易.csv'),('settlement','渠道结算.csv'),('contract','合同.pdf')]}
    t=c.post('/api/tasks/'+t['task_id']+'/inputs',headers=HEAD,files=files).json()['task']
    return t,files

def confirm(c,t,**updates):
    v=t['versions'][-1];p=dict(input_version=v['input_version'],terms=v['contract']['terms'],evidence=v['contract']['evidence']);p.update(updates)
    return c.post('/api/tasks/'+t['task_id']+'/confirm',headers=HEAD,json=p)

def run(c,t):return c.post('/api/tasks/'+t['task_id']+'/runs',headers=HEAD,json={'input_version':t['versions'][-1]['input_version']})

@pytest.mark.parametrize('ch',['CH001','CH002'])
def test_full_answer_and_provenance(client,ch):
    ans=json.loads((ROOT/'测试/标准答案.json').read_text())['demo_tasks'][ch]
    t,files=setup(client,ch);ct=t['versions'][0]['contract'];assert len(ct['terms'])==8 and not ct['issues']
    for f,e in ct['evidence'].items(): assert e['quote'] in ct['pages'][e['page']-1]['text']
    t=confirm(client,t).json();t=run(client,t).json();r=t['runs'][0]
    assert sorted(x['order_ids'][0] for x in r['results'] if not x['rules'])==sorted(ans['normal_order_ids'])
    assert len(r['cases'])==6
    for case in r['cases']:
        for eid in case['evidence_ids']:
            e=r['evidence'][eid]
            if e['kind']=='CSV_ROW':
                row=e['row'];raw=client.get('/api/files/'+row['file_id']).content.decode('utf-8-sig');actual=list(csv.DictReader(io.StringIO(raw)))[row['record']-2]
                assert all(row[k]==v.strip() for k,v in actual.items())
            if e['kind']=='CALCULATION':assert all(x in r['evidence'] for x in e['input_evidence_ids'])
    for k,v in ans['summary'].items():assert r['summary'][k]==v
    exp=client.get('/api/tasks/'+t['task_id']+'/export').json()
    assert exp['runs']==t['runs']
    assert len({x['source_row_id'] for v in exp['versions'] for k in ['internal','settlement'] for x in v[k]})==sum(len(exp['versions'][0][k]) for k in ['internal','settlement'])

def test_restart_and_immutable_history(tmp_path):
    d=tmp_path/'db'
    with TestClient(create_app(d)) as c:
        t,files=setup(c);t=run(c,confirm(c,t).json()).json();rid=t['runs'][0];tid=t['task_id']
        ev=copy.deepcopy(t['versions'][0]['contract']['evidence']);ev['commission_rate']['quote']='第5条：固定佣金率为10%。'
        # Use actual page text as a broader valid quotation, to make an evidence-only revision.
        ev['commission_rate']['quote']=t['versions'][0]['contract']['pages'][0]['text']
        revised=confirm(c,t,evidence=ev,reason='独立测试：扩大引用范围');assert revised.status_code==200,revised.text
        t=revised.json();assert t['versions'][-1]['input_version']==2 and t['status']=='READY'
        assert t['runs'][0]==rid
        assert c.post('/api/tasks/'+tid+'/runs',headers=HEAD,json={'input_version':1}).status_code==400
        t=run(c,t).json();snapshot=t
    with TestClient(create_app(d)) as c:
        restored=c.get('/api/tasks/'+tid).json();assert restored==snapshot
        assert len(restored['runs'])==2 and restored['runs'][0]==rid
        assert c.get('/api/files/'+restored['versions'][0]['files']['contract']['file_id']).content==files['contract'][1]

@pytest.mark.parametrize('mutation',['missing','bad_page','wrong_quote','wrong_value','unrelated_quote'])
def test_confirmation_rejects_invalid_evidence(client,mutation):
    t,_=setup(client);ct=t['versions'][0]['contract'];ev=copy.deepcopy(ct['evidence']);terms=copy.deepcopy(ct['terms'])
    if mutation=='missing':del ev['commission_rate']
    elif mutation=='bad_page':ev['commission_rate']['page']=999
    elif mutation=='wrong_quote':ev['commission_rate']['quote']='固定佣金率为10%（伪造）'
    elif mutation=='wrong_value':terms['commission_rate']='0.12'
    else:ev['commission_rate']=ev['currency']
    assert confirm(client,t,evidence=ev,terms=terms,reason='test').status_code==400
    assert client.get('/api/tasks/'+t['task_id']).json()['status']=='NEEDS_INPUT'
    assert run(client,t).status_code==400

@pytest.mark.parametrize('value',['-1','1e2','NaN','Infinity','1,000','100.001','+10'])
def test_invalid_money(value):
    stream=io.StringIO();w=csv.writer(stream);w.writerow(['channel_id','order_id','order_date','currency','gross_amount','refund_amount']);w.writerow(['CH001','001','2026-08-01','CNY',value,'0'])
    _,errors=parse_csv(stream.getvalue().encode(),'internal',period('CH001','2026-08'),'file');assert any(x['code']=='INVALID_AMOUNT' for x in errors)

def test_reordered_bom_quoted_multiline_and_blank_rows():
    raw='\ufeffrefund_amount,gross_amount,currency,order_date,order_id,channel_id\r\n0,10,CNY,2026-08-01,"00,\n01",CH001\r\n,,,,,\r\n0,10,CNY,2026-08-01,002,CH001\r\n'
    rows,errors=parse_csv(raw.encode(),'internal',period('CH001','2026-08'),'file');assert not errors
    assert [r['record'] for r in rows]==[2,4] and rows[0]['order_id']=='00,\n01' and rows[0]['source_row_id']!=rows[1]['source_row_id']

@pytest.mark.parametrize('what',['bad_pdf','wrong_extension','empty'])
def test_file_blockers(client,what):
    t,files=setup(client)
    if what=='bad_pdf':files['contract']=('x.pdf',b'not a PDF')
    elif what=='wrong_extension':files['contract']=('x.txt',files['contract'][1])
    else:files['contract']=('x.pdf',b'')
    r=client.post('/api/tasks/'+t['task_id']+'/inputs',headers=HEAD,files=files)
    if what=='bad_pdf':
        assert r.status_code==200;t=r.json()['task'];assert t['versions'][-1]['contract']['issues'][0]['code']=='PDF_INVALID';assert confirm(client,t).status_code==400
    else:assert r.status_code==400

def test_unknown_format_cannot_be_manually_invented():
    c=extract_contract((DATA/'CH001/合同.pdf').read_bytes(),'f');terms=copy.deepcopy(c['terms']);ev=copy.deepcopy(c['evidence'])
    c['pages'][0]['text']=c['pages'][0]['text'].replace('固定佣金率','未知费率表达');c['issues']=[dict(code='CONTRACT_MISSING',field='commission_rate')]
    ev['commission_rate']['quote']='未知费率表达为10%'
    with pytest.raises(Invalid):validate_confirmation(c,terms,ev,period('CH001','2026-08'))

ANS=json.loads((ROOT/'测试/标准答案.json').read_text())
@pytest.mark.parametrize('case',ANS['boundary_cases'],ids=lambda c:c['id'])
def test_all_boundary_answers_independently(client,case):
    t=client.post('/api/tasks',headers=HEAD,json={'channel_id':'CH001','month':'2026-08'}).json()
    files={'internal':('i.csv',(DATA/case['folder']/'内部交易.csv').read_bytes()),'settlement':('s.csv',(DATA/case['folder']/'渠道结算.csv').read_bytes()),'contract':('c.pdf',(DATA/case['contract']).read_bytes())}
    t=client.post('/api/tasks/'+t['task_id']+'/inputs',headers=HEAD,files=files).json()['task'];a=case['expected']
    if a['blocked']:
        assert confirm(client,t).status_code==400 and run(client,t).status_code==400;assert t['runs']==[];return
    t=confirm(client,t).json();r=run(client,t).json()['runs'][-1];res=[x for x in r['results'] if 'CONTROL' not in x['order_ids']]
    assert len(res)==1;x=res[0]
    assert set(x['rules'])==set(a['rules']) and x['delta_amount']==a['delta_amount'] and set(x['check_codes'])==set(a['check_codes'])
    assert x['priority']==a['priority']
    assert [m['direction'] for m in x['missing']]==([a['direction']] if a['direction'] else [])


def test_generated_integer_oracle_and_transitive_duplicate_group(client):
    # Integer-only half-up oracle, independent from production Decimal calculation.
    from app.domain import INTERNAL,SETTLEMENT,reconcile
    t,_=setup(client);ct=confirm(client,t).json()['versions'][0]['contract'];task=period('CH001','2026-08')
    ir=[];sr=[];expected_total=0
    for k in range(1,501):
        g=k*7919%100000;refund=k*97%(g+1);base=g-refund;fee=(base+5)//10;net=base-fee;expected_total+=net
        fmt=lambda x:f'{x//100}.{x%100:02d}'
        ir.append(['CH001',str(k),'2026-08-01','CNY',fmt(g),fmt(refund)])
        sr.append([str(k),'CH001',str(k),'2026-08-01','2026-08-31','CNY',fmt(g),fmt(refund),'0.100000',fmt(fee),fmt(net)])
    def parse(header,rows,kind):
        s=io.StringIO();w=csv.writer(s);w.writerow(header);w.writerows(rows);data,err=parse_csv(s.getvalue().encode(),kind,task,kind);assert not err;return data
    result=reconcile(parse(INTERNAL,ir,'internal'),parse(SETTLEMENT,sr,'settlement'),ct,'independent')
    assert result['summary']['normal_orders']==500 and not result['cases'] and result['summary']['internal_expected_total']==fmt(expected_total)
    # A--B and B--C form one connected group; C absent internally; independent D missing in settlement.
    ir=[['CH001',o,'2026-08-01','CNY','1000','0'] for o in ['A','B','D']]
    sr=[[s,'CH001',o,'2026-08-01','2026-08-31','CNY','1000','0','0.12','120','880'] for s,o in [('X','A'),('X','B'),('Y','B'),('Y','C')]]
    result=reconcile(parse(INTERNAL,ir,'internal'),parse(SETTLEMENT,sr,'settlement'),ct,'chain')
    assert len(result['cases'])==2 and result['summary']['not_evaluated_cases']==2 and result['summary']['comparable_delta_total']=='0.00'
    group=next(x for x in result['cases'] if x['order_ids']==['A','B','C'])
    assert group['rules']==['R01','R02'] and group['checks']==[] and group['delta_amount'] is None and group['priority']=='HIGH'
    single=next(x for x in result['cases'] if x['order_ids']==['D']);assert single['missing'][0]['direction']=='MISSING_IN_SETTLEMENT'
