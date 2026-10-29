import os,sys,tempfile,json,re
from pathlib import Path
ROOT=Path('/Users/avril/Documents/Codex/settlement-assistant')
sys.path.insert(0,str(ROOT))
checks=[]
def check(label,value):
 assert value,label
 checks.append(label)
with tempfile.TemporaryDirectory(prefix='jp-independent-') as temp:
 os.environ['SETTLEMENT_DATA_DIR']=temp
 os.environ.pop('SETTLEMENT_STORAGE',None)
 os.environ.pop('VERCEL',None)
 from app.main import create_app
 from app import japanese
 from fastapi.testclient import TestClient
 with TestClient(create_app(temp)) as c:
  zh=c.get('/');jp=c.get('/jp');slash=c.get('/jp/');js=c.get('/static/app-jp.js');original=c.get('/static/app.js')
  check('root Chinese page preserved byte for byte',zh.content==(ROOT/'app/static/index.html').read_bytes())
  check('root Chinese JS preserved byte for byte',original.content==(ROOT/'app/static/app.js').read_bytes())
  check('JP and trailing slash status and equality',jp.status_code==slash.status_code==200 and jp.text==slash.text)
  check('JP HTML lang/title/script/home URL',all(s in jp.text for s in ['lang="ja"','精算アシスタント · 照合ワークスペース','src="/static/app-jp.js"','href="/jp"']))
  check('JP JS correct response MIME',js.status_code==200 and js.headers['content-type'].startswith('text/javascript'))
  check('JP no Chinese shell labels',not any(s in jp.text for s in ['结算助手','对账任务','工作空间','案件证据','金额计算']))
  check('no English route or toggle',c.get('/en').status_code==404 and not re.search('language-switch|lang-switch|切换|切替',jp.text+js.text))
  check('cloud Japanese shell derived without remote',all(x in japanese.page(True) for x in ['data-storage="supabase"','オンライン体験環境','このブラウザで自分のタスクを確認できます']))
  check('JS source generation deterministic',js.text==japanese.javascript())
  for error in japanese.ERROR_TEXT:check('preserved client validation: '+error,error in js.text)
  err=c.get('/api/tasks/missing')
  check('API error unchanged Chinese',err.status_code==400 and err.json()['message']=='任务不存在。')
  created=c.post('/api/tasks',headers={'X-Local-Client':'settlement'},json={'channel_id':'渠道结算中文数据','month':'2026-08'})
  check('temporary task Chinese data preserved',created.status_code==200 and created.json()['channel_id']=='渠道结算中文数据')
  check('temporary task list data preserved',c.get('/api/tasks').json()[0]['channel_id']=='渠道结算中文数据')
  Path('/private/tmp/jp-app.js').write_text(js.text)
 Path('/private/tmp/jp-http-results.json').write_text(json.dumps(checks,ensure_ascii=False,indent=2))
print(f'{len(checks)} independent HTTP/source checks passed')
