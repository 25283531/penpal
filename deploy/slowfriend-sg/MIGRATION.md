# Slowfriend 一键迁移与备份

架构前提：后端 Docker 容器 + `./data` 数据卷（SQLite + 照片），公网入口是
Cloudflare Tunnel（`api.slowfriend.app` → `127.0.0.1:7001`），与服务器 IP 解耦。
换服务器不动 DNS、不动 App。

脚本在本目录入仓（`backup.sh` / `backup-r2.py` / `restore.sh` /
`verify.sh`）；服务器 `/opt/slowfriend/` 下的副本应与仓库一致，
改脚本先改仓库再同步到服务器。脚本里没有密钥：凭证只从服务器上的
600 权限文件 / `.env` 读（见下）。

## 镜像钉版（IMAGE_TAG / build_sha）

`docker-compose.yml` 的镜像是
`ghcr.io/25283531/penpal-backend:${IMAGE_TAG:?...}`，并把
`PENPAL_BUILD_SHA=${IMAGE_TAG}` 注入容器，`GET /api/v1/health`
返回 `build_sha`。`.env` 必须钉版且显式写危机回退区，
**没有 latest / 默认地区兜底**，缺了 compose 直接报错不起：

```bash
IMAGE_TAG=<已部署的 commit 全 sha>
CRISIS_REGION=<部署回退区，如 CN 测试服 / 海外生产按目标定>
```

部署/恢复后用 `EXPECTED_BUILD_SHA=<sha> ./verify.sh` 核对正在跑的
正是钉的版本。`restore.sh` 在动目标目录前先校验：`IMAGE_TAG`
为空/`latest`/非 sha 或 `CRISIS_REGION` 缺失直接退出拒绝恢复；
旧包 `.env` 没写时可用
`IMAGE_TAG=<sha> CRISIS_REGION=<CC> ./restore.sh <包>` 覆盖，
校验值会写回还原后的 `.env`。`backup.sh` 打包时若未钉版会
大声警告（包仍可打，但恢复会被拒）。

## 每日加密备份到 R2（backup-r2.py）

```bash
cd /opt/slowfriend && ./backup-r2.py
```

流程：`backup.sh` 打包 → openssl AES-256-CBC（PBKDF2 60 万轮）
加密 → SigV4 上传 R2 `slowfriend-backups` 桶 `daily/` →
**上传成功后删除本地明文包和本地 .enc**（明文包含 `.env` 与
加密密钥，绝不留在磁盘上等 30 天清理）→ 清理本地残留与远端
30 天前对象（桶 lifecycle `expire-30d` 兜底）。上传失败时明文包
保留供重试，成功后须手动确认已删。

服务器侧文件（600，运维自建，不入仓）：

- `.r2-credentials`：`R2_ACCESS_KEY_ID` / `R2_SECRET_ACCESS_KEY` /
  `R2_ENDPOINT`，token 只授权备份桶 + 墓碑桶。
- `.backup-encryption-key`：openssl 口令。**不随包备份**，须另行
  离线保管；丢了它 R2 里的 .enc 全部解不开。

解密下载的 .enc：

```bash
openssl enc -d -aes-256-cbc -pbkdf2 -iter 600000 \
  -in <pack>.tar.gz.enc -out <pack>.tar.gz \
  -pass file:/path/to/.backup-encryption-key
# 再对同名 .sha256 对象核对 sha256，然后 restore.sh
```

可选环境变量（占位，默认即生产布局）：`SLOWFRIEND_BASE`、
`SLOWFRIEND_BACKUP_BUCKET`、`SLOWFRIEND_BACKUP_RETENTION_DAYS`、
`SLOWFRIEND_R2_CREDENTIALS`、`SLOWFRIEND_BACKUP_KEY_FILE`。

## 手动备份包（旧机，不停服）

```bash
cd /opt/slowfriend   # 或仓库 deploy/slowfriend-sg/
./backup.sh                       # -> backups/slowfriend-backup-<时间>.tar.gz
./backup.sh /opt/slowfriend /root --with-image   # 连后端镜像一起打包（大，约百 MB）
```

- SQLite 用在线备份 API 打包（WAL 安全），服务不停；不跟随符号链接。
- 包内：`data/`（数据库+照片卷+加密密钥）、`.env`、
  `docker-compose.yml`、本目录脚本、`MANIFEST.txt`（含钉版
  `image=`）、`SHA256SUMS`。包含密钥，文件权限 600、目录 700，
  **只用 scp 传输，不进聊天、不上公开链接**；传输/恢复完成后
  删除明文包。
- Tunnel token 默认不打包；确需带走加 `--include-tunnel-token`（同样敏感）。

## 恢复（新机）

前置：装好 Docker + compose 插件。

```bash
scp slowfriend-backup-<时间>.tar.gz root@<新机>:/root/
./restore.sh /root/slowfriend-backup-<时间>.tar.gz
```

脚本自动：拒绝绝对路径/`..` 条目 → 校验 sha256 → 旧目录改名保留
（不删）→ 还原 data/.env/compose/脚本 → 按 `.env` 的 `IMAGE_TAG`
钉版拉镜像（或加载包内镜像，不拿 latest 冒充钉版）→ 起容器 →
跑 verify。

### 删除墓碑：本地台账不还原，从远端重放

包内 `data/` 带本地墓碑台账/镜像（`memory_tombstones.jsonl` +
checkpoint/highwater），但它**不是权威副本，不按还原真相处理**：
备份之后提交的删除只在远端独立存储（R2 墓碑桶）里，旧库+旧台账
直接上线会让已删数据复活。因此 `.env` 配了
`PENPAL_TOMBSTONE_OBJECT_ENDPOINT` + `PENPAL_TOMBSTONE_OBJECT_BUCKET`
时，`restore.sh` 会删掉还原出的本地台账/镜像文件（HMAC 密钥文件
保留，验签要用），后端启动恢复从远端重放墓碑、重建本地镜像、
重新擦除旧库带回的数据。开流量前看 `docker logs slowfriend-api`
确认重放成功；硬阻断（hard block）是人工恢复信号，不要反复重启。

若 `.env` 没配远端墓碑存储，本地台账是唯一副本，脚本保留它并
警告——这种恢复用旧包可能复活备份之后的删除，上线前必须人工核。

## Tunnel 连接器（手动，故意不自动化）

token 不经聊天传递。新机上二选一：

1. Cloudflare 控制台 Zero Trust → Networks → Tunnels → `slowfriend-sg2`
   → 复制安装命令，在新机自己执行；
2. 若备份包带了 `.tunnel-token`，用 restore.sh 输出的 docker 命令启动。

先停旧机连接器再起新机，避免流量分叉。Tunnel 的 Public Hostname 配置
（api.slowfriend.app → 127.0.0.1:7001）存在 Cloudflare 侧，无需改。

## 核验

```bash
./verify.sh    # 本地 health(+build_sha) + 公网 health/admin/头像 200 + life 照未签名 403
EXPECTED_BUILD_SHA=<sha> ./verify.sh   # 再核 build_sha == 钉版
```

公网全绿后再退役旧机。回滚：旧机容器和数据原样保留，连接器切回即可；
新机 `DEST.pre-restore-*` 是恢复前目录，未删除。

## 注意

- `.env` 里是测试/生产开关（CRISIS_REGION / BILLING_ENVIRONMENT /
  IMAGE_TAG / 墓碑对象存储），随包迁移，换机不改变计费与危机区
  配置；正式上线前确认已切 production、IMAGE_TAG 已钉 sha、
  CRISIS_REGION 已按目标部署显式设置（当前测试服为 CN，海外
  生产上线时改定）。合并本批后首次在生产机 `docker compose up`
  前，先确认服务器 `.env` 已有 IMAGE_TAG=<当前 sha> 与
  CRISIS_REGION，否则 compose 会 fail-closed 拒绝启动。
- 全新部署首次设管理员密码需要一次性 setup token：在 `.env` 设
  `PENPAL_ADMIN_SETUP_TOKEN=<至少 16 位随机串>`，在 /admin 选
  “首次使用”并填 token，设好后从 `.env` 删除该行。已初始化的
  生产不受影响（setup 不能再跑，登录不变）。
- 备份包等于整站数据+密钥，按密钥文件保管。
