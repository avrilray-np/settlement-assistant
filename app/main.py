"""Settlement API with local SQLite or visitor-isolated Supabase storage."""
import copy
from . import ai
from . import japanese
from .storage import LocalStore, CloudStore, CloudUnavailable, visitor
from .security import BodyLimitMiddleware, session, COOKIE, MAX_AGE, MAX_UPLOAD, MAX_REQUEST
import hashlib
import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal, Optional
from urllib.parse import urlparse
from fastapi import FastAPI, UploadFile, File, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from .domain import Invalid, uid, period, parse_csv, extract_contract, validate_confirmation, reconcile, RULE_VERSION, FIELDS, candidates, contract_language

ROOT=Path(__file__).resolve().parents[1]
MAX_FILE=MAX_UPLOAD
def now():return datetime.now(timezone.utc).isoformat()
def encode(x):return json.dumps(x,ensure_ascii=False)

def create_app(data_dir=None):
    cloud = data_dir is None and os.environ.get('SETTLEMENT_STORAGE') == 'supabase'
    if os.environ.get('VERCEL') and not cloud:
        raise RuntimeError('Vercel 必须配置云端存储。')
    store = CloudStore() if cloud else LocalStore(data_dir or os.environ.get('SETTLEMENT_DATA_DIR',ROOT/'data'))
    connection = store.connection
    app=FastAPI(title='结算助手',docs_url=None,redoc_url=None)
    app.state.db=store.db
    app.state.store=store
    def load(con,tid,include_deleted=False):
        t=store.load(con,tid)
        if t.get('deleted_at') and not include_deleted:raise Invalid('任务不存在。')
        return t
    def save(con,t):
        t['updated_at']=now();store.save(con,t)
    def audit(t,action,**details):t['audit'].append(dict(event_id=uid('event'),action=action,timestamp=now(),actor='体验访客' if cloud else '本地操作人',**details))
    def version(t,v=None):
        if not t['versions']:raise Invalid('请先上传三个文件。')
        return t['versions'][-1] if v is None else next((x for x in t['versions'] if x['input_version']==v),None)
    def status(t):
        if not t['versions']:return 'DRAFT'
        v=version(t)
        if v['errors'] or not v['contract'].get('confirmed'):return 'NEEDS_INPUT'
        current=[r for r in t['runs'] if r['input_version']==v['input_version']]
        if not current:return 'READY'
        last=current[-1]
        return 'REVIEWED' if (all(c.get('review_status','PENDING')!='PENDING' for c in last['cases']) if last['cases'] else last.get('reviewed',False)) else 'RECONCILED'
    def public(t):
        t=copy.deepcopy(t);t['status']=status(t)
        for v in t['versions']:
            v['counts']={k:len(v[k]) for k in ['internal','settlement']}
            v['preview']={k:v[k][:5] for k in ['internal','settlement']}
            del v['internal'];del v['settlement']
        return t
    @app.exception_handler(Invalid)
    async def invalid_handler(request,exc):return JSONResponse(status_code=400,content=dict(message=str(exc),details=exc.details))
    @app.exception_handler(CloudUnavailable)
    async def cloud_error(request,exc):return JSONResponse(status_code=503,content={'message':str(exc)})
    @app.middleware('http')
    async def local_only(request:Request,call_next):
        host=request.url.hostname
        allowed = {'127.0.0.1','localhost','::1','testserver'}
        if cloud:
            allowed = {h.strip() for h in os.environ.get('SETTLEMENT_ALLOWED_HOSTS','').split(',') if h.strip()}
            allowed.update(os.environ[k] for k in ['VERCEL_URL','VERCEL_PROJECT_PRODUCTION_URL'] if os.environ.get(k))
            if os.environ.get('SETTLEMENT_CLOUD_LOCAL') == '1':allowed.update(['127.0.0.1','localhost','testserver'])
        if host not in allowed:return JSONResponse(status_code=403,content={'message':'不允许通过此地址访问。' if cloud else '仅允许本机访问。'})
        origin=request.headers.get('origin')
        if origin and (urlparse(origin).netloc!=request.headers.get('host') or urlparse(origin).scheme not in ['http','https']):return JSONResponse(status_code=403,content={'message':'不允许跨站请求。'})
        if request.method in ['POST','PUT','PATCH','DELETE'] and request.headers.get('x-local-client')!='settlement':return JSONResponse(status_code=403,content={'message':'请从应用页面操作。'})
        try:length=int(request.headers.get('content-length','0'))
        except ValueError:length=MAX_FILE*4
        if length>MAX_REQUEST:return JSONResponse(status_code=413,content={'message':'上传总大小超过限制。'})
        token = None
        cookie = None
        if cloud:
            owner,cookie=session(request.cookies.get(COOKIE),os.environ['SETTLEMENT_SESSION_SECRET'])
            token=visitor.set(owner)
        try:
            response=await call_next(request)
        finally:
            if token is not None:visitor.reset(token)
        if cloud and request.cookies.get(COOKIE)!=cookie:
            response.set_cookie(COOKIE,cookie,max_age=MAX_AGE,httponly=True,samesite='lax',secure=not (os.environ.get('SETTLEMENT_CLOUD_LOCAL')=='1' and host in ['localhost','127.0.0.1','testserver']))
        response.headers['X-Content-Type-Options']='nosniff';response.headers['Cache-Control']='no-store'
        response.headers['Content-Security-Policy']="default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; object-src 'none'; frame-ancestors 'none'"
        return response
    class TaskInput(BaseModel):
        channel_id:str=Field(min_length=1,max_length=80)
        month:str
    class Confirmation(BaseModel):
        input_version:int
        terms:dict
        evidence:dict=Field(default_factory=dict)
        reason:str=''
    class RunInput(BaseModel):
        input_version:int
    @app.get('/api/health')
    def health():return {'status':'ok','stage':1}
    @app.get('/api/tasks')
    def list_tasks(channel_id:str="",month:str=""):
        store.cleanup()
        with connection() as con:tasks=store.list(con)
        tasks=[t for t in tasks if (not channel_id.strip() or t['channel_id']==channel_id.strip()) and (not month or t['period_start'][:7]==month)]
        return [dict(editable=not t['versions'],task_id=t['task_id'],channel_id=t['channel_id'],period_start=t['period_start'],created_at=t['created_at'],updated_at=t['updated_at'],status=status(t)) for t in sorted(tasks,key=lambda t:t['updated_at'],reverse=True)]
    @app.post('/api/tasks')
    def create_task(body:TaskInput):
        t=dict(task_id=uid('task'),**period(body.channel_id,body.month),created_at=now(),updated_at=now(),versions=[],runs=[],audit=[])
        audit(t,'TASK_CREATED')
        with connection() as con:save(con,t)
        return public(t)
    @app.patch('/api/tasks/{tid}')
    def edit_task(tid:str,body:TaskInput):
        with connection() as con:
            t=load(con,tid)
            if t['versions']:raise Invalid('已有上传资料，不能修改渠道或月份。请新建任务。')
            before={k:t[k] for k in ['channel_id','period_start','period_end']}
            t.update(period(body.channel_id,body.month));audit(t,'TASK_UPDATED',before=before);save(con,t)
            return public(t)
    @app.delete('/api/tasks/{tid}')
    def delete_task(tid:str):
        with connection() as con:
            load(con,tid,True)
            store.delete(con,tid)
        cleaned=store.cleanup(tid)
        return {'deleted':True,'files_cleanup_pending':not cleaned}
    def match_evidence(contract,terms):
        from decimal import Decimal, InvalidOperation
        evidence={}
        for field in FIELDS:
            value=str(terms.get(field,'' )).strip()
            for page in contract['pages']:
                for line in page['text'].splitlines():
                    values=candidates(field,line)
                    try:matched=any(Decimal(value)==Decimal(x) for x in values) if field=='commission_rate' else value in values
                    except InvalidOperation:matched=False
                    if matched:
                        evidence[field]=dict(file_id=contract['file_id'],page=page['page'],quote=line)
                        break
                if field in evidence:break
        return evidence
    @app.post('/api/tasks/{tid}/match-contract')
    def match_contract(tid:str,body:Confirmation):
        with connection() as con:
            t=load(con,tid);v=version(t)
            if body.input_version!=v['input_version']:raise Invalid('输入版本已更新，请刷新。')
            evidence=match_evidence(v['contract'],body.terms)
            return dict(evidence=evidence,unmatched=[f for f in FIELDS if f not in evidence])
    @app.get('/api/tasks/{tid}')
    def get_task(tid:str):
        with connection() as con:return public(load(con,tid))
    @app.post('/api/tasks/{tid}/inputs')
    async def upload(tid:str,internal:UploadFile=File(...),settlement:UploadFile=File(...),contract:UploadFile=File(...)):
        contents={};metadata={}
        for kind,upload in [('internal',internal),('settlement',settlement),('contract',contract)]:
            data=await upload.read(MAX_FILE+1);await upload.close()
            if not data or len(data)>MAX_FILE:raise Invalid('每个文件不能为空，三个文件合计不能超过 4 MB。')
            suffix='.pdf' if kind=='contract' else '.csv'
            if not (upload.filename or '').lower().endswith(suffix):raise Invalid(f'{kind} 文件须为 {suffix} 格式。')
            contents[kind]=data;metadata[kind]=dict(file_id=uid('file'),kind=kind,name=Path(upload.filename).name[:200],sha256=hashlib.sha256(data).hexdigest())
        if sum(map(len,contents.values()))>MAX_UPLOAD:raise Invalid('三个文件合计不能超过 4 MB。')
        with connection() as con:
            t=load(con,tid)
            if t['versions'] and all(version(t)['files'][k]['sha256']==metadata[k]['sha256'] for k in metadata):
                return dict(task=public(t),unchanged=True)
            ir,ie=parse_csv(contents['internal'],'internal',t,metadata['internal']['file_id'])
            sr,se=parse_csv(contents['settlement'],'settlement',t,metadata['settlement']['file_id'])
            parsed=extract_contract(contents['contract'],metadata['contract']['file_id'])
            v=dict(input_version=len(t['versions'])+1,created_at=now(),files=metadata,internal=ir,settlement=sr,errors=ie+se,contract=parsed)
            t['versions'].append(v)
            for k,m in metadata.items():store.put_file(con,tid,m,contents[k])
            audit(t,'INPUT_UPLOADED',input_version=v['input_version'],file_hashes={k:m['sha256'] for k,m in metadata.items()});save(con,t)
        return dict(task=public(t),unchanged=False)
    @app.post('/api/tasks/{tid}/confirm')
    def confirm(tid:str,body:Confirmation):
        with connection() as con:
            t=load(con,tid);v=version(t)
            if body.input_version!=v['input_version']:raise Invalid('输入版本已更新，请刷新后确认。')
            if v['errors']:raise Invalid('请先修正CSV输入错误。')
            terms={f:str(body.terms.get(f,'')).strip() for f in FIELDS}
            body.evidence=body.evidence or match_evidence(v['contract'],terms)
            validate_confirmation(v['contract'],terms,body.evidence,t)
            evidence={f:dict(file_id=v['contract']['file_id'],page=body.evidence[f]['page'],quote=body.evidence[f]['quote']) for f in FIELDS}
            old=v['contract'].get('confirmed_terms')
            if old==terms and v['contract'].get('confirmed_evidence')==evidence:return public(t)
            changed=terms!=v['contract']['terms'] or evidence!=v['contract']['evidence']
            if (old is not None or changed) and not body.reason.strip():raise Invalid('修改提取字段或已确认条款时，请填写理由。')
            if old is not None:
                v=copy.deepcopy(v);v['input_version']=len(t['versions'])+1;v['created_at']=now();t['versions'].append(v)
            v['contract'].update(confirmed=True,confirmed_terms=terms,confirmed_evidence=evidence,confirmed_at=now(),confirmed_by='体验访客' if cloud else '本地操作人',reason=body.reason.strip())
            audit(t,'CONTRACT_CONFIRMED',input_version=v['input_version'],before=old,after=terms,reason=body.reason.strip());save(con,t)
            return public(t)
    @app.post('/api/tasks/{tid}/runs')
    def run(tid:str,body:RunInput):
        with connection() as con:
            t=load(con,tid);v=version(t)
            if body.input_version!=v['input_version']:raise Invalid('输入版本已更新，请刷新后运行。')
            if v['errors'] or not v['contract'].get('confirmed'):raise Invalid('输入校验及合同确认完成后才能运行对账。')
            rid=uid('run');result=reconcile(v['internal'],v['settlement'],v['contract'],rid)
            t['runs'].append(dict(run_id=rid,input_version=v['input_version'],created_at=now(),**result));audit(t,'RECONCILIATION_RUN',input_version=v['input_version'],run_id=rid,rule_version=RULE_VERSION);save(con,t)
            return public(t)
    class ReviewInput(BaseModel):
        status:str
        revision:int=0
        analysis_id:str=''
        recommended_action:str=Field(default='',max_length=12000)
        draft_text:str=Field(default='',max_length=12000)
        draft_type:str='INQUIRY_EMAIL'
        reason:str=Field(default='',max_length=4000)
    def current_run(t,rid):
        if not t['runs'] or t['runs'][-1]['run_id']!=rid or t['runs'][-1]['input_version']!=version(t)['input_version']:
            raise Invalid('只能处理当前输入的最近一次对账，历史记录仅供查看。')
        return t['runs'][-1]
    def case_in(run,cid):
        case=next((c for c in run['cases'] if c['case_id']==cid),None)
        if case is None:raise Invalid('案件不存在。')
        return case
    @app.get('/api/ai/config')
    def ai_config():
        config=ai.settings()
        return dict(configured=bool(config['key']),provider='DeepSeek',model=config['model'])
    class AnalysisInput(BaseModel):
        language:Literal['zh','ja']='zh'
    @app.post('/api/tasks/{tid}/runs/{rid}/cases/{cid}/analyze')
    async def analyze(tid:str,rid:str,cid:str,body:Optional[AnalysisInput]=None):
        with connection() as con:
            t=load(con,tid);run=current_run(t,rid);case=case_in(run,cid)
            if case.get('review_status','PENDING')!='PENDING':raise Invalid('案件已完成人工处理，请保留当前建议与处理记录。')
            revision=len(case.get('ai_history',[]));review_revision=len(case.get('review_history',[]))
            snapshot=copy.deepcopy(case);evidence=copy.deepcopy(run['evidence'])
            text='\n'.join(p['text'] for p in version(t)['contract']['pages'])
            language='ja' if (body and body.language=='ja') or contract_language(text)=='ja' else 'zh'
        if ai.settings()['key']:store.claim_ai()
        # Keep legacy Chinese integrations and two-argument adapters compatible.
        result=await ai.generate(snapshot,evidence,language='ja') if language=='ja' else await ai.generate(snapshot,evidence)
        if result['status']=='SUCCEEDED':ai.validate_output(result['output'],snapshot)
        with connection() as con:
            t=load(con,tid);run=current_run(t,rid);case=case_in(run,cid)
            if len(case.get('ai_history',[]))!=revision or len(case.get('review_history',[]))!=review_revision:raise Invalid('案件已被更新，请刷新查看最新记录。')
            result.update(analysis_id=uid('analysis'),created_at=now(),language=language)
            case.setdefault('ai_history',[]).append(result)
            audit(t,'AI_ANALYZED',run_id=rid,case_id=cid,input_version=run['input_version'],analysis_id=result['analysis_id'],status=result['status'],model=result['model'],prompt_version=result['prompt_version'],attempts=result['attempts']);save(con,t)
            return public(t)
    @app.post('/api/tasks/{tid}/runs/{rid}/cases/{cid}/review')
    def review(tid:str,rid:str,cid:str,body:ReviewInput):
        with connection() as con:
            t=load(con,tid);run=current_run(t,rid);case=case_in(run,cid)
            history=case.setdefault('review_history',[])
            if len(history)!=body.revision:raise Invalid('处理记录已更新，请刷新后重试。')
            if body.status not in ['ACCEPTED','MODIFIED_ACCEPTED','REJECTED']:raise Invalid('处理类型无效。')
            latest=case.get('ai_history',[])[-1] if case.get('ai_history') else None
            if body.analysis_id!=(latest['analysis_id'] if latest else ''):raise Invalid('AI建议已更新，请刷新后处理。')
            output=latest.get('output') if latest and latest['status']=='SUCCEEDED' else None
            if (history or body.status in ['MODIFIED_ACCEPTED','REJECTED']) and not body.reason.strip():raise Invalid('修改或驳回时请填写理由。')
            if body.status in ['ACCEPTED','REJECTED'] and not output:raise Invalid('没有有效AI建议，请填写人工建议后保存。')
            action=body.recommended_action.strip();draft=body.draft_text.strip();dtype=body.draft_type
            if body.status=='ACCEPTED':action=output['recommendedAction'];draft=output['draftText'];dtype=output['draftType']
            if body.status=='MODIFIED_ACCEPTED' and (not action or not draft):raise Invalid('请填写建议动作和沟通草稿。')
            if dtype not in ['INQUIRY_EMAIL','ADJUSTMENT_REQUEST']:raise Invalid('草稿类型无效。')
            decision=dict(review_id=uid('review'),status=body.status,analysis_id=body.analysis_id,recommended_action=action,draft_text=draft,draft_type=dtype,reason=body.reason.strip(),created_at=now(),actor='体验访客' if cloud else '本地操作人')
            before=copy.deepcopy(case.get('review'));history.append(decision);case['review']=decision;case['review_status']=body.status
            for item in run['results']:
                if item.get('case_id')==cid:item['review_status']=body.status
            audit(t,'CASE_REVIEWED',run_id=rid,case_id=cid,input_version=run['input_version'],before=before,after=decision,reason=decision['reason']);save(con,t)
            return public(t)
    @app.post('/api/tasks/{tid}/runs/{rid}/review-empty')
    def review_empty(tid:str,rid:str):
        with connection() as con:
            t=load(con,tid);run=current_run(t,rid)
            if run['cases']:raise Invalid('请逐个处理异常案件。')
            if not run.get('reviewed'):
                run['reviewed']=True;audit(t,'RUN_REVIEWED',run_id=rid,input_version=run['input_version']);save(con,t)
            return public(t)
    @app.get('/api/files/{fid}')
    def file(fid:str):
        with connection() as con:r=store.file(con,fid)
        return Response(content=r['content'],media_type='application/pdf' if r['kind']=='contract' else 'text/csv; charset=utf-8',headers={'Content-Disposition':f'inline; filename="{fid}.'+('pdf' if r['kind']=='contract' else 'csv')+'"'})
    @app.get('/api/tasks/{tid}/export')
    def export(tid:str):
        with connection() as con:t=load(con,tid)
        return Response(encode(t),media_type='application/json',headers={'Content-Disposition':f'attachment; filename="{tid}.json"'})
    @app.get('/')
    def index():
        if cloud:
            html=(ROOT/'app/static/index.html').read_text()
            html=html.replace('<body>','<body data-storage="supabase">').replace('本地工作空间','在线体验空间').replace('文件与对账记录保存在本机','当前浏览器可访问自己的任务')
            return HTMLResponse(html)
        return FileResponse(ROOT/'app/static/index.html')
    @app.get('/jp', response_class=HTMLResponse)
    @app.get('/jp/', response_class=HTMLResponse, include_in_schema=False)
    def japanese_index():
        return japanese.page(cloud)
    @app.get('/static/app-jp.js', include_in_schema=False)
    def japanese_script():
        return Response(japanese.javascript(), media_type='text/javascript; charset=utf-8')
    app.mount('/static',StaticFiles(directory=ROOT/'app/static'),name='static')
    app.add_middleware(BodyLimitMiddleware)
    return app

app=create_app()
