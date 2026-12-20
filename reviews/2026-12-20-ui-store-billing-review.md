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

- 后端全量 pytest **221 passed**（含人物集更换后）（新增 test_billing 21：验单开通+ack、token 哈希、过期降级、未配置 503 三路、跨设备 409、无直接改计划路径、RTDN 取消/退款/过期/密钥/回查、grace/on_hold、合并迁移、Apple 验单/通知真实验签/坏签名 401/无根证书 503、鉴权 401；商店 HTTP 全 mock，零真实调用）
- check_strings ALL CHECKS PASSED（zh/en 各 276 keys，新增订阅 33 key）
- App 本地 Gradle 被沙箱拦截，替代验编：kotlinc 对真实 billing 7.1.1 AAR 编译通过、全 36 个 Kotlin 源类型检查 0 错误、aapt2 资源 link 通过；以 CI 单元测试+APK 为准（见分支 Actions）
- admin JS node --check 通过；新端点临时环境验证：未登录 401、无表空聚合、聚合数字与隐私（无 device_id/密钥回显）正确

## 残余风险

- 商店账号未注册、商品未建：购买全流程/价格回填/pending/恢复购买未真机实测；商品不存在时订阅页占位价+禁用购买（预期降级）
- Apple 无 iOS 工程，后端 Apple 侧仅 mock/自签链验证，上线前需 App Store Connect 建商品+备 Apple Root CA G3
- 升级/降级换购 proration 未做（同档已购禁用、跨档普通购买流），上架前建议补
- RTDN 若不设共享密钥，伪造通知只能触发权威回查（配置凭证时）或被忽略；建议生产必设
- UI 为静态改造，未真机截图验收；深色为夜 desk 版同语言

## 追加：interaction_personality 长期约束

人物定义新增 `interaction_personality`（交流行为特征）：种子定稿、DB 列（旧库迁移加列+空值回填种子、admin 编辑不被覆盖）、context 组装以【交流行为特征（长期约束）】注入每封回信（不只系统提示简介）、结构化 context 同步暴露、admin「人物与内容」页可查看/编辑（清空恢复种子）。国内 20 人先行补值，后随人物集更换由海外 21 人档案值承接。测试 test_interaction_personality。

## 追加：删除国内人物、海外 21 人入库

用户决定：国内 P01–P20 直接删除不保留。删除清单：characters 种子 20 条、static/photos/P01–P20 共 120 张照片文件、real_photos/candid 照片引用函数、App 硬编码解锁名单、相关测试断言；DB 迁移删除旧人物行及其 letters/memories/persona/relationships/unlocks 依赖行（防孤儿信件），新库直接种子 21 人。

新人物集（档案《笔友海外版20人物档案.md》定稿逐字入库，机器校验 21×7 字段为档案原文）：US01–06、UK01–03、CA01–03、AU01–03、SG01–02、TW01–02、HK01、AI01 Ari。字段含宣言/性格/人生经历定稿/工作内容/爱好/信件风格/边界/interaction_personality/视觉识别色/区域排序权重（置顶 2、次位 1）。照片全部 pending 占位（photo_url=None，不假装已有），Ari 抽象头像同样 pending，Avatar 验收后另批替换。
解锁映射：默认解锁 6 人（US01/UK01/CA01/AU01/SG01 各区域代表 + AI01），UNLOCK_ORDER 其余 15 人按档案顺序；积分/拉新 7 个解锁位机制不变。区域排序：GET /characters?region=XX 置顶在前、Ari 恒末位、不隐藏任何人。

## 追加：Ari 工程适配 + 记忆诚实 + 关系进阶判据

- `is_ai_persona` 标记（种子+DB 列+public 暴露），age 可空（新 schema 可空，旧库表重建迁移）；context 与 llm 对 Ari 走专属分支：明确 AI、无年龄性别地理、不编造人生，上下文不出现 None/0 岁；人类提示不变。App：Ari 卡「AI 知己」角标+蓝灰独立边框、详情单图不显示空轮播、不显示年龄。
- 记忆诚实条款写入 Ari 系统提示与档案/种子边界：只用当前对话可见信息与用户明确授权且系统实际提供的长期记忆；不得声称记得无法访问的历史；记忆不可用坦诚说明；用户可查看/修改/要求停止使用相关记忆。测试断言提示文本含此约束。
- 关系进阶深度门槛：阶段不再只按信件数。默契需 ≥7 封且深度分 ≥2，知己需 ≥15 封且深度分 ≥3；深度分来自用户信件平均长度、话题多样性、主动分享标记、长期记忆条数（危机信不参与）。普通日常短信再多也停在熟悉，不自动升级为亲密关系。stage_for(count) 无深度参数时保留计数参考表（测试/阈值展示），生产 record_interaction 传真实深度分。取舍：深度信号是粗粒度启发式而非用户反馈 UI；用户反馈入口（关系感受）留作后续产品项，文档注明。

## 追加：双核查 + 英文管线审计修复批次（2026-12-20 晚）

基点 56e5b34，四条修复线合并回本分支：fix/billing-security 17a000e、fix/p2-migration-fixture 98e0a92、fix/english-pipeline 9bd6c17、fix/app-anon-memory-ui 0ac1536，另验收补充提交。

### 收费安全（两家意见并集）
| 项 | 修法 |
|---|---|
| RTDN fail-closed | GOOGLE_PLAY_RTDN_SECRET 未配置 503；voided 一律权威回查后才改状态；回查失败 5xx 触发 Pub/Sub 重试，删除通知体 fallthrough |
| Apple JWS 链 | len>=2、WWDR OID 无条件、BasicConstraints CA 校验、issuer/subject 衔接、异常全映射 401 |
| bundleId 强制 | APPLE_BUNDLE_ID 必配，data 与 transaction bundleId 都必须相等，空值不放行 |
| 匿名 verify | google/apple verify 要求已注册，匿名 403 billing_registration_required；App 客户端前置拦截（BillingGate，匿名不拉起 launchBillingFlow，购买/恢复/自动重验四处硬门） |
| Apple 环境隔离 | BILLING_ENVIRONMENT=production 默认拒绝非 Production（验单+通知两层 environment）；sandbox 显式配置才允许 |
| Google testPurchase | 生产拒绝授予权益，sandbox 显式允许 |
| Apple 通知幂等顺序 | notificationUUID 幂等 + signedDate 单调保护 + expires_at 不回退（退款除外），旧 EXPIRED 不覆盖新 DID_RENEW |

部署注意：上线前必须配 GOOGLE_PLAY_RTDN_SECRET 且 Pub/Sub push 带 X-RTDN-Secret 头或 ?secret=，Google 服务账号凭证必配，否则 RTDN 全 503 重试不更新。

### 英文管线（审计 P0/P1）
- content_filter 语言适配：英文不查汉字「我」，英文违禁表补齐，中文短语级语境化（Clara 星座讨论不误杀）。
- 语言决策：按主体语言占比判定（英文信夹汉字不误判、中文信夹英文不误判，测试覆盖）；双语全模板提示词；21 人种子英文字段齐（*_en，API ?lang=en）；蒸馏按信件语言；危机英文模板+短语扩充；英文上限明确 6000 非空白字符（≈1200 词，测试断言），中文 2000。
- 记忆饱和：相关性+重要性+新近度排序、探索位、引用才加分；记忆管理 API（查看/修改/删除/停用，device 作用域越权 404）+ App 记忆管理入口（Me 页→列表/删除确认/停用开关）。
- persona 防漂移：蒸馏含身份卡增量更新、规则版不覆盖 LLM 版、Ari 独立摘要无永久记忆承诺；context Ari 标题为【身份定稿】（llm.py），context 已去重不再重复人物设定。
- 供应商故障切换：默认家失败自动切其他已配置家并计数。

### P2
- 迁移 SQL 抽 CHARACTERS_TABLE_SQL 常量；国内人物删除改一次性版本化迁移（标记+执行前自动备份 SQLite+事务+验证，普通启动不再清理）。
- 人物黄金比对：docs/characters-intl.md 定稿 fixture + 逐字段断言测试（已抓出一处 porch/门廊不一致并修正种子）。

### 验证
- 后端全量 pytest 282 passed（合并后复跑见分支提交）；check_strings 全过（299 keys）。
- CI 手动触发 Android+Backend，见分支 Actions 最新 run。
- 残余：英文种子译写未经逐字审、繁体危机模板仍简体、供应商英文质量未盲评、商店真机验单未做、proration 未做。

## 追加：第二轮复核修复（A9 并发 + C 组补齐，2026-12-20 夜）

第一家复核通过（无 P0/P1）；第二家 REQUEST CHANGES：A9 并发竞态未过、C1/C2/C3 部分完成、C5 未做、D2/D3 待补。本轮三条修复线合并回本分支：fix2/a9-atomic b4b984a、fix2/ari-golden b529153、fix2/tier-ci 65ed8e9。

### A9 并发缺口（已修）
旧实现读行判断与 UPDATE 分离，并发下旧 EXPIRED 可覆盖新 DID_RENEW。改为数据库原子 compare-and-set：`update_subscription_if_newer_notification` 执行 `UPDATE ... WHERE id=? AND (last_notification_signed_date IS NULL OR last_notification_signed_date < ?)`，rowcount=0 即 stale/duplicate 不改任何状态；UUID 记录与状态变更同一条 UPDATE/同一事务；expires_at 单调保护进 SQL CASE（退款豁免）。策略：严格大于才应用，相等永不应用（同 UUID=duplicate、不同 UUID 同毫秒=stale，先写者胜）。

### 逐项验收对照（A1–A9 / B1–B7 / C1–C5）
| 编号 | 结果 | 证据（测试/代码） |
|---|---|---|
| A1 RTDN 未配置认证 | 已修 | 缺密钥 503、错密钥 401；test_rtdn_shared_secret_enforced |
| A2 伪造退款通知 | 已修 | voided 先权威回查；test_rtdn_forged_voided_does_not_revoke |
| A3 回查失败 | 已修 | 5xx 重试、不 fallthrough、DB 不变；test_rtdn_refetch_failure_is_5xx_and_keeps_state |
| A4 Apple JWS 链 | 已修 | len>=2、WWDR OID、CA/issuer 校验、异常映射 401；test_apple_jws_chain_shape_enforced、test_apple_jws_hostile_key_types_never_500 |
| A5 bundleId | 已修 | 必配+双层强相等；test_apple_bundle_id_enforced |
| A6 匿名验单 | 已修 | 服务端 403 不写库 + App BillingGate 四处硬门；test_anonymous_cannot_verify、BillingGateTest |
| A7 Apple 环境隔离 | 已修 | 默认 production 拒 Sandbox；test_apple_sandbox_rejected_in_production |
| A8 Google testPurchase | 已修 | 生产拒绝不写库；test_google_test_purchase_rejected_in_production |
| A9 通知幂等顺序 | 已修（第二轮） | 原子 CAS；test_apple_notifications_concurrent_newer_wins（Barrier 双线程 3 轮）、test_apple_notification_cas_semantics、test_apple_notification_same_signed_date_different_uuid_is_stale、test_apple_notification_idempotent_and_ordered |
| B1 英文过滤器 | 已修 | 英文查 I/my/me；test_english_reply_passes_filter、test_english_letter_gets_english_reply_e2e |
| B2 语言决策双语 | 已修 | 主体占比判定+双语模板+21 人 *_en+英文危机模板；test_detect_language、test_all_characters_have_english_fields、test_english_crisis_letter_gets_english_template |
| B3 记忆防饱和 | 已修 | 相关性排序+探索位+引用才加分；test_memory_importance_does_not_saturate、test_relevance_selection_and_exploration_slot |
| B4 记忆管理 | 已修 | API+App 入口、越权 404；test_memory_api_crud_and_cross_device_rejection、test_memory_disable_all_switch |
| B5 summary 防漂移 | 已修 | 身份卡增量+规则版不覆盖 LLM 版；test_rule_summary_never_overwrites_llm_summary、test_consolidation_prompt_identity_card_and_anti_pollution |
| B6 供应商切换 | 已修 | test_chat_complete_fails_over、test_generate_reply_fails_over_on_timeout、test_all_providers_down_raises_llm_error |
| B7 英文长度/过滤/危机 | 已修 | 英文 6000 非空白字符/中文 2000；test_english_length_limit_explicit、test_english_banned_content_blocked、test_crisis_detection_expanded |
| C1 Ari 上下文标题 | 已修（第二轮） | context.py 按 is_ai_persona 分支【身份定稿】/[Fixed identity]；test_ari_context_fixed_identity_heading_both_languages |
| C2 Ari 蒸馏提示词 | 已修（第二轮） | CONSOLIDATION_SYSTEM_ARI/_EN 中英专属；test_ari_consolidation_prompt_dedicated_both_languages |
| C3 黄金档案覆盖 | 已修（第二轮） | 35/35 字段×21 人全覆盖（主档案 8 字段逐字+附录 26 字段精确+id），未覆盖：无；test_all_21_characters_match_dossier_verbatim、test_all_21_characters_match_appendix_exactly、test_seed_field_coverage_is_complete |
| C4 国内删除一次性迁移 | 已修 | 版本标记+备份+事务验证，DDL 抽常量 |
| C5 换档入口 | 已修（第二轮） | 已付费禁用全部档位/周期入口+商店管理说明文案（sub_manage_in_store 中英）；BillingGate.isSubscribeButtonEnabled 纯函数+4 个单元测试 |

### D 组
- D2：check_strings 已加入 Backend workflow（pytest 前执行，命令与本地一致 `python3 app/check_strings.py`；push/PR paths 补 app/**，只改字符串也触发）。
- D3：本节即逐项对照；A9 并发缺口与修法已记录。
- 顺手：recall_count 重复计数已去掉 context.py 注入阶段 register_recall（test_context_build_does_not_count_recall）。
- 验证：后端全量 pytest 290 passed；check_strings 全过（300 keys）；CI 以新 HEAD 的 Android+Backend run 为准。
- 残余不变：proration/linkedPurchaseToken 真换档未做（入口已禁用防误触）、商店真机验单未做、繁体危机模板仍简体、英文种子未逐字审。

## 追加：第三轮修复（A9 devices.plan 缓存同步竞态，2026-12-20 夜）

第二家第二轮复核：A9 CAS 本身 PASS，但 devices.plan 缓存同步读写分离——旧线程算出 free 后新线程写 premium、旧线程再写回 free，订阅记录正确但缓存错误，A9 不完全通过。

### 修法

- 缓存同步收进订阅写事务：billing 不再传预计算档位，改传 `_plan_resolver`（`_entitlement_from_rows` 的档位派生，单一逻辑源）；`database._sync_plan_cache_in_txn` 在同一连接事务内读最新订阅行、重算、写 devices.plan 后才提交。CAS 路径 rowcount=0（stale/duplicate）不触缓存。
- 全部写路径覆盖：Apple 通知（CAS）、Google verify / RTDN / Apple verify（upsert）均走同一机制；upsert 另加 `BEGIN IMMEDIATE`，修同类竞态的另一面——并发首写同一 purchase 的 read-then-insert UNIQUE 碰撞。
- 旧的独立缓存同步函数 `_sync_device_plan_from_subscription`（接受预计算 plan）已删除；resolver 必须是 app.billing 自有函数，外部 resolver 在事务内被拒且整笔回滚（test_no_direct_plan_flip_path）。

### 测试证据

- test_plan_cache_sync_is_inside_cas_transaction：可控屏障把 EXPIRED 线程停在 CAS 事务内（CAS 已落地、缓存未写），断言 DID_RENEW 被写锁挡住无法交错；放行后最终 entitlement premium/active 且 devices.plan == premium。
- test_apple_notifications_concurrent_newer_wins 补断言 devices.plan == premium。
- test_plan_cache_consistent_under_concurrent_upserts：verify/RTDN 路径双线程交替 active/expired 共 20 写，最终 devices.plan 与 current_tier 一致。
- 验证：后端全量 pytest 292 passed；check_strings 全过（300 keys）；CI 以新 HEAD 的 Android+Backend run 为准。
