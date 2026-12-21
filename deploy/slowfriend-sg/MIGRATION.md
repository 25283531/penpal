# Slowfriend 一键迁移

架构前提：后端 Docker 容器 + `./data` 数据卷（SQLite + 照片），公网入口是
Cloudflare Tunnel（`api.slowfriend.app` → `127.0.0.1:7001`），与服务器 IP 解耦。
换服务器不动 DNS、不动 App。

## 备份（旧机，不停服）

```bash
cd /opt/slowfriend   # 或仓库 deploy/slowfriend-sg/
./backup.sh                       # -> backups/slowfriend-backup-<时间>.tar.gz
./backup.sh /opt/slowfriend /root --with-image   # 连后端镜像一起打包（大，约百 MB）
```

- SQLite 用在线备份 API 打包（WAL 安全），服务不停。
- 包内：`data/`（数据库+照片卷）、`.env`、`docker-compose.yml`、
  `MANIFEST.txt`、`SHA256SUMS`。包含密钥，文件权限 600，
  **只用 scp 传输，不进聊天、不上公开链接**。
- Tunnel token 默认不打包；确需带走加 `--include-tunnel-token`（同样敏感）。

## 恢复（新机）

前置：装好 Docker + compose 插件。

```bash
scp slowfriend-backup-<时间>.tar.gz root@<新机>:/root/
./restore.sh /root/slowfriend-backup-<时间>.tar.gz
```

脚本自动：校验 sha256 → 旧目录改名保留（不删）→ 还原 data/.env/compose →
镜像缺失时拉 GHCR latest 并 retag（或加载包内镜像）→ 起容器 → 跑 verify。

## Tunnel 连接器（手动，故意不自动化）

token 不经聊天传递。新机上二选一：

1. Cloudflare 控制台 Zero Trust → Networks → Tunnels → `slowfriend-sg2`
   → 复制安装命令，在新机自己执行；
2. 若备份包带了 `.tunnel-token`，用 restore.sh 输出的 docker 命令启动。

先停旧机连接器再起新机，避免流量分叉。Tunnel 的 Public Hostname 配置
（api.slowfriend.app → 127.0.0.1:7001）存在 Cloudflare 侧，无需改。

## 核验

```bash
./verify.sh    # 本地 health + 公网 health/admin/头像 200 + life 照未签名 403
```

公网全绿后再退役旧机。回滚：旧机容器和数据原样保留，连接器切回即可；
新机 `DEST.pre-restore-*` 是恢复前目录，未删除。

## 注意

- `.env` 里是测试/生产开关（CRISIS_REGION / BILLING_ENVIRONMENT），随包迁移，
  换机不改变计费与危机区配置；正式上线前确认已切 production。
- 备份包等于整站数据+密钥，按密钥文件保管；定期备份建议保留最近 14 天。
