# 结算助手在线体验部署

当前发布结果以 TASK_STATE.md 为准。Supabase 专用表与私有桶已初始化，配置文件存在不代表 Vercel 已发布。

## 数据和权限

本地仍用原 SQLite；线上通过 SETTLEMENT_STORAGE=supabase 显式启用 PostgreSQL 和私有 Storage，不迁移本地任务。服务端按签名 HttpOnly Cookie 区分访客，所有任务与文件访问都检查所属访客。Cookie 有效期30天，更换浏览器或清除 Cookie 后不能找回原任务；没有注册登录。此隔离用于公开演示，不替代正式账号体系。

所有密钥仅配置在 Vercel 服务端环境变量中。.env、.env.cloud、本地数据库、样例与测试都不进入发布包。数据库使用 verify-full 校验及随代码部署的 CA，Transaction pooler 禁用 prepared statements。请勿关闭证书验证、把桶设为 public，或使用前端公开变量存放密钥。

## 免费容量和 AI 限制

- 三个输入文件合计最多4,000,000字节；请求整体限制4,100,000字节，给上传格式留出空间。
- 每位访客最多5个任务，删除后可再建；全站100任务。
- 单任务含解析资料和历史最多3 MB；全站任务文档160 MB、原始文件250 MB。达到上限时提示，不偷偷删除正常任务。
- AI 每访客每天10次、全站50次，按北京时间零点换日；每次最多2次模型请求。服务失败或并发结果过期也计数。用完后可继续对账和人工处理。
- 匿名访客可通过清 Cookie 获取新身份，因此全站额度也必须保留。
- Vercel/Supabase 使用免费方案；DeepSeek 消耗现有账户余额，限额不代表模型调用免费。

## 删除与上传中断

正常删除会移除任务、历史、文件索引，并同步永久删除云端文件。若 Storage 暂不可用，页面会提示文件清理尚未完成，数据库保留待清理项。后续任务列表或删除请求触发重试。上传中断的无引用文件在2小时后按相同机制回收。

目前没有持续后台定时器，无人访问时不会准点清理。没有恢复功能，也不会自动删除有效任务。

## 必需的 Vercel 服务端变量

SETTLEMENT_STORAGE、SUPABASE_URL、SUPABASE_SERVICE_ROLE_KEY、SUPABASE_DB_HOST、SUPABASE_DB_PORT、SUPABASE_DB_USER、SUPABASE_DB_PASSWORD、SUPABASE_DB_NAME、SUPABASE_STORAGE_BUCKET、SUPABASE_SSL_ROOT_CERT、SETTLEMENT_SESSION_SECRET、DEEPSEEK_API_KEY、DEEPSEEK_MODEL。

保持 SESSION_SECRET 不变可保留访客会话。AI 额度可用 SETTLEMENT_AI_DAILY_VISITOR=10 和 SETTLEMENT_AI_DAILY_GLOBAL=50 显式配置。CA 路径为 certs/supabase-ca.crt。

应用自动允许 VERCEL_URL、VERCEL_PROJECT_PRODUCTION_URL；自定义域名加入 SETTLEMENT_ALLOWED_HOSTS（逗号分隔的主机名，不含协议或路径）。线上禁止配置 SETTLEMENT_CLOUD_LOCAL=1；该变量仅用于本机验证云端。

## 发布包

在项目目录运行：

```sh
.venv/bin/python scripts/prepare_vercel.py /private/tmp/settlement-vercel-release
```

只复制明确允许的应用、静态文件、证书和构建配置。Vercel CLI 应在该目录关联新项目，不能关联客服 Copilot 或其他已有项目。首次 Supabase 初始化已完成，无需重复。scripts/init_cloud.py 默认预览，只有 --apply 才执行写入。

## 验收

真实 Supabase 的 CH001、CH002 上传、确认、对账标准答案、新实例持久化、跨访客访问拒绝、文件下载和永久删除开发检查已通过。独立测试及生产发布结果见 TASK_STATE.md。

发布后还需匿名访问生产URL，核验上传、确认、对账、实时AI、人工处理、持久化、访客隔离及删除；确认面试官无需登录Vercel。未执行的验收项不得标记完成。
