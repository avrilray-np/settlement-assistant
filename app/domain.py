"""Deterministic input validation, contract evidence and reconciliation."""
import calendar
import csv
import hashlib
import io
import re
import unicodedata
import uuid
from collections import defaultdict
from datetime import date
from decimal import Decimal, ROUND_HALF_UP
from pypdf import PdfReader

RULE_VERSION = '1.0.0'
INTERNAL = 'channel_id order_id order_date currency gross_amount refund_amount'.split()
SETTLEMENT = 'settlement_id channel_id order_id period_start period_end currency gross_amount refund_amount commission_rate commission_amount net_amount'.split()
FIELDS = 'contract_id channel_id currency effective_from effective_to commission_rate commission_base settlement_cycle'.split()
LABELS = {'R01':'订单缺失','R02':'疑似重复结算','R03':'费率不符','R04':'退款未扣或少扣','R05':'金额不符'}

class Invalid(ValueError):
    def __init__(self, message, details=None):
        super().__init__(message)
        self.details = details or []

def uid(prefix): return prefix + '_' + uuid.uuid4().hex
def compact(s): return re.sub(r'\s+', '', s)
def amount(cents): return f'{Decimal(cents)/100:.2f}'
def cents(text): return int(Decimal(text)*100)
def commission(base, rate): return int((Decimal(base)*Decimal(rate)).quantize(Decimal('1'), rounding=ROUND_HALF_UP))
def expected(row, rate):
    base = cents(row['gross_amount']) - cents(row['refund_amount'])
    fee = commission(base, rate)
    return base, fee, base-fee

def period(channel, month):
    channel = channel.strip()
    if not channel or len(channel)>80: raise Invalid('渠道编号不能为空，且不得超过80个字符。')
    if not re.fullmatch(r'\d{4}-\d{2}', month): raise Invalid('月份格式应为 YYYY-MM。')
    try:
        year, m = map(int, month.split('-'))
        start = date(year,m,1); end = date(year,m,calendar.monthrange(year,m)[1])
    except ValueError: raise Invalid('结算月份无效。')
    return dict(channel_id=channel, period_start=start.isoformat(), period_end=end.isoformat(), currency='CNY')

def parse_csv(content, kind, task, file_id):
    errors=[]; rows=[]; headers=INTERNAL if kind=='internal' else SETTLEMENT
    def err(code, row, field, message):
        errors.append(dict(code=code,file_id=file_id,kind=kind,record=row,field=field,message=message))
    try: text=content.decode('utf-8-sig')
    except UnicodeDecodeError:
        err('ENCODING',None,None,'请保存为 UTF-8 编码的 CSV。'); return rows, errors
    reader=csv.reader(io.StringIO(text,newline=''),strict=True)
    try:
        head=next(reader,[])
        if len(head)!=len(headers) or set(head)!=set(headers):
            err('HEADER',1,None,'列名须与模板一致，不得缺列、重名或多列。');return rows,errors
        seen=set()
        for record,values in enumerate(reader,2):
            if not values or all(not v.strip() for v in values): continue
            if record>10002:
                err('LIMIT',record,None,'单文件最多支持10000条记录。');break
            if len(values)!=len(head):
                err('ROW_WIDTH',record,None,'本行字段数量与表头不一致。');continue
            row={k:v.strip() for k,v in zip(head,values)}
            row.update(source_row_id=f'{file_id}:{record}',file_id=file_id,record=record)
            before=len(errors)
            for k in headers:
                if not row[k]:err('REQUIRED_FIELD',record,k,'字段不能为空。')
                elif len(row[k])>200:err('FIELD_LENGTH',record,k,'字段超过200字符。')
            for k in ['channel_id','currency']:
                if row[k] and row[k]!=task[k]:err('TASK_MISMATCH',record,k,'与任务设置不一致。')
            date_fields=['order_date'] if kind=='internal' else ['period_start','period_end']
            for k in date_fields:
                if not row[k]:continue
                try:
                    if not re.fullmatch(r'\d{4}-\d{2}-\d{2}',row[k]):raise ValueError()
                    date.fromisoformat(row[k])
                    valid=task['period_start']<=row[k]<=task['period_end'] if kind=='internal' else row[k]==task[k]
                    if not valid:err('PERIOD_MISMATCH',record,k,'日期不属于任务结算期间。')
                except ValueError:err('INVALID_DATE',record,k,'日期格式或日期值无效。')
            money_fields=['gross_amount','refund_amount']+(['commission_amount','net_amount'] if kind=='settlement' else [])
            for k in money_fields:
                if row[k] and not re.fullmatch(r'\d{1,12}(?:\.\d{1,2})?',row[k]):err('INVALID_AMOUNT',record,k,'金额须为非负数字、最多两位小数和12位整数。')
            if kind=='settlement' and row['commission_rate']:
                r=row['commission_rate']
                if not re.fullmatch(r'(?:\d|0?\.\d{1,6}|1\.0{1,6})',r) or not 0<=Decimal(r)<=1:
                    err('INVALID_RATE',record,'commission_rate','费率须在0至1之间，最多六位小数。')
            if len(errors)==before and cents(row['refund_amount'])>cents(row['gross_amount']):err('REFUND_EXCEEDS_GROSS',record,'refund_amount','退款不得超过原始金额。')
            if kind=='internal':
                key=(row['channel_id'],row['order_id'])
                if key in seen:err('INTERNAL_DUPLICATE',record,'order_id','内部交易存在重复订单，请先修正。')
                seen.add(key)
            rows.append(row)
        if not rows and not errors:err('EMPTY_DATA',None,None,'文件没有数据记录。')
    except csv.Error:
        err('CSV_SYNTAX',reader.line_num,None,'CSV引号或记录格式错误。')
    return rows,errors

def contract_text(text):
    # Match compatibility glyphs emitted by PDFs without changing evidence text.
    return re.sub(r'[\s\x00-\x1f\x7f]+', '', unicodedata.normalize('NFKC', text))

def contract_language(text):
    return 'ja' if re.search(r'(?:契約番号|チャネル番号|契約有効期間|固定手数料率)[：:]', contract_text(text)) else 'zh'

def candidates(field, text):
    s=contract_text(text)
    patterns={
      'contract_id':r'(?:合同编号|契約番号)[：:]([A-Za-z0-9_-]+)',
      'channel_id':r'(?:渠道编号|チャネル番号)[：:]([A-Za-z0-9_-]+)',
      'currency':r'(?:结算币种|精算通貨)[：:]([A-Z]{3})',
      'commission_rate':r'(?:佣金率[：:]?|固定手数料率[：:])(\d+(?:\.\d+)?)%',
    }
    if field in patterns:
        values=re.findall(patterns[field],s)
        return [format(Decimal(v)/100,'f') for v in values] if field=='commission_rate' else values
    if field in ['effective_from','effective_to']:
        pairs=re.findall(r'(?:合同有效期|契約有効期間)[：:](\d{4}-\d{2}-\d{2})(?:至|[〜~～])(\d{4}-\d{2}-\d{2})',s)
        return [x[0 if field=='effective_from' else 1] for x in pairs]
    if field=='commission_base':
        values=[]
        if '佣金计费基数为每笔订单原始金额减去本周期累计退款金额' in s:values.append('NET_AFTER_REFUND')
        if re.search(r'手数料算定基準額[：:]各注文の元金額から当該精算期間内の累計返金額を差し引いた金額(?:とします)?[。.]?$',s):values.append('NET_AFTER_REFUND')
        if re.search(r'(?:按退款前|按原始订单金额|按订单原始金额)计佣',s):values.append('GROSS')
        if re.search(r'手数料算定基準額[：:]各注文の元金額(?:とします)?[。.]?$',s):values.append('GROSS')
        return values
    if field=='settlement_cycle':return ['CALENDAR_MONTH'] if '结算周期为自然月' in s or re.search(r'精算期間[：:]暦月単位(?:[。.]?$|\(毎月1日から月末日まで[、,]初日[・·]最終日を含みます\)[。.]?$)',s) else []
    return []

def extract_contract(content,file_id):
    issues=[];pages=[];terms={};evidence={}
    try:
        pdf=PdfReader(io.BytesIO(content))
        if pdf.is_encrypted:raise Invalid('不支持加密PDF。')
        if len(pdf.pages)>30:raise Invalid('本版合同最多支持30页。')
        pages=[{'page':i+1,'text':p.extract_text() or ''} for i,p in enumerate(pdf.pages)]
        if not any(compact(p['text']) for p in pages):raise Invalid('未提取到文字，请上传文字型PDF。')
    except Exception as ex:
        msg=str(ex) if isinstance(ex,Invalid) else 'PDF无法读取，请检查文件是否损坏。'
        return dict(file_id=file_id,pages=pages,terms={},evidence={},issues=[dict(code='PDF_INVALID',field=None,message=msg)],confirmed=False)
    for f in FIELDS:
        found=[]
        for p in pages:
            for line in p['text'].splitlines():
                for value in candidates(f,line):found.append((value,p['page'],line))
        unique={v for v,_,_ in found}
        if len(unique)>1:
            issues.append(dict(code='CONTRACT_CONFLICT',field=f,message=f'{f} 存在冲突条款，需更换明确合同。'))
        elif not found:
            issues.append(dict(code='CONTRACT_MISSING',field=f,message=f'未识别到 {f} 的明确依据，请补充原文或更换合同。'))
        else:
            value,page,quote=found[0];terms[f]=value;evidence[f]=dict(file_id=file_id,page=page,quote=quote)
    return dict(file_id=file_id,pages=pages,terms=terms,evidence=evidence,issues=issues,confirmed=False)

def validate_confirmation(contract, terms, evidence, task):
    if any(x['code'] in ['PDF_INVALID','CONTRACT_CONFLICT'] for x in contract['issues']):raise Invalid('合同存在无效或冲突条款，不能确认。')
    for f in FIELDS:
        if not isinstance(terms.get(f),str) or not terms[f].strip():raise Invalid(f'请补全合同字段 {f}。')
        e=evidence.get(f,{})
        page=e.get('page');quote=e.get('quote','')
        if not isinstance(page,int) or not 1<=page<=len(contract['pages']) or not isinstance(quote,str) or not compact(quote):raise Invalid(f'{f} 缺少有效页码和原文。')
        if compact(quote) not in compact(contract['pages'][page-1]['text']):raise Invalid(f'{f} 引文不在指定原文页中。')
        values=candidates(f,quote)
        if f=='commission_rate':
            try: supported=any(Decimal(terms[f])==Decimal(v) for v in values)
            except Exception:supported=False
        else:supported=terms[f] in values
        if not supported:raise Invalid(f'{f} 的值与引用原文不符，或超出本版条款格式支持范围。')
    if terms['channel_id']!=task['channel_id'] or terms['currency']!='CNY':raise Invalid('合同渠道或币种与任务不一致。')
    try:
        start=date.fromisoformat(terms['effective_from']);end=date.fromisoformat(terms['effective_to'])
        if start>date.fromisoformat(task['period_start']) or end<date.fromisoformat(task['period_end']):raise ValueError()
    except ValueError:raise Invalid('合同有效期必须覆盖整个结算期间。')
    rate=terms['commission_rate']
    if not re.fullmatch(r'(?:\d|\d\.\d{1,6})',rate) or not 0<=Decimal(rate)<=1:raise Invalid('合同费率须为0至1、最多六位小数。')
    if terms['commission_base']!='NET_AFTER_REFUND' or terms['settlement_cycle']!='CALENDAR_MONTH':raise Invalid('本版仅支持退款后计佣、自然月结算。')

def reconcile(internal,settlement,contract,run_id):
    rate=contract['confirmed_terms']['commission_rate'];key=lambda r:(r['channel_id'],r['order_id'])
    ii={key(r):r for r in internal};ss=defaultdict(list);sid=defaultdict(list)
    for r in settlement:ss[key(r)].append(r);sid[r['settlement_id']].append(key(r))
    parent={k:k for k in set(ii)|set(ss)}
    def find(k):
        while parent[k]!=k:parent[k]=parent[parent[k]];k=parent[k]
        return k
    for keys in sid.values():
        for k in keys[1:]:parent[find(k)]=find(keys[0])
    groups=defaultdict(list)
    for k in sorted(parent):groups[find(k)].append(k)
    evidence={};contract_ids=[]
    for f,e in contract['confirmed_evidence'].items():
        eid=f'{run_id}:contract:{f}';contract_ids.append(eid)
        evidence[eid]=dict(evidence_id=eid,kind='CONTRACT_QUOTE',field=f,**e,value=contract['confirmed_terms'][f])
    results=[];cases=[]
    for keys in groups.values():
        ir=[ii[k] for k in keys if k in ii];sr=[r for k in keys for r in ss[k]]
        rules=[];checks=[];missing=[];delta=None;exp=None;rep=None;eids=[]
        for r in ir+sr:
            eid=f'{run_id}:row:{r["source_row_id"]}';eids.append(eid)
            evidence[eid]=dict(evidence_id=eid,kind='CSV_ROW',source='internal' if r in ir else 'settlement',row=r)
        duplicate=any(len(ss[k])>1 for k in keys) or any(len(sid[r['settlement_id']])>1 for r in sr)
        if duplicate:rules.append('R02')
        for k in keys:
            if k not in ii or not ss[k]:missing.append(dict(channel_id=k[0],order_id=k[1],direction='MISSING_IN_INTERNAL' if k not in ii else 'MISSING_IN_SETTLEMENT'))
        if missing:rules.append('R01')
        if not duplicate and not missing:
            i,s=ir[0],sr[0];base,fee,exp=expected(i,rate);rep=cents(s['net_amount']);delta=rep-exp
            if Decimal(s['commission_rate'])!=Decimal(rate):rules.append('R03')
            if cents(i['refund_amount'])-cents(s['refund_amount'])>1:rules.append('R04')
            pairs=[('GROSS',cents(s['gross_amount']),cents(i['gross_amount'])),('REFUND',cents(s['refund_amount']),cents(i['refund_amount'])),('COMMISSION',cents(s['commission_amount']),fee),('NET',rep,exp),('STATEMENT_ARITHMETIC',rep,cents(s['gross_amount'])-cents(s['refund_amount'])-cents(s['commission_amount']))]
            checks=[dict(code=c,reported=amount(a),expected=amount(b),difference=amount(a-b),failed=abs(a-b)>1) for c,a,b in pairs]
            if any(c['failed'] for c in checks):rules.append('R05')
            eid=f'{run_id}:calc:{len(results)+1}';eids.append(eid)
            evidence[eid]=dict(evidence_id=eid,kind='CALCULATION',run_id=run_id,rule_version=RULE_VERSION,base=amount(base),rate=rate,commission=amount(fee),expected_net=amount(exp),reported_net=amount(rep),delta=amount(delta),formula='基数=内部原始金额−内部退款；佣金=基数×合同费率（逐笔四舍五入到分）；净额=基数−佣金',input_evidence_ids=eids[:-1]+contract_ids)
        related_expected=sum(expected(r,rate)[2] for r in ir);related_reported=sum(cents(r['net_amount']) for r in sr)
        high=abs(delta)>=100000 if delta is not None else max(related_expected,related_reported)>=100000
        result=dict(order_ids=[k[1] for k in keys],keys=[list(k) for k in keys],rules=sorted(rules),rule_labels=[LABELS[r] for r in sorted(rules)],primary_rule=next((r for r in ['R02','R01','R04','R03','R05'] if r in rules),None),priority='HIGH' if high else 'NORMAL',evaluation_status='NOT_EVALUATED' if delta is None else 'EVALUATED',expected_amount=None if exp is None else amount(exp),reported_amount=None if rep is None else amount(rep),delta_amount=None if delta is None else amount(delta),related_expected_amount=amount(related_expected),related_reported_amount=amount(related_reported),checks=checks,check_codes=[c['code'] for c in checks if c['failed']],missing=missing,evidence_ids=eids+contract_ids,review_status='PENDING')
        results.append(result)
        if rules:result['case_id']=f'{run_id}:case:{len(cases)+1}';cases.append(result)
    total=lambda rows,f:amount(sum(cents(r[f]) for r in rows))
    summary=dict(internal_rows=len(internal),settlement_rows=len(settlement),normal_orders=sum(not r['rules'] for r in results),case_count=len(cases),not_evaluated_cases=sum(r['delta_amount'] is None for r in cases),comparable_delta_total=amount(sum(cents(r['delta_amount']) for r in results if r['delta_amount'] is not None)),exception_delta_total=amount(sum(cents(r['delta_amount']) for r in cases if r['delta_amount'] is not None)),internal_gross_total=total(internal,'gross_amount'),settlement_gross_total=total(settlement,'gross_amount'),settlement_net_total=total(settlement,'net_amount'),internal_expected_total=amount(sum(expected(r,rate)[2] for r in internal)))
    return dict(summary=summary,cases=cases,results=results,evidence=evidence,rule_version=RULE_VERSION)
