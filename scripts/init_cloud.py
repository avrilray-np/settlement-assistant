# coding: utf-8
"""Explicit provisioning for this demo only. Never runs on application import."""
import argparse
import os
from pathlib import Path
import sys
ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))

def load_env(path):
    for line in Path(path).read_text().splitlines():
        key,sep,value=line.partition('=')
        if sep and key.strip() and not key.lstrip().startswith('#'):
            value=value.strip()
            if len(value)>1 and value[0]==value[-1] and value[0] in ['"',"'"]:value=value[1:-1]
            os.environ[key.strip()]=value


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument('--env-file',default=str(ROOT/'.env.cloud'))
    parser.add_argument('--apply',action='store_true')
    args=parser.parse_args()
    load_env(args.env_file)
    if os.environ.get('SUPABASE_URL','').rstrip('/')!='https://djnaoemkhdsywcbfnxdy.supabase.co':
        raise RuntimeError('项目不匹配，停止初始化。')
    from app.storage import CloudStore
    store=CloudStore()
    if not args.apply:
        print('预览：在 settlement schema 创建任务、文件索引、清理队列与 AI 配额表；创建私有 settlement-files 桶。加 --apply 才会执行。')
        return
    with store.connection() as con:
        con.execute((ROOT/'migrations/001_cloud.sql').read_text())
    buckets=store.storage('GET','/bucket').json()
    bucket=next((b for b in buckets if b['id']==store.bucket),None)
    if bucket is None:
        store.storage('POST','/bucket',json={'id':store.bucket,'name':store.bucket,'public':False,'file_size_limit':4000000})
    elif bucket.get('public') or int(bucket.get('file_size_limit') or 0)!=4000000:
        raise RuntimeError('现有存储桶配置不匹配，请人工核实；未覆盖。')
    print('已初始化专用数据表和私有文件桶。未迁移本地任务。')

if __name__=='__main__':
    try:main()
    except Exception:
        print('初始化未完成；请检查连接或现有资源配置。错误详情已隐藏以避免泄露配置。',file=sys.stderr)
        sys.exit(1)
