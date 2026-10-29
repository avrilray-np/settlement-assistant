"""Independent fixture audit; does not import generator or application code.
Run with Python 3 and pypdf installed. Reads fixtures, writes only audit report.
"""
from pathlib import Path
from decimal import Decimal as D, ROUND_HALF_UP
from collections import defaultdict, Counter
import csv, json, re
from pypdf import PdfReader
ROOT=Path(__file__).resolve().parents[1]; DATA=ROOT/'样例数据'
ANS=json.loads((ROOT/'测试/标准答案.json').read_text())
checks=[]
def check(name, condition, detail=''):
    checks.append((name,bool(condition),str(detail)))
def money(n): return format(n,'.2f')
def net(r,rate):
    b=D(r['gross_amount'])-D(r['refund_amount'])
    return b-(b*rate).quantize(D('.01'),rounding=ROUND_HALF_UP)
def read(folder,kind,task):
    path=DATA/folder/('内部交易.csv' if kind=='I' else '渠道结算.csv')
    with path.open(encoding='utf-8-sig',newline='') as f:
        reader=csv.DictReader(f); fields=reader.fieldnames; rows=list(reader)
    required=('channel_id order_id order_date currency gross_amount refund_amount' if kind=='I' else 'settlement_id channel_id order_id period_start period_end currency gross_amount refund_amount commission_rate commission_amount net_amount').split()
    if not fields or set(fields)!=set(required) or len(fields)!=len(required): return rows,'REQUIRED_FIELD'
    if not rows:return rows,'EMPTY_DATA'
    for r in rows:
        if any(r.get(k) is None or not r[k].strip() for k in required):return rows,'REQUIRED_FIELD'
        if r['channel_id']!=task['channel_id'] or r['currency']!=task['currency']:return rows,'TASK_MISMATCH'
        if kind=='S' and any(r[k]!=task[k] for k in ['period_start','period_end']):return rows,'PERIOD_MISMATCH'
        if kind=='I' and not task['period_start']<=r['order_date']<=task['period_end']:return rows,'PERIOD_MISMATCH'
        for k in ['gross_amount','refund_amount']+(['commission_amount','net_amount'] if kind=='S' else []):
            if not re.fullmatch(r'\d+(?:\.\d{1,2})?',r[k]):return rows,'INVALID_AMOUNT'
        if D(r['refund_amount'])>D(r['gross_amount']):return rows,'REFUND_EXCEEDS_GROSS'
        if kind=='S' and (not re.fullmatch(r'(?:\d+|\d*\.\d{1,6})',r['commission_rate']) or not 0<=D(r['commission_rate'])<=1):return rows,'INVALID_RATE'
    if kind=='I' and len({r['order_id'] for r in rows})!=len(rows):return rows,'INTERNAL_DUPLICATE'
    return rows,None
def calc(I,S,rate):
    key=lambda r:(r['channel_id'],r['order_id'])
    ii={key(r):r for r in I}; ss=defaultdict(list); ids=defaultdict(list)
    for r in S:ss[key(r)].append(r); ids[r['settlement_id']].append(key(r))
    keys=set(ii)|set(ss); adj={k:set() for k in keys}
    for vals in ids.values():
        for a in vals:adj[a].update(vals)
    groups=[]; seen=set()
    for k in sorted(keys):
        if k in seen:continue
        todo=[k]; group=set()
        while todo:
            q=todo.pop()
            if q in group:continue
            group.add(q); todo.extend(adj[q]-group)
        groups.append(group); seen.update(group)
    out=[]
    for group in groups:
        sr=[r for k in group for r in ss[k]]; ir=[ii[k] for k in group if k in ii]
        rules=[]; codes=[]; delta=None; direction=None
        duplicate=any(len(ss[k])>1 for k in group) or any(len(ids[r['settlement_id']])>1 for r in sr)
        missing=[k for k in group if k not in ii or not ss[k]]
        if duplicate:rules.append('R02')
        if missing:
            rules.append('R01'); direction='MISSING_IN_INTERNAL' if missing[0] not in ii else 'MISSING_IN_SETTLEMENT'
        if not duplicate and not missing:
            i,s=ir[0],sr[0]; expected=net(i,rate); b=D(i['gross_amount'])-D(i['refund_amount']); c=b-expected
            delta=D(s['net_amount'])-expected
            if D(s['commission_rate'])!=rate:rules.append('R03')
            if D(i['refund_amount'])-D(s['refund_amount'])>D('.01'):rules.append('R04')
            diffs={'GROSS':D(s['gross_amount'])-D(i['gross_amount']),'REFUND':D(s['refund_amount'])-D(i['refund_amount']),'COMMISSION':D(s['commission_amount'])-c,'NET':delta,'STATEMENT_ARITHMETIC':D(s['net_amount'])-(D(s['gross_amount'])-D(s['refund_amount'])-D(s['commission_amount']))}
            codes=[k for k,v in diffs.items() if abs(v)>D('.01')]
            if codes:rules.append('R05')
        high=abs(delta)>=1000 if delta is not None else max(sum((D(r['net_amount']) for r in sr),D(0)),sum((net(r,rate) for r in ir),D(0)))>=1000
        out.append(dict(order_ids=sorted(k[1] for k in group),rules=sorted(rules),check_codes=codes,delta_amount=None if delta is None else money(delta),direction=direction,priority='HIGH' if high else 'NORMAL',blocked=None))
    return out
pdfs={str(p.relative_to(DATA)):[p.extract_text() or '' for p in PdfReader(p).pages] for p in DATA.rglob('*.pdf')}
check('文件数量',len(list(DATA.rglob('*.csv')))==54 and len(pdfs)==4)
for ch,v in ANS['contracts'].items():
    pages=pdfs[v['file']]; fields=v['fields']
    for field,e in v['evidence_by_field'].items():
        check(f'{ch}合同证据/{field}',0<e['page']<=len(pages) and re.sub(r'\s','',e['quote']) in re.sub(r'\s','',pages[e['page']-1]))
    text=''.join(pages)
    for field in ['contract_id','channel_id','currency','effective_from','effective_to']:check(f'{ch}合同字段/{field}',fields[field] in text)
    rates=re.findall(r'佣金率[：:]?\s*(\d+(?:\.\d+)?)%',text)
    check(f'{ch}合同费率',len(rates)==1 and D(rates[0])/100==D(fields['commission_rate']))
    check(f'{ch}合同基数',fields['commission_base']=='NET_AFTER_REFUND' and '原始金额减去本周期累计退款金额' in text)
    check(f'{ch}合同周期',fields['settlement_cycle']=='CALENDAR_MONTH' and '结算周期为自然月' in text)
for ch,v in ANS['demo_tasks'].items():
    I,ei=read(ch,'I',v['task']); S,es=read(ch,'S',v['task']); check(ch+'输入',not ei and not es,(ei,es))
    out=calc(I,S,D(v['rate'])); cases=[r for r in out if r['rules']]
    check(ch+'正常订单集合',sorted(r['order_ids'][0] for r in out if not r['rules'])==sorted(v['normal_order_ids']))
    check(ch+'案件数',len(cases)==len(v['cases'])==6)
    for e in v['cases']:
        a=next((r for r in cases if r['order_ids']==e['order_ids']),{})
        for k,value in e.items():check(ch+'/'+e['order_ids'][0]+'/'+k,a.get(k)==value,(a.get(k),value))
    summary=dict(internal_rows=len(I),settlement_rows=len(S),normal_orders=len(out)-len(cases),case_count=len(cases),not_evaluated_cases=sum(r['delta_amount'] is None for r in cases),comparable_delta_total=money(sum((D(r['delta_amount']) for r in out if r['delta_amount'] is not None),D(0))))
    check(ch+'汇总',summary==v['summary'],summary)
for v in ANS['boundary_cases']:
    I,ei=read(v['folder'],'I',v['task']); S,es=read(v['folder'],'S',v['task']); blocked=ei or es
    text=''.join(pdfs[v['contract']]); rates=re.findall(r'佣金率[：:]?\s*(\d+(?:\.\d+)?)%',text)
    if len(set(rates))>1:blocked=blocked or 'CONTRACT_CONFLICT'
    elif '原始金额减去本周期累计退款金额' not in text:blocked=blocked or 'CONTRACT_MISSING_BASE'
    e=v['expected']; check(v['id']+'/阻断',blocked==e['blocked'],(blocked,e['blocked']))
    if not blocked:
        out=[r for r in calc(I,S,D(v['rate'])) if r['order_ids']!=['CONTROL']]
        check(v['id']+'/单组',len(out)==1)
        if len(out)==1:
            for k,value in e.items():check(v['id']+'/'+k,out[0].get(k)==value,(out[0].get(k),value))
    else:check(v['id']+'/阻断答案不含业务结论',e['rules']==[] and e['delta_amount'] is None)
# Additional independent in-memory chain exercises graph traversal, without altering fixtures.
I,S=[],[]
for order,settles in [('A',['S1']),('B',['S1','S2']),('C',['S2'])]:
    I.append(dict(channel_id='CH001',order_id=order,gross_amount='100.00',refund_amount='0.00'))
    for sid in settles:S.append(dict(I[-1],settlement_id=sid,commission_rate='.1',commission_amount='10.00',net_amount='90.00'))
chain=calc(I,S,D('.1')); check('独立计算器三键传递连通组',len(chain)==1 and chain[0]['order_ids']==['A','B','C'] and chain[0]['rules']==['R02'])
passed=sum(ok for _,ok,_ in checks); failed=len(checks)-passed
lines=['# 独立测试报告','',f'检查日期：2026-10-07。已通过 {passed} 项；未通过 {failed} 项。','', '独立核验直接读取原始 CSV、PDF 和标准答案，使用 Decimal 与逐笔 ROUND_HALF_UP 计算；未导入或复用样例生成器。该结果验证样例与答案的一致性，不表示产品已实现。','', '## 覆盖范围','', '- 54 个 CSV、4 个可提取文本的 PDF；两个渠道各 20 个正常订单、6 个异常案件及汇总。','- 25 个边界案例：输入阻断、五类规则、容差、半分舍入、双向缺失、编号复用、完全重复、高金额及零金额费率异常。','- 两份有效合同各 8 个字段及页码/原文证据；两个合同阻断样例。','- T17 验证两键关联组。三键传递连通组仅做独立计算器内存自检，现有文件样例未覆盖该传递链，也未覆盖重复组叠加缺失。','', '## 未执行及原因','', '- 产品 UI、AI 提取准确率、AI 失败与重试、人工审批持久化、版本变更（T18–T20）：产品尚未实现。','- PDF 视觉版式：由主实施者另行检查，本报告仅核验可提取文字和证据定位。','- source_row_id、运行证据对象、实际数据库主键与精确率/召回率：尚无产品运行结果，不能以此核验器的结果冒充。','- CSV 格式全部边界组合及真实业务准确率：当前固定样例非穷尽集合。','', '## 逐项结果','', '| 检查 | 结果 | 不通过详情 |','| --- | --- | --- |']
for name,ok,detail in checks:lines.append('| '+name+' | '+('通过' if ok else '未通过')+' | '+('' if ok else detail.replace('|','/'))+' |')
(ROOT/'测试/独立测试报告.md').write_text('\n'.join(lines)+'\n')
print(f'{passed} passed, {failed} failed')
for name,ok,detail in checks:
    if not ok:print(name,detail)
raise SystemExit(bool(failed))
