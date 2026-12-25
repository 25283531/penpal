# 官网融合部署：服务端 Docker + Cloudflare Tunnel 根域名

状态：代码已融合（本 PR），**未合并、未部署**。合并部署须三家复核 +
用户批准；Tunnel/DNS 配置在部署时按本文执行，域名留在
`xiaohui0302@qq.com` Cloudflare 账户，不转移。

## 架构

一个容器同时服务三个主机名，全部经现有 Tunnel `slowfriend-sg2`
指到新加坡机 `127.0.0.1:7001`（容器 7000）：

| 主机名 | 路径 | 服务 |
|---|---|---|
| `slowfriend.app` | `/`、`/styles.css`、`/app.js`、`/favicon.svg`、`/assets/photos/*.jpg`、`/data/characters.json` | 官网静态站（镜像内 `app/static/website`） |
| `www.slowfriend.app` | 同上 | 官网静态站 |
| 三个主机名 | `/privacy`、`/delete-account` | 后端公开页（不变） |
| `api.slowfriend.app` | `/api/v1/*`、`/admin`、`/static/photos/*` | API（不变）；`/` 仍 302 → `/admin` |

官网构建：`backend/Dockerfile` 多阶段，stage 1 用 node 跑
`website/scripts/build.mjs` + `check.mjs`（红线检查不过则镜像构建
失败），产物拷入 python 镜像。构建上下文为仓库根
（`.github/workflows/docker.yml` 已改 `context: .` +
`file: backend/Dockerfile`，`website/**` 变更也会触发镜像构建）。
本地构建：`docker build -f backend/Dockerfile -t penpal-backend .`

## 部署时 Tunnel / DNS 配置（xiaohui0302 账户）

现有状态（2026-12-25）：`api.slowfriend.app` 已由 Tunnel
`slowfriend-sg2` 服务；根域名与 www 已加 CNAME →
`slowfriend-website.pages.dev`（Pages 方案，跨账户自定义域验证
未通）。融合方案上线时改成：

1. Cloudflare Zero Trust → Networks → Tunnels → `slowfriend-sg2`
   → Public Hostname，新增两条（与 api 同一 service）：
   - `slowfriend.app` → `http://127.0.0.1:7001`
   - `www.slowfriend.app` → `http://127.0.0.1:7001`
   保存时 Cloudflare 会自动在域名区创建/改写对应的代理 CNAME
   （指向 `<tunnel-id>.cfargotunnel.com`），覆盖现有 Pages CNAME；
   若提示记录冲突，先删根/www 两条 Pages CNAME 再保存。
2. 不动：`api` 记录、MX、SPF、DKIM、DMARC、NS。
3. 部署新镜像到新加坡机（备份 → pull `:<sha>` → retag → up），
   容器端口/卷不变，无新环境变量。
4. 公网核验（全 200 才算上线）：
   - `https://slowfriend.app/` 官网（AI 标注 + 18+ 首屏、21 卡）
   - `https://www.slowfriend.app/`
   - `https://slowfriend.app/privacy`、`/delete-account`
   - `https://api.slowfriend.app/api/v1/health`、`/admin`
   - `https://api.slowfriend.app/` 仍 302 → `/admin`
5. 核验通过后：删除 Pages 项目 `slowfriend-website`（pdszxh
   账户）与其中自定义域；Play 隐私 URL 可改根域名（改前以
   第 4 步实测为准）。

回滚：Tunnel 删根/www 两条 Public Hostname（根域名恢复无站，
api 不受影响）+ 容器回滚上一镜像 tag；官网静态文件随镜像走，
无数据迁移。
