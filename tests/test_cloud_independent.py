# coding: utf-8
import asyncio, copy, hashlib, hmac, json, os, threading, time
from contextlib import contextmanager
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import pytest
from fastapi.testclient import TestClient
from app import main, security, storage
from app.domain import Invalid
HEAD={'X-Local-Client':'settlement'}
ROOT=Path('/Users/avril/Documents/Codex/settlement-assistant')

@pytest.fixture
def local(tmp_path):
    with TestClient(main.create_app(tmp_path)) as client: yield client

def new(client):
    response=client.post('/api/tasks',headers=HEAD,json={'channel_id':'CH001','month':'2026-08'})
    assert response.status_code==200,response.text
    return response.json()

def files():
    return {kind:(name,(ROOT/'样例数据/CH001'/name).read_bytes()) for kind,name in [('internal','内部交易.csv'),('settlement','渠道结算.csv'),('contract','合同.pdf')]}

def ready(client):
    task=new(client);tid=task['task_id'];p='/api/tasks/'+tid
    r=client.post(p+'/inputs',headers=HEAD,files=files());assert r.status_code==200,r.text
    task=r.json()['task'];v=task['versions'][-1]
    body={'input_version':1,'terms':v['contract']['terms'],'evidence':v['contract']['evidence']}
    r=client.post(p+'/confirm',headers=HEAD,json=body);assert r.status_code==200,r.text
    r=client.post(p+'/runs',headers=HEAD,json={'input_version':1});assert r.status_code==200,r.text
    return r.json(),body

@pytest.fixture
def cloud(monkeypatch,tmp_path):
    # A test-only owner-scoped local store exercises real HTTP middleware and
    # all route ownership propagation, not actual PostgreSQL isolation.
    class OwnerStore:
        cloud=True;db=None
        def __init__(self):self.backends={}
        def current(self):
            owner=storage.visitor.get();assert owner
            if owner not in self.backends:self.backends[owner]=storage.LocalStore(tmp_path/owner)
            return self.backends[owner]
        def __getattr__(self,name):return lambda *a,**kw:getattr(self.current(),name)(*a,**kw)
    monkeypatch.setattr(main,'CloudStore',OwnerStore)
    monkeypatch.setenv('SETTLEMENT_STORAGE','supabase')
    monkeypatch.setenv('SETTLEMENT_SESSION_SECRET','independent-test-secret-'*3)
    monkeypatch.setenv('SETTLEMENT_ALLOWED_HOSTS','testserver')
    monkeypatch.setenv('DEEPSEEK_API_KEY','')
    app=main.create_app()
    with TestClient(app,base_url='https://testserver') as a, TestClient(app,base_url='https://testserver') as b:
        yield app,a,b

def test_cloud_cookie_flags_and_persistence(cloud):
    app,a,b=cloud
    r=a.get('/api/tasks');cookie=r.headers['set-cookie']
    assert 'HttpOnly' in cookie and 'Secure' in cookie and 'SameSite=lax' in cookie
    t=new(a);assert a.get('/api/tasks').json()[0]['task_id']==t['task_id']
    assert b.get('/api/tasks').json()==[]
    assert r.headers['cache-control']=='no-store'

@pytest.mark.parametrize('method,suffix,body',[
('GET','',None),('GET','/export',None),('PATCH','',{'channel_id':'CH002','month':'2026-08'}),('DELETE','',None),
('POST','/runs',{'input_version':1}),('POST','/confirm',{'input_version':1,'terms':{}}),('POST','/match-contract',{'input_version':1,'terms':{}}),
('POST','/runs/{rid}/review-empty',None),('POST','/runs/{rid}/cases/{cid}/analyze',None),
('POST','/runs/{rid}/cases/{cid}/review',{'status':'MODIFIED_ACCEPTED','recommended_action':'a','draft_text':'b','reason':'c'})])
def test_cross_visitor_all_task_routes(cloud,method,suffix,body):
    app,a,b=cloud;t,_=ready(a);run=t['runs'][-1]
    suffix=suffix.format(rid=run['run_id'],cid=run['cases'][0]['case_id'])
    r=b.request(method,'/api/tasks/'+t['task_id']+suffix,headers=HEAD,json=body)
    assert r.status_code==400,r.text
    assert r.json()['message']=='任务不存在。'
    assert a.get('/api/tasks/'+t['task_id']).status_code==200

def test_cross_visitor_files_and_upload(cloud):
    app,a,b=cloud;t,_=ready(a)
    for f in t['versions'][0]['files'].values():
        assert a.get('/api/files/'+f['file_id']).status_code==200
        assert b.get('/api/files/'+f['file_id']).status_code==400
    r=b.post('/api/tasks/'+t['task_id']+'/inputs',headers=HEAD,files=files())
    assert r.status_code==400
    a.cookies.clear();assert a.get('/api/tasks').json()==[]

def test_session_tamper_expiry_future():
    secret='test'*20;owner,c=security.session(None,secret)
    assert security.session(c,secret)==(owner,c)
    for payload in [owner+'.'+str(int(time.time())-security.MAX_AGE-1),owner+'.'+str(int(time.time())+100)]:
        forged=payload+'.'+hmac.new(secret.encode(),payload.encode(),hashlib.sha256).hexdigest()
        assert security.session(forged,secret)[0]!=owner
    assert security.session(c[:-1]+('0' if c[-1]!='0' else '1'),secret)[0]!=owner
    assert security.session('x'*300,secret)[0]!=owner

def test_nonascii_signature_rejected():
    _,c=security.session(None,'s'*48)
    assert security.session(c.rsplit('.',1)[0]+'.é','s'*48)[1]!=c

@pytest.mark.parametrize('headers',[
    {'Origin':'https://evil.example','X-Local-Client':'settlement'},
    {'Origin':'https://testserver.evil','X-Local-Client':'settlement'},
    {},{'Host':'evil.example','X-Local-Client':'settlement'}])
def test_csrf_and_host(cloud,headers):
    app,a,b=cloud
    assert a.post('/api/tasks',headers=headers,json={'channel_id':'CH001','month':'2026-08'}).status_code==403

@pytest.mark.parametrize('total,expected',[(4_000_000,200),(4_000_001,400)])
def test_exact_combined_boundary(local,monkeypatch,total,expected):
    monkeypatch.setattr(main,'parse_csv',lambda *args:([],[]))
    monkeypatch.setattr(main,'extract_contract',lambda *args:{'pages':[],'terms':{},'issues':[]})
    task=new(local);p='/api/tasks/'+task['task_id']
    payload={'internal':('i.csv',b'x'*1_500_000),'settlement':('s.csv',b'x'*1_500_000),'contract':('c.pdf',b'x'*(total-3_000_000))}
    r=local.post(p+'/inputs',headers=HEAD,files=payload)
    assert r.status_code==expected,r.text[:100]
    got=local.get(p).json()
    assert len(got['versions'])==(1 if expected==200 else 0)

def test_chunked_body_limit_without_content_length():
    invoked=[];sent=[]
    async def target(scope,receive,send):invoked.append(True)
    chunks=iter([{'type':'http.request','body':b'x'*2_100_000,'more_body':True},{'type':'http.request','body':b'x'*2_100_000,'more_body':False}])
    async def receive():return next(chunks)
    async def send(message):sent.append(message)
    asyncio.run(security.BodyLimitMiddleware(target)({'type':'http','method':'POST'},receive,send))
    assert not invoked and sent[0]['status']==413

def test_permanent_delete_local(local):
    t,_=ready(local);tid=t['task_id'];fids=[x['file_id'] for x in t['versions'][0]['files'].values()]
    assert local.delete('/api/tasks/'+tid,headers=HEAD).json()=={'deleted':True,'files_cleanup_pending':False}
    assert local.get('/api/tasks/'+tid).status_code==400
    assert all(local.get('/api/files/'+fid).status_code==400 for fid in fids)
    assert local.get('/api/tasks').json()==[]

class Result:
    def __init__(self,row=None,rows=None):self.row=row;self.rows=rows
    def fetchone(self):return self.row
    def fetchall(self):return self.rows

class QuotaDB:
    def __init__(self):self.used={};self.lock=threading.Lock()
    @contextmanager
    def connection(self):
        with self.lock:
            before=copy.deepcopy(self.used)
            try:yield self
            except Exception:self.used=before;raise
    def execute(self,sql,params=()):
        if 'WITH global_claim' in sql:
            gl,_,scope,vl,_=params
            gok=gl>0 and self.used.get('global',0)<gl
            vok=gok and vl>0 and self.used.get(scope,0)<vl
            if gok:self.used['global']=self.used.get('global',0)+1
            if vok:self.used[scope]=self.used.get(scope,0)+1
            return Result((gok,vok))
        if 'pg_advisory_xact_lock' in sql:return Result()
        if sql.startswith('SELECT used'):return Result((self.used[params[0]],) if params[0] in self.used else None)
        if sql.startswith('INSERT INTO'):self.used[params[0]]=self.used.get(params[0],0)+1;return Result()
        if sql.startswith('DELETE FROM'):return Result()
        raise AssertionError(sql)

def quota_store():
    store=object.__new__(storage.CloudStore);db=QuotaDB();store.connection=db.connection
    return store,db

def test_visitor_quota_rollback_and_global_quota(monkeypatch):
    monkeypatch.delenv('SETTLEMENT_AI_DAILY_GLOBAL',raising=False);monkeypatch.delenv('SETTLEMENT_AI_DAILY_VISITOR',raising=False)
    store,db=quota_store()
    for n in range(5):
        token=storage.visitor.set(str(n))
        for _ in range(10):store.claim_ai()
        before=copy.deepcopy(db.used)
        with pytest.raises(Invalid):store.claim_ai()
        assert db.used==before
        storage.visitor.reset(token)
    assert db.used['global']==50
    token=storage.visitor.set('new')
    with pytest.raises(Invalid):store.claim_ai()
    assert 'visitor:new' not in db.used
    storage.visitor.reset(token)

def test_parallel_quota_algorithm(monkeypatch):
    store,db=quota_store()
    def call(i):
        token=storage.visitor.set('same')
        try:store.claim_ai();return True
        except Invalid:return False
        finally:storage.visitor.reset(token)
    with ThreadPoolExecutor(max_workers=20) as pool:allowed=list(pool.map(call,range(40)))
    assert sum(allowed)==10 and db.used=={'global':10,'visitor:same':10}
    # This simulates transactional serialization; PostgreSQL advisory locks still need remote verification.

def test_cloud_sql_queries_scope_owner():
    store=object.__new__(storage.CloudStore);calls=[]
    class Con:
        def execute(self,sql,params=()):calls.append((sql,params));return Result()
    token=storage.visitor.set('visitor-test')
    try:
        with pytest.raises(Invalid):store.load(Con(),'task')
        with pytest.raises(Invalid):store.file(Con(),'file')
    finally:storage.visitor.reset(token)
    assert 'owner_id=%s FOR UPDATE' in calls[0][0] and calls[0][1]==('task','visitor-test')
    assert 'f.owner_id=%s AND t.owner_id=%s' in calls[1][0]
    assert calls[1][1]==('file','visitor-test','visitor-test')

def test_cloud_never_reads_local_env(monkeypatch):
    monkeypatch.setenv('SETTLEMENT_STORAGE','supabase');monkeypatch.setenv('DEEPSEEK_API_KEY','')
    def forbidden(*args,**kwargs):raise AssertionError('attempted reading local config')
    monkeypatch.setattr(Path,'read_text',forbidden)
    assert main.ai.settings()['key']==''

@pytest.mark.parametrize('failure',[False,True])
def test_storage_reservation_precedes_upload_and_failure_survives(failure):
    store=object.__new__(storage.CloudStore);store.bucket='test';events=[]
    class Con:
        def __init__(self,label):self.label=label
        def execute(self,sql,params=()):
            events.append((self.label,sql,params))
            return Result((0,))
    @contextmanager
    def connection():
        events.append(('reserve','begin'))
        yield Con('reserve')
        events.append(('reserve','commit'))
    def upload(method,path,**kwargs):
        events.append(('network',method,path))
        assert ('reserve','commit') in events
        if failure:raise storage.CloudUnavailable('test')
    store.connection=connection;store.storage=upload
    token=storage.visitor.set('owner')
    try:
        if failure:
            with pytest.raises(storage.CloudUnavailable):store.put_file(Con('outer'),'task',{'file_id':'file','kind':'internal','name':'a.csv'},b'a')
            assert not any(e[0]=='outer' for e in events)
        else:
            store.put_file(Con('outer'),'task',{'file_id':'file','kind':'internal','name':'a.csv'},b'a')
            assert any(e[0]=='outer' and "state='attached'" in e[1] for e in events)
        assert any(e[0]=='reserve' and e[1].startswith('INSERT INTO settlement.objects') for e in events)
    finally:storage.visitor.reset(token)

@pytest.mark.parametrize('failure',[False,True])
def test_cleanup_acknowledgement_before_database_deletion(failure):
    store=object.__new__(storage.CloudStore);store.bucket='test';events=[]
    class Con:
        def execute(self,sql,params=()):
            events.append(('sql',sql,params))
            if sql.startswith('SELECT id,path'):return Result(rows=[('file','owner/task/file')])
            if sql.startswith('SELECT 1'):return Result()
            return Result()
    @contextmanager
    def connection():yield Con()
    def remove(method,path,**kwargs):
        events.append(('network',method,path))
        assert kwargs['json']['prefixes']==['owner/task/file']
        if failure:raise storage.CloudUnavailable('failure')
    store.connection=connection;store.storage=remove
    token=storage.visitor.set('owner')
    try:assert store.cleanup('task') is (not failure)
    finally:storage.visitor.reset(token)
    deletes=[i for i,e in enumerate(events) if e[0]=='sql' and e[1].startswith('DELETE FROM settlement.objects')]
    assert bool(deletes) is (not failure)
    if not failure:assert deletes[0]>next(i for i,e in enumerate(events) if e[0]=='network')
    selection=next(e for e in events if e[0]=='sql' and e[1].startswith('SELECT id,path'))
    assert 'FOR UPDATE SKIP LOCKED' in selection[1]
    assert selection[2]==('task','owner')

def test_cloud_html_context_and_copy(cloud):
    app,a,b=cloud
    r=a.get('/')
    assert r.status_code==200
    assert '<body data-storage="supabase">' in r.text
    assert '在线体验空间' in r.text and '当前浏览器可访问自己的任务' in r.text
    assert '本地工作空间' not in r.text and '文件与对账记录保存在本机' not in r.text

def test_local_html_context_and_copy(local):
    r=local.get('/')
    assert r.status_code==200
    assert '<body data-storage="supabase">' not in r.text
    assert '本地工作空间' in r.text and '文件与对账记录保存在本机' in r.text
