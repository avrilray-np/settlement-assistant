# coding: utf-8
"""Create an allowlist release; never copy credentials or local task data."""
import argparse
import shutil
from pathlib import Path
ROOT=Path(__file__).resolve().parents[1]
parser=argparse.ArgumentParser()
parser.add_argument('output',type=Path)
args=parser.parse_args()
if args.output.exists():raise SystemExit('目标目录已存在，请使用新目录。')
files=[Path(p) for p in ['requirements.txt','vercel.json','pyproject.toml','.python-version','certs/supabase-ca.crt']]
files += [p.relative_to(ROOT) for p in (ROOT/'app').glob('*.py')]
files += [p.relative_to(ROOT) for p in (ROOT/'app/static').iterdir() if p.suffix in ['.js','.css','.html']]
for rel in files:
    dest=args.output/rel
    dest.parent.mkdir(parents=True,exist_ok=True)
    shutil.copy2(ROOT/rel,dest)
print(f'发布目录已准备：{len(files)} 个文件，不含密钥、本地任务或测试数据。')
