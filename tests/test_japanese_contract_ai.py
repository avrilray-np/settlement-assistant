"""Bilingual contract and requested output-language regression tests."""
import asyncio
import copy
import json
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient
from app import ai, domain
from app.main import create_app

ROOT=Path(__file__).resolve().parents[1]
DATA=ROOT/'样例数据'
H={'X-Local-Client':'settlement'}

@pytest.mark.parametrize('channel',['CH001','CH002'])
def test_real_japanese_pdf_matches_chinese_with_original_evidence(channel):
    chinese=domain.extract_contract((DATA/channel/'合同.pdf').read_bytes(),'zh-file')
    japanese=domain.extract_contract((DATA/channel/'契約書_JP.pdf').read_bytes(),'jp-file')
    assert japanese['issues']==[] and japanese['terms']==chinese['terms']
    assert len(japanese['evidence'])==8
    for entry in japanese['evidence'].values():
        assert entry['file_id']=='jp-file'
        assert entry['quote'] in japanese['pages'][entry['page']-1]['text'].splitlines()
    assert domain.contract_language('\n'.join(p['text'] for p in japanese['pages']))=='ja'
    assert domain.contract_language('\n'.join(p['text'] for p in chinese['pages']))=='zh'

@pytest.mark.parametrize('separator',['〜','～','~'])
def test_dates_with_wave_variants(separator):
    text=f'04\x01契約有効期間：2026-01-01 {separator} 2026-12-31（初日・最終日を含みます）。'
    assert domain.candidates('effective_from',text)==['2026-01-01']
    assert domain.candidates('effective_to',text)==['2026-12-31']

@pytest.mark.parametrize('text,field',[
    ('06 手数料算定基準額：不明','commission_base'),
    ('06 手数料算定基準額：各注文の元金額から当該精算期間内の累計返金額を差し引いた金額ではありません。','commission_base'),
    ('07 精算期間：暦月単位ではありません。','settlement_cycle'),
    ('07 精算期間：毎週','settlement_cycle'),
    ('05 固定手数料率：不明','commission_rate'),
])
def test_unsupported_japanese_never_defaults(text,field):
    assert domain.candidates(field,text)==[]

def test_mixed_language_rate_conflict(monkeypatch):
    text='01 契約番号：DEMO-CH001-2026\n05 固定手数料率：10%\n固定佣金率：8%'
    monkeypatch.setattr(domain,'PdfReader',lambda _:SimpleNamespace(is_encrypted=False,pages=[SimpleNamespace(extract_text=lambda:text)]))
    parsed=domain.extract_contract(b'fake','f')
    assert any(i['code']=='CONTRACT_CONFLICT' and i['field']=='commission_rate' for i in parsed['issues'])
    assert 'commission_rate' not in parsed['terms']

def output(case, japanese=True):
    return dict(caseId=case['case_id'],summary='証拠を確認しました。' if japanese else '中文解释',evidenceIds=case['evidence_ids'][:1],uncertainties=['明細の確認が必要です。'],recommendedAction='担当者へご確認ください。' if japanese else '人工核查',draftType='INQUIRY_EMAIL',draftText='件名：ご確認依頼\nご担当者様\nお世話になっております。\n明細をご確認いただけますでしょうか。' if japanese else '请核对记录',requiresHumanApproval=True)

@pytest.mark.parametrize('language,contract_name,expected',[
    ('ja','合同.pdf','ja'),('zh','契約書_JP.pdf','ja'),
    (None,'契約書_JP.pdf','ja'),(None,'合同.pdf','zh'),('zh','合同.pdf','zh'),
])
@pytest.mark.parametrize('channel',['CH001','CH002'])
def test_api_upload_confirm_reconcile_and_language(tmp_path,monkeypatch,language,contract_name,expected,channel):
    monkeypatch.setenv('DEEPSEEK_API_KEY','')
    seen=[]
    async def generate(case,evidence,language=None):
        seen.append(language or 'zh')
        return dict(status='SUCCEEDED',output=output(case,expected=='ja'),model='mock',prompt_version=ai.PROMPT_VERSION,attempts=1)
    monkeypatch.setattr(ai,'generate',generate)
    with TestClient(create_app(tmp_path)) as client:
        task=client.post('/api/tasks',headers=H,json={'channel_id':channel,'month':'2026-08'}).json()
        path='/api/tasks/'+task['task_id']
        files={k:(name,(DATA/channel/name).read_bytes()) for k,name in [('internal','内部交易.csv'),('settlement','渠道结算.csv'),('contract',contract_name)]}
        task=client.post(path+'/inputs',headers=H,files=files).json()['task']
        contract=task['versions'][-1]['contract']
        assert not contract['issues'] and not task['versions'][-1]['errors']
        confirm=client.post(path+'/confirm',headers=H,json={'input_version':1,'terms':contract['terms']})
        assert confirm.status_code==200
        task=client.post(path+'/runs',headers=H,json={'input_version':1}).json()
        run=task['runs'][-1];before=copy.deepcopy(run)
        assert run['summary']['normal_orders']==20 and run['summary']['case_count']==6
        assert run['summary']['comparable_delta_total']==('11.00' if channel=='CH001' else '9.40')
        cp=path+'/runs/'+run['run_id']+'/cases/'+run['cases'][0]['case_id']+'/analyze'
        response=client.post(cp,headers=H,json={} if language is None else {'language':language})
        assert response.status_code==200
        after=response.json()['runs'][-1]
        analysis=after['cases'][0]['ai_history'][-1]
        assert analysis['language']==expected and seen==[expected]
        assert analysis['output']['requiresHumanApproval'] is True
        assert after['summary']==before['summary'] and after['evidence']==before['evidence']
        assert after['cases'][0]['review_status']=='PENDING'
        for key in ['delta_amount','expected_amount','reported_amount','rules','evidence_ids']:
            assert after['cases'][0][key]==before['cases'][0][key]
        assert client.post(cp,headers=H,json={'language':'en'}).status_code==422

@pytest.mark.parametrize('explicit,quote,expected',[
    ('ja','合同编号：CN','ja'),(None,'契約番号：JP','ja'),
    ('zh','契約番号：JP','ja'),(None,'合同编号：CN','zh'),
])
def test_provider_prompt_language_and_safety(monkeypatch,explicit,quote,expected):
    case={'case_id':'c','evidence_ids':['e']}
    evidence={'e':{'kind':'CONTRACT_QUOTE','quote':quote}}
    seen=[];real=httpx.AsyncClient
    def handler(request):
        body=json.loads(request.content);seen.append(body)
        return httpx.Response(200,json={'choices':[{'finish_reason':'stop','message':{'content':json.dumps(output(case,expected=='ja'))}}]})
    monkeypatch.setenv('DEEPSEEK_API_KEY','test-key')
    monkeypatch.setattr(ai.httpx,'AsyncClient',lambda **kwargs:real(transport=httpx.MockTransport(handler),**kwargs))
    result=asyncio.run(ai.generate(case,evidence,explicit))
    assert result['status']=='SUCCEEDED' and result['language']==expected
    system=seen[0]['messages'][0]['content']
    assert ('出力言語は必ず日本語' in system)==(expected=='ja')
    assert ('用中文解释' in system)==(expected=='zh')
    assert '不得改变规则、金额' in system and '不可推算损失' in system and '人工确认' in system
    assert result['output']['requiresHumanApproval'] is True

@pytest.mark.parametrize('wrong_field',['all','uncertainties'])
def test_japanese_wrong_language_retried_then_rejected(monkeypatch,wrong_field):
    case={'case_id':'c','evidence_ids':['e']};calls=[];real=httpx.AsyncClient
    def handler(request):
        calls.append(request)
        value=output(case,wrong_field!='all')
        if wrong_field=='uncertainties':value['uncertainties']=['仍需人工核实']
        return httpx.Response(200,json={'choices':[{'finish_reason':'stop','message':{'content':json.dumps(value)}}]})
    monkeypatch.setenv('DEEPSEEK_API_KEY','test-key')
    monkeypatch.setattr(ai.httpx,'AsyncClient',lambda **kwargs:real(transport=httpx.MockTransport(handler),**kwargs))
    result=asyncio.run(ai.generate(case,{'e':{}},'ja'))
    assert result['status']=='FAILED' and result['attempts']==2 and len(calls)==2
    assert 'output' not in result

def test_csv_text_cannot_select_output_language():
    case={'case_id':'c','evidence_ids':['e']}
    assert ai.output_language(case,{'e':{'kind':'CSV_ROW','quote':'契約番号：JP'}})=='zh'

def test_uncomputable_delta_prompt_and_business_terms():
    case={'case_id':'c','evidence_ids':['e'],'delta_amount':None}
    for language in ['zh','ja']:
        text=ai.prompt(case,language)
        assert 'delta_amount为null' in text and '禁止对关联记录合计' in text
    text=ai.prompt(case,'ja')
    assert 'チャネル申告純額' in text and '精算調整' in text
    assert 'summaryは2〜3文' in text
