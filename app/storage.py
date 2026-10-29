# coding: utf-8
"""Transactional local repository and private Supabase repository.

Cloud objects are registered before upload. Unattached objects expire after two
hours; deletions remain queued until Storage acknowledges them. No public URLs.
"""
import json
import os
import re
import sqlite3
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from urllib.parse import quote, urlparse
import httpx
from .domain import Invalid

ROOT = Path(__file__).resolve().parents[1]
visitor = ContextVar('settlement_visitor', default=None)

class CloudUnavailable(Exception):
    pass

class LocalStore:
    cloud = False

    def __init__(self, directory):
        directory = Path(directory)
        directory.mkdir(parents=True, exist_ok=True)
        self.db = directory / 'settlement.sqlite3'
        with self.connection() as con:
            con.execute('CREATE TABLE IF NOT EXISTS tasks (id TEXT PRIMARY KEY, document TEXT NOT NULL)')
            con.execute('CREATE TABLE IF NOT EXISTS files (id TEXT PRIMARY KEY, task_id TEXT NOT NULL, name TEXT NOT NULL, kind TEXT NOT NULL, content BLOB NOT NULL)')

    @contextmanager
    def connection(self):
        con = sqlite3.connect(self.db, timeout=10)
        con.row_factory = sqlite3.Row
        try:
            con.execute('BEGIN IMMEDIATE')
            yield con
            con.commit()
        except Exception:
            con.rollback()
            raise
        finally:
            con.close()

    def load(self, con, tid):
        row = con.execute('SELECT document FROM tasks WHERE id=?', (tid,)).fetchone()
        if row is None:
            raise Invalid('任务不存在。')
        return json.loads(row[0])

    def save(self, con, task):
        con.execute('INSERT OR REPLACE INTO tasks VALUES (?,?)', (task['task_id'], json.dumps(task, ensure_ascii=False)))

    def list(self, con):
        return [json.loads(r[0]) for r in con.execute('SELECT document FROM tasks')]

    def put_file(self, con, tid, meta, content):
        con.execute('INSERT INTO files VALUES (?,?,?,?,?)', (meta['file_id'], tid, meta['name'], meta['kind'], content))

    def file(self, con, fid):
        row = con.execute('SELECT * FROM files WHERE id=?', (fid,)).fetchone()
        if row is None:
            raise Invalid('文件不存在。')
        self.load(con, row['task_id'])
        return dict(row)

    def delete(self, con, tid):
        self.load(con, tid)
        con.execute('DELETE FROM files WHERE task_id=?', (tid,))
        con.execute('DELETE FROM tasks WHERE id=?', (tid,))

    def cleanup(self, tid=None):
        return True

    def claim_ai(self):
        pass


def cloud_config():
    required = ['SUPABASE_URL', 'SUPABASE_SERVICE_ROLE_KEY', 'SUPABASE_DB_HOST', 'SUPABASE_DB_PASSWORD', 'SUPABASE_DB_USER', 'SETTLEMENT_SESSION_SECRET']
    if any(not os.environ.get(k, '').strip() for k in required):
        raise RuntimeError('云端连接配置不完整。')
    if len(os.environ['SETTLEMENT_SESSION_SECRET']) < 32:
        raise RuntimeError('访客会话配置不完整。')
    url = urlparse(os.environ['SUPABASE_URL'])
    if url.scheme != 'https' or not re.fullmatch(r'[a-z0-9]+\.supabase\.co', url.netloc) or url.path not in ['', '/']:
        raise RuntimeError('Supabase 地址格式不正确。')
    cert = Path(os.environ.get('SUPABASE_SSL_ROOT_CERT', 'certs/supabase-ca.crt'))
    if not cert.is_absolute():
        cert = ROOT / cert
    if not cert.is_file():
        raise RuntimeError('缺少数据库 CA 证书。')
    return dict(host=os.environ['SUPABASE_DB_HOST'], port=int(os.environ.get('SUPABASE_DB_PORT', '6543')),
                user=os.environ['SUPABASE_DB_USER'], password=os.environ['SUPABASE_DB_PASSWORD'],
                dbname=os.environ.get('SUPABASE_DB_NAME', 'postgres'), sslmode='verify-full',
                sslrootcert=str(cert), connect_timeout=10, prepare_threshold=None)


class CloudStore:
    cloud = True
    db = None

    def __init__(self):
        import psycopg
        self.psycopg = psycopg
        self.config = cloud_config()
        self.url = os.environ['SUPABASE_URL'].rstrip('/') + '/storage/v1'
        self.bucket = os.environ.get('SUPABASE_STORAGE_BUCKET', 'settlement-files')
        if not re.fullmatch(r'[a-z0-9-]+', self.bucket):
            raise RuntimeError('存储桶名称无效。')
        self.headers = {'apikey': os.environ['SUPABASE_SERVICE_ROLE_KEY'], 'Authorization': 'Bearer ' + os.environ['SUPABASE_SERVICE_ROLE_KEY']}

    def owner(self):
        owner = visitor.get()
        if not owner:
            raise Invalid('访客会话无效，请刷新页面。')
        return owner

    @contextmanager
    def connection(self):
        try:
            with self.psycopg.connect(**self.config) as con:
                con.execute("SET LOCAL statement_timeout = '15000'; SET LOCAL lock_timeout = '10000'")
                yield con
        except self.psycopg.Error:
            raise CloudUnavailable('云端数据库暂时不可用，请稍后重试。') from None

    def load(self, con, tid):
        row = con.execute('SELECT document FROM settlement.tasks WHERE id=%s AND owner_id=%s FOR UPDATE', (tid, self.owner())).fetchone()
        if row is None:
            raise Invalid('任务不存在。')
        return json.loads(row[0])

    def list(self, con):
        return [json.loads(r[0]) for r in con.execute('SELECT document FROM settlement.tasks WHERE owner_id=%s', (self.owner(),))]

    def save(self, con, task):
        doc = json.dumps(task, ensure_ascii=False)
        size = len(doc.encode('utf-8'))
        if size > 3_000_000:
            raise Invalid('该任务的资料和历史记录已达到在线体验容量，请使用较小样例或新建任务。')
        # Serialize capacity checks across visitors and concurrent server instances.
        con.execute('SELECT pg_advisory_xact_lock(731904001)')
        old = con.execute('SELECT owner_id, octet_length(document) FROM settlement.tasks WHERE id=%s', (task['task_id'],)).fetchone()
        if old and old[0] != self.owner():
            raise Invalid('任务不存在。')
        count, total = con.execute('SELECT count(*), coalesce(sum(octet_length(document)),0) FROM settlement.tasks').fetchone()
        if not old and (count >= 100 or con.execute('SELECT count(*) FROM settlement.tasks WHERE owner_id=%s', (self.owner(),)).fetchone()[0] >= 5):
            raise Invalid('在线体验任务数量已达上限，请删除不需要的任务后重试。')
        if total - (old[1] if old else 0) + size > 160_000_000:
            raise Invalid('在线体验存储空间已满，请稍后重试。')
        con.execute('INSERT INTO settlement.tasks(id,owner_id,document) VALUES (%s,%s,%s) ON CONFLICT(id) DO UPDATE SET document=excluded.document', (task['task_id'], self.owner(), doc))

    def storage(self, method, path, **kwargs):
        try:
            with httpx.Client(timeout=15, trust_env=False, follow_redirects=False) as client:
                response = client.request(method, self.url + path, headers=self.headers, **kwargs)
            response.raise_for_status()
            return response
        except httpx.HTTPError:
            raise CloudUnavailable('云端文件服务暂时不可用，请稍后重试。') from None

    def put_file(self, con, tid, meta, content):
        fid = meta['file_id']
        path = self.owner() + '/' + tid + '/' + fid
        # Separate committed reservation survives a killed upload or transaction rollback.
        with self.connection() as reserve:
            reserve.execute('SELECT pg_advisory_xact_lock(731904002)')
            used = reserve.execute('SELECT coalesce(sum(size_bytes),0) FROM settlement.objects').fetchone()[0]
            if used + len(content) > 250_000_000:
                raise Invalid('在线体验文件空间已满，请稍后重试。')
            reserve.execute('INSERT INTO settlement.objects(id,owner_id,task_id,path,size_bytes,state) VALUES (%s,%s,%s,%s,%s,\'pending\')', (fid, self.owner(), tid, path, len(content)))
        self.storage('POST', '/object/' + self.bucket + '/' + quote(path, safe='/'), content=content)
        con.execute('INSERT INTO settlement.files(id,task_id,owner_id,name,kind,object_id) VALUES (%s,%s,%s,%s,%s,%s)', (fid, tid, self.owner(), meta['name'], meta['kind'], fid))
        con.execute("UPDATE settlement.objects SET state='attached' WHERE id=%s", (fid,))

    def file(self, con, fid):
        row = con.execute('SELECT f.task_id,f.name,f.kind,o.path FROM settlement.files f JOIN settlement.objects o ON f.object_id=o.id JOIN settlement.tasks t ON t.id=f.task_id WHERE f.id=%s AND f.owner_id=%s AND t.owner_id=%s', (fid, self.owner(), self.owner())).fetchone()
        if row is None:
            raise Invalid('文件不存在。')
        content = self.storage('GET', '/object/authenticated/' + self.bucket + '/' + quote(row[3], safe='/')).content
        return dict(task_id=row[0], name=row[1], kind=row[2], content=content)

    def delete(self, con, tid):
        self.load(con, tid)
        con.execute("UPDATE settlement.objects SET state='deleting' WHERE task_id=%s AND owner_id=%s", (tid, self.owner()))
        con.execute('DELETE FROM settlement.tasks WHERE id=%s AND owner_id=%s', (tid, self.owner()))

    def cleanup(self, tid=None):
        # Limit work per request. Pending reservations are protected longer than a
        # Vercel invocation can run, so cleanup cannot race an active upload.
        try:
            with self.connection() as con:
                con.execute("DELETE FROM settlement.ai_usage WHERE day < (now() AT TIME ZONE 'Asia/Shanghai')::date-7")
                query = "SELECT id,path FROM settlement.objects WHERE (state='deleting' OR (state='pending' AND created_at < now()-interval '2 hours'))"
                params = ()
                if tid:
                    query += ' AND task_id=%s AND owner_id=%s'
                    params = (tid, self.owner())
                rows = con.execute(query + ' ORDER BY created_at LIMIT 100 FOR UPDATE SKIP LOCKED', params).fetchall()
                if rows:
                    self.storage('DELETE', '/object/' + self.bucket, json={'prefixes': [r[1] for r in rows]})
                    for row in rows:
                        con.execute('DELETE FROM settlement.objects WHERE id=%s', (row[0],))
                if tid:
                    return not con.execute('SELECT 1 FROM settlement.objects WHERE task_id=%s AND owner_id=%s LIMIT 1', (tid, self.owner())).fetchone()
            return True
        except CloudUnavailable:
            return False

    def claim_ai(self):
        # One database round trip, locking global before visitor consistently.
        # If the visitor cap rejects, raising inside the transaction rolls back
        # the global reservation too. No provider call occurs before commit.
        global_limit = int(os.environ.get('SETTLEMENT_AI_DAILY_GLOBAL', '50'))
        visitor_limit = int(os.environ.get('SETTLEMENT_AI_DAILY_VISITOR', '10'))
        with self.connection() as con:
            row = con.execute("""
                WITH global_claim AS (
                    INSERT INTO settlement.ai_usage(day,scope,used)
                    SELECT (now() AT TIME ZONE 'Asia/Shanghai')::date,'global',1 WHERE %s > 0
                    ON CONFLICT(day,scope) DO UPDATE SET used=settlement.ai_usage.used+1
                    WHERE settlement.ai_usage.used < %s
                    RETURNING used
                ), visitor_claim AS (
                    INSERT INTO settlement.ai_usage(day,scope,used)
                    SELECT (now() AT TIME ZONE 'Asia/Shanghai')::date,%s,1
                    FROM global_claim WHERE %s > 0
                    ON CONFLICT(day,scope) DO UPDATE SET used=settlement.ai_usage.used+1
                    WHERE settlement.ai_usage.used < %s
                    RETURNING used
                )
                SELECT EXISTS(SELECT 1 FROM global_claim), EXISTS(SELECT 1 FROM visitor_claim)
            """, (global_limit, global_limit, 'visitor:' + self.owner(), visitor_limit, visitor_limit)).fetchone()
            if not all(row):
                raise Invalid('今日 AI 体验次数已用完，可继续对账和人工处理，明天再试。')
