# 笔友 UI + 商店收费批次核查文档（2026-12-20）

分支 `feat/ui-store-billing`，基点 main `f684027`。三提交：
- `5a8d372` 收费后端（删假收费 + Google/Apple 商店订阅）
- `d351f21` admin 后台改版
- `05ab1a1` App 信纸 UI + Play Billing 客户端

未合 main、未部署。两家核查通过且用户批准后才合。

## 审计结论（动手前）

假收费三处：①`membership.py` 的 `PHASE1_FREE=True` 与 TIERS 写死 `price_monthly_cny` 9.9/19.9；②`database.set_device_plan()` 可直接改 `devices.plan` 开通会员、无任何支付验证；③API 返回 `phase1_free`、`paywalled:false`、`price_*_cny`，admin 有价格/付费墙配置项，App 字符串写死 ¥9.9/¥19.9。
真权益规则保留：free 1 人物/1 封/3 天回信，member 每日回信，premium 5 人物/5 封/每日；首封当日回。

## 删除的假收费清单

- membership.py：PHASE1_FREE、price_monthly_cny、文档 ¥ 价格
- main.py：两处 phase1_free、membership/status 的 paywalled/price_*_cny 写死值 → 真实订阅字段；health 改 billing 配置状态
- database.py：默认设置 membership.price_*/paywalled；set_device_plan() 删除，改 _sync_device_plan_from_subscription()（仅 app.billing 可调用，非 billing 调用 PermissionError；devices.plan 降为缓存，权益一律走 billing.current_tier()，改缓存开不了会员）
- admin.py 价格校验分支、errors.py invalid_price、admin.html 价格/付费墙配置区（改收费说明）、App 字符串写死价格

## 收费架构（商店方式）

商品：penpal_member_monthly / penpal_premium_monthly / penpal_member_yearly / penpal_premium_yearly，价格只在商店后台定，App 显示商店格式化价、后端不存价格。

流程：App Play Billing 购买 → purchaseToken 上报 POST /api/v1/billing/google/verify → 后端服务账号调 Play Developer API subscriptionsv2.get 验单 → 写 subscriptions 表（token 只存 SHA256 哈希）→ acknowledge → App 查 GET /api/v1/billing/entitlement。RTDN Pub/Sub 通知 POST /billing/google/rtdn 更新续费/取消/退款（可选共享密钥，配置凭证时回查 Play 权威状态）。
Apple：POST /billing/apple/verify（App Store Server API 或客户端 JWS 全链验签）、POST /billing/apple/notifications（V2，x5c 链验到配置根证书+OID 标记+ES256）。iOS 无工程，只做后端。
未配置凭证一律 503 billing_not_configured，不假装成功；Apple 无根证书不放行通知，坏签名 401。
语义：canceled（关自动续费）在已付周期内保留权益、到期降 free（两家商店规则）；refunded 立即降 free；grace 保留；on_hold/expired 不给。同一购买绑另一设备 409；匿名转邮箱合并时订阅随迁。

环境变量：GOOGLE_PLAY_SERVICE_ACCOUNT_JSON、GOOGLE_PLAY_PACKAGE_NAME、GOOGLE_PLAY_RTDN_SECRET（建议必设）、APPLE_ISSUER_ID/KEY_ID/PRIVATE_KEY/BUNDLE_ID、APPLE_ROOT_CA_PEM。

## App UI 改动

信纸美学：暖白纸面 #FAF6EC、墨色、朱砂 #B23A2A 单点缀、衬线标题与信件正文（16sp/30 行高/首行缩进）、大留白、近直角裁纸感；PaperCard/PostmarkLabel（邮戳式 AI 标签）/PaperSectionTitle 共享件；Home/Letters（人物明信片卡、读信信纸排版、写信稿纸区）/Me/Account/Privacy 全套用，底部导航克制化。功能入口、危机弹窗、AI 标签、18+ 门全保留。
订阅页：两档权益、商店价或占位禁用、恢复购买、自动续费说明、条款/隐私入口、未注册引导注册。BillingManager：连接/查商品/购买（obfuscatedAccountId=SHA256(device_id)）/上报验单后才 acknowledge/启动自动重验已购。

## admin 改版

单文件原生 JS，侧栏导航（概览/订阅/配置/人物与内容/安全与审计），信纸设计语言；概览卡片+危机转介近30天计数；订阅聚合（档位/平台/状态/商品/近到期，只计数不露 device_id/邮箱/token）；商店配置状态只显已配置/未配置；LLM/SMTP/改密码/审计原功能保留；渲染加 HTML 转义。

## 测试证据

- 后端全量 pytest **208 passed**（新增 test_billing 21：验单开通+ack、token 哈希、过期降级、未配置 503 三路、跨设备 409、无直接改计划路径、RTDN 取消/退款/过期/密钥/回查、grace/on_hold、合并迁移、Apple 验单/通知真实验签/坏签名 401/无根证书 503、鉴权 401；商店 HTTP 全 mock，零真实调用）
- check_strings ALL CHECKS PASSED（zh/en 各 274 keys，新增订阅 33 key）
- App 本地 Gradle 被沙箱拦截，替代验编：kotlinc 对真实 billing 7.1.1 AAR 编译通过、全 36 个 Kotlin 源类型检查 0 错误、aapt2 资源 link 通过；以 CI 单元测试+APK 为准（见分支 Actions）
- admin JS node --check 通过；新端点临时环境验证：未登录 401、无表空聚合、聚合数字与隐私（无 device_id/密钥回显）正确

## 残余风险

- 商店账号未注册、商品未建：购买全流程/价格回填/pending/恢复购买未真机实测；商品不存在时订阅页占位价+禁用购买（预期降级）
- Apple 无 iOS 工程，后端 Apple 侧仅 mock/自签链验证，上线前需 App Store Connect 建商品+备 Apple Root CA G3
- 升级/降级换购 proration 未做（同档已购禁用、跨档普通购买流），上架前建议补
- RTDN 若不设共享密钥，伪造通知只能触发权威回查（配置凭证时）或被忽略；建议生产必设
- UI 为静态改造，未真机截图验收；深色为夜 desk 版同语言
