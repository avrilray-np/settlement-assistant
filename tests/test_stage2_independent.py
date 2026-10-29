import asyncio,copy,json,sqlite3
import pytest,httpx
from fastapi.testclient import TestClient
from app import ai
from app.domain import Invalid
from app.main import create_app
from pathlib import Path
ROOT=Path('/Users/avril/Documents/Codex/settlement-assistant');H={'X-Local-Client':'settlement'}
CASE={'case_id':'case1','evidence_ids':['ev1']}
def output(c=CASE):return dict(caseId=c['case_id'],summary='解释',evidenceIds=c['evidence_ids'][:1],uncertainties=['待核实'],recommendedAction='核查',draftType='INQUIRY_EMAIL',draftText='请核对',requiresHumanApproval=True)
@pytest.mark.parametrize('mutation',['extra','missing','wrongcase','trueint','false','otherid','emptyids','idstring','summarylist','emptyaction','longtext','uncertainstr','uncertainnumber','longuncertain','toomany','drafttype','notdict'])
def test_schema(mutation):
    o=output()
    if mutation=='extra':o['amount']=999
    elif mutation=='missing':del o['summary']
    elif mutation=='wrongcase':o['caseId']='wrong'
    elif mutation=='trueint':o['requiresHumanApproval']=1
    elif mutation=='false':o['requiresHumanApproval']=False
    elif mutation=='otherid':o['evidenceIds']=['other']
    elif mutation=='emptyids':o['evidenceIds']=[]
    elif mutation=='idstring':o['evidenceIds']='ev1'
    elif mutation=='summarylist':o['summary']=[]
    elif mutation=='emptyaction':o['recommendedAction']=' '
    elif mutation=='longtext':o['draftText']='x'*12001
    elif mutation=='uncertainstr':o['uncertainties']='x'
    elif mutation=='uncertainnumber':o['uncertainties']=[1]
    elif mutation=='longuncertain':o['uncertainties']=['x'*2001]
    elif mutation=='toomany':o['uncertainties']=['x']*31
    elif mutation=='drafttype':o['draftType']='PAYMENT'
    elif mutation=='notdict':o=[]
    with pytest.raises(Invalid):ai.validate_output(o,CASE)

@pytest.mark.parametrize('failure',['timeout','network','http','malformed','wrongid','truncated'])
@pytest.mark.parametrize('recover',[False,True])
def test_real_adapter_transport(monkeypatch,failure,recover):
    monkeypatch.setenv('DEEPSEEK_API_KEY','fake-test-key');seen=[];real=httpx.AsyncClient
    def handler(req):
        seen.append(req);assert str(req.url)=='https://api.deepseek.com/chat/completions';assert req.headers['authorization']=='Bearer fake-test-key'
        if recover and len(seen)==2:return httpx.Response(200,json={'choices':[{'finish_reason':'stop','message':{'content':json.dumps(output())}}]})
        if failure=='timeout':raise httpx.ReadTimeout('fake secret',request=req)
        if failure=='network':raise httpx.ConnectError('fake secret',request=req)
        if failure=='http':return httpx.Response(401,text='fake secret')
        o=output();o['caseId']='wrong'
        return httpx.Response(200,json={'choices':[{'finish_reason':'length' if failure=='truncated' else 'stop','message':{'content':'not json' if failure=='malformed' else json.dumps(o)}}]})
    monkeypatch.setattr(ai.httpx,'AsyncClient',lambda **kw:real(transport=httpx.MockTransport(handler),**kw))
    r=asyncio.run(ai.generate(CASE,{'ev1':{'kind':'CSV_ROW'}}));assert len(seen)==2 and r['attempts']==2
    assert r['status']==('SUCCEEDED' if recover else 'FAILED');assert 'fake secret' not in json.dumps(r)
    if not recover:assert 'output' not in r

def test_unconfigured_no_network(monkeypatch):
    monkeypatch.setenv('DEEPSEEK_API_KEY','')
    monkeypatch.setattr(ai.httpx,'AsyncClient',lambda **kw:pytest.fail('unexpected network'))
    r=asyncio.run(ai.generate(CASE,{}));assert r['status']=='FAILED' and r['attempts']==0 and 'output' not in r

@pytest.fixture
def c(tmp_path,monkeypatch):
    monkeypatch.setenv('DEEPSEEK_API_KEY','')
    with TestClient(create_app(tmp_path/'db')) as c:yield c

def setup(c):
    t=c.post('/api/tasks',headers=H,json={'channel_id':'CH001','month':'2026-08'}).json();p='/api/tasks/'+t['task_id']
    files={k:(n,(ROOT/'样例数据/CH001'/n).read_bytes()) for k,n in [('internal','内部交易.csv'),('settlement','渠道结算.csv'),('contract','合同.pdf')]}
    t=c.post(p+'/inputs',headers=H,files=files).json()['task'];ct=t['versions'][0]['contract'];assert c.post(p+'/confirm',headers=H,json={'input_version':1,'terms':ct['terms']}).status_code==200
    t=c.post(p+'/runs',headers=H,json={'input_version':1}).json();r=t['runs'][-1];case=r['cases'][0];return t,p,p+'/runs/'+r['run_id']+'/cases/'+case['case_id']
def success(monkeypatch):
    async def gen(case,evidence):return dict(status='SUCCEEDED',output=output(case),model='mock',prompt_version='test',attempts=1)
    monkeypatch.setattr(ai,'generate',gen)
def manual(**kw):return dict(status='MODIFIED_ACCEPTED',recommended_action='人工核查',draft_text='人工草稿',reason='人工依据',**kw)

def test_failed_ai_manual_atomic_conflicts(c):
    t,p,cp=setup(c);r=c.post(cp+'/analyze',headers=H,json={});assert r.status_code==200;tt=r.json();case=tt['runs'][-1]['cases'][0];a=case['ai_history'][-1];assert a['status']=='FAILED' and 'output' not in a
    before=c.get(p).json()
    for data in [manual(analysis_id='stale'),manual(analysis_id=a['analysis_id'],revision=1),dict(status='ACCEPTED',analysis_id=a['analysis_id']),dict(status='MODIFIED_ACCEPTED',analysis_id=a['analysis_id'],recommended_action='a',draft_text='d')]:
        assert c.post(cp+'/review',headers=H,json=data).status_code==400;assert c.get(p).json()==before
    r=c.post(cp+'/review',headers=H,json=manual(analysis_id=a['analysis_id']));assert r.status_code==200;tt=r.json();case=tt['runs'][-1]['cases'][0];assert case['review_status']=='MODIFIED_ACCEPTED' and len(case['review_history'])==1
    assert tt['audit'][-1]['after']==case['review'];assert tt['runs'][-1]['summary']==t['runs'][-1]['summary'];assert c.post(cp+'/analyze',headers=H,json={}).status_code==400
    assert c.post(cp+'/review',headers=H,json=manual(analysis_id=a['analysis_id'])).status_code==400

@pytest.mark.parametrize('status',['ACCEPTED','MODIFIED_ACCEPTED','REJECTED'])
def test_decisions_success(c,monkeypatch,status):
    success(monkeypatch);t,p,cp=setup(c);t=c.post(cp+'/analyze',headers=H,json={}).json();case=t['runs'][-1]['cases'][0];a=case['ai_history'][-1]
    data=dict(status=status,analysis_id=a['analysis_id'],recommended_action='changed',draft_text='changed draft',reason='because')
    t=c.post(cp+'/review',headers=H,json=data).json();rev=t['runs'][-1]['cases'][0]['review'];assert rev['status']==status
    if status=='ACCEPTED':assert rev['recommended_action']=='核查' and rev['draft_text']=='请核对'
    else:assert rev['reason']=='because'
    assert t['audit'][-1]['action']=='CASE_REVIEWED';assert t['audit'][-1]['after']==rev
    assert c.post(cp+'/review',headers=H,json={**data,'revision':1,'reason':''}).status_code==400

def test_newrun_and_oldinput_forbid(c,monkeypatch):
    success(monkeypatch);t,p,cp=setup(c);t=c.post(cp+'/analyze',headers=H,json={}).json();a=t['runs'][-1]['cases'][0]['ai_history'][-1]
    assert c.post(cp+'/review',headers=H,json=manual(analysis_id=a['analysis_id'])).status_code==200
    t=c.post(p+'/runs',headers=H,json={'input_version':1}).json();fresh=t['runs'][-1];assert all(x['review_status']=='PENDING' and not x.get('review_history') and not x.get('ai_history') for x in fresh['cases'])
    assert c.post(cp+'/review',headers=H,json=manual()).status_code==400;assert c.post(cp+'/analyze',headers=H,json={}).status_code==400
    latest= p+'/runs/'+fresh['run_id']+'/cases/'+fresh['cases'][0]['case_id']
    ct=t['versions'][0]['contract'];terms=copy.deepcopy(ct['confirmed_terms']);terms['commission_rate']='0.1000'
    assert c.post(p+'/confirm',headers=H,json={'input_version':1,'terms':terms,'reason':'格式'}).status_code==200
    assert c.post(latest+'/review',headers=H,json=manual()).status_code==400;assert c.post(latest+'/analyze',headers=H,json={}).status_code==400

def test_review_database_failure_no_partial(c):
    t,p,cp=setup(c)
    with sqlite3.connect(c.app.state.db) as db:db.execute("CREATE TRIGGER failure BEFORE INSERT ON tasks BEGIN SELECT RAISE(ABORT,'test'); END")
    with pytest.raises(Exception):c.post(cp+'/review',headers=H,json=manual())
    assert c.get(p).json()==t

def test_nonempty_reject_emptyreview(c):
    t,p,cp=setup(c);assert c.post(p+'/runs/'+t['runs'][-1]['run_id']+'/review-empty',headers=H,json={}).status_code==400

def test_ai_race_with_review(c,monkeypatch):
    t,p,cp=setup(c)
    async def gen(case,evidence):
        assert (await asyncio.to_thread(c.post,cp+'/review',headers=H,json=manual())).status_code==200
        return dict(status='SUCCEEDED',output=output(case),model='mock',prompt_version='t',attempts=1)
    monkeypatch.setattr(ai,'generate',gen)
    assert c.post(cp+'/analyze',headers=H,json={}).status_code==400
    t=c.get(p).json();case=t['runs'][-1]['cases'][0];assert not case.get('ai_history') and len(case['review_history'])==1
    assert not any(e['action']=='AI_ANALYZED' for e in t['audit'])

def test_latest_analysis_conflict(c,monkeypatch):
    success(monkeypatch);t,p,cp=setup(c);t=c.post(cp+'/analyze',headers=H,json={}).json();old=t['runs'][-1]['cases'][0]['ai_history'][-1]['analysis_id']
    t=c.post(cp+'/analyze',headers=H,json={}).json();assert c.post(cp+'/review',headers=H,json=manual(analysis_id=old)).status_code==400
    assert c.get(p).json()==t

def test_zero_cases_current_only_and_status(c):
    import csv,io
    t,p,cp=setup(c);normal=next(r['order_ids'][0] for r in t['runs'][0]['results'] if not r['rules']);files={}
    for kind,name in [('internal','内部交易.csv'),('settlement','渠道结算.csv')]:
        reader=csv.DictReader(io.StringIO((ROOT/'样例数据/CH001'/name).read_text(encoding='utf-8-sig')));rows=[r for r in reader if r['order_id']==normal];stream=io.StringIO();w=csv.DictWriter(stream,fieldnames=reader.fieldnames);w.writeheader();w.writerows(rows);files[kind]=(name,stream.getvalue().encode())
    files['contract']=('合同.pdf',(ROOT/'样例数据/CH001/合同.pdf').read_bytes());t=c.post(p+'/inputs',headers=H,files=files).json()['task'];v=t['versions'][-1]
    assert c.post(p+'/confirm',headers=H,json={'input_version':v['input_version'],'terms':v['contract']['terms']}).status_code==200
    t=c.post(p+'/runs',headers=H,json={'input_version':v['input_version']}).json();old=t['runs'][-1];assert not old['cases'];ep=p+'/runs/'+old['run_id']+'/review-empty'
    r=c.post(ep,headers=H,json={});assert r.status_code==200 and r.json()['status']=='REVIEWED';assert c.post(ep,headers=H,json={}).json()==r.json()
    t=c.post(p+'/runs',headers=H,json={'input_version':v['input_version']}).json();assert t['status']=='RECONCILED' and not t['runs'][-1].get('reviewed');assert c.post(ep,headers=H,json={}).status_code==400

@pytest.mark.parametrize('choice',[None,'text',7,[]])
def test_malformed_provider_envelope_is_failed(monkeypatch,choice):
    monkeypatch.setenv('DEEPSEEK_API_KEY','fake');real=httpx.AsyncClient;calls=[]
    def handler(req):calls.append(req);return httpx.Response(200,json={'choices':[choice]})
    monkeypatch.setattr(ai.httpx,'AsyncClient',lambda **kw:real(transport=httpx.MockTransport(handler),**kw))
    r=asyncio.run(ai.generate(CASE,{'ev1':{}}));assert r['status']=='FAILED' and r['attempts']==2 and len(calls)==2 and 'output' not in r
