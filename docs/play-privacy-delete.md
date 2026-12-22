# Play 批次 B：隐私页 + 账号删除

## 公开 URL（Play Console 直接填这两个）

- 隐私政策：`https://api.slowfriend.app/privacy`
- 账号删除（网页）：`https://api.slowfriend.app/delete-account`

两页由后端本身渲染（`backend/app/public_pages.py`），走现有
Cloudflare Tunnel（api 子域已通），**不需要改 DNS、不需要单独静态托管**，
部署新后端后即公开可达、无需登录、非 PDF。App 内删除路径：
「我的 → 删除账号」（密码确认对话框）。

域名区转移到 pdszxh 账户后（2026-12-30 后可转），可选优化：
在 apex `slowfriend.app` 上把 `/privacy`、`/delete-account`
301 跳转或反向代理到 api 子域同路径，再把 Play Console 里的
URL 换成 apex 版本。路径不变，后端不用改。转移前不要动 DNS。

## 实现

- `POST /api/v1/auth/delete-account`（App 内）：Bearer + 密码复核
  + `confirm="DELETE"`。
- `POST /api/v1/account-deletion/request-code`（网页）：发删除
  验证码（purpose=`delete`，与验证/重置码隔离，重置码不能删号）；
  响应不泄露邮箱是否注册；限流同找回密码。
- `POST /api/v1/account-deletion`（网页）：邮箱 + 密码或删除验证码
  + 输入 DELETE；密码尝试共用邮箱登录锁定（5 次/15 分钟）。
- `backend/app/account_deletion.py`：单事务（BEGIN IMMEDIATE）
  硬删 users、devices 及全部 device_id/email 键控行——信件、AI 回信、
  记忆、persona、关系、积分、解锁、照片记录、consolidation
  状态/待处理、引用被删信件的 consolidation_applied 台账、
  eligibility/lineage 记录、订阅记录、验证码、发送/登录日志、
  referrals、device_merges。任一失败全回滚。
- 保留（隐私页已披露）：admin_audit_log（仅时间/操作人/信件编号/
  原因，无内容无邮箱）、violation_stats / scheduler_runs 聚合计数。
  备份副本 30 天内覆盖——**上线前请确认备份实际轮换周期与此一致**，
  不一致就改隐私页数字，不要让文本跑在实现前面。
- 删号不取消 Google Play / App Store 订阅，页面与 App 对话框
  都已明示先去商店取消。

## Data safety 表对齐口径

- 收集：邮箱、出生日期、信件内容（用户内容）、设备编号、
  昵称、国家/省份、订阅状态；安全日志含 IP。
- 共享：信件/相关记忆/昵称 → 大模型服务商（硅基流动、阿里云千问、
  腾讯混元、智谱，服务器配置其一）；邮箱 → 邮件服务商（Resend）。
  邮箱/密码/出生日期不发给大模型服务商。
- 传输加密：是。服务端加密存储：信件/记忆/persona/出生日期是。
- 删除：用户可请求删除（App 内 + 网页），删除后现行系统立即删、
  备份 30 天内覆盖；仅保留无内容审计/聚合记录。Data safety 的
  「删除」问题按此填，不要填「全部保留」。
- 广告/追踪 SDK：无。不出售数据。

## 部署

本分支**未部署、未改 DNS**。合并 main 后按老规矩部署新加坡后端
（api.slowfriend.app），部署后逐个打开上面两个 URL 核实 200 与
内容，再填 Play Console。App 内入口随下一版 AAB 上封闭测试；
旧版 App 没有删除入口，网页路径先行满足「卸载后可申请」。
