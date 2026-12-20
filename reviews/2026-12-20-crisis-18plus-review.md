# 笔友合规修复核查包：关闭 age-only 注册 + 危机转介协议（2026-12-20）

分支：`fix/crisis-protocol-18plus`（基点 birthdate-backend HEAD 6962edb，独立 worktree）
流程：实施方自测 → 我方复核 → Gemini / ChatGPT 两家核查 → 用户批准 → 才合 main。未 push、未合 main。

## 背景（已核实，不在本轮核查范围）

现行 App 注册填出生日期、未满 18 后端拒绝；人物列表/照片/信件/关于页/隐私政策均标注 AI 生成·虚拟人物。本轮只修两个缺口：

1. 后端旧客户端 age-only 兼容路径仍允许 14–17 岁 minor_mode 注册。
2. 无自杀/自伤危机转介协议。

## 改动清单

### 缺口 1：新注册只接受 birth_date 18+

- `backend/app/database.py` `get_or_create_device`：
  - 新设备只接受 `birth_date`（18+，年龄由出生日期推导，出生日期加密存、接口只暴露 is_adult，行为不变）。
  - `age` 单独传（无 birth_date）对新设备一律拒绝，错误信息 `birth_date is required for new registration; age-only registration is no longer accepted`，无论声明年龄多少（13/16/30 都拒）。
  - 删除 `MIN_AGE = 14`。
  - 新增 `allow_unknown_age` 参数，仅供匿名只读浏览：既不传 age 也不传 birth_date 时创建 age=NULL 的设备，minor_mode=1（保护性默认），is_adult=None、age_source="unknown"。
  - 已存在设备直接返回原行，不重新设门（老账号不受影响，含旧 minor_mode 行）。
- `backend/app/main.py`：
  - `_resolve_registration_age`：无 birth_date 直接抛 `ApiError(400, "birth_date_required", "请填写出生日期，必须年满 18 周岁才能注册")`。注册流程中该检查在验证码消费之前，拒绝不烧验证码（有测试）。
  - `auth_device` 三路：已存在设备→原样返回；新设备无 age 无 birth_date→匿名只读设备；新设备声称年龄→走出生日期 18+ 门，age-only 抛 birth_date_required。
  - 匿名只读不变：能看人物列表，发信仍 403 anonymous_letter_forbidden，不赚积分（有测试）。
  - age_source 新增 "unknown"（匿名未知年龄），老行仍 "legacy_age"。
- `backend/app/errors.py`：新增稳定错误码 `birth_date_required` 及 detail 推断规则；旧码 age_required/underage_refused 保留在注册表标注 legacy（不再发出），保证旧客户端映射不崩。
- App `ErrorMessages.kt`：birth_date_required 映射到既有 AGE_INVALID 文案。
- 根 README：删除过时「未满 14 岁拒绝、14–17 minor_mode」说明，改为 18+ 出生日期门 + 匿名只读 + 危机协议说明；API 表 auth/device 行同步。

### 缺口 2：危机转介协议

- 新增 `backend/app/crisis.py`：
  - `detect_crisis(text)`：保守明确表达词表（中英文：自杀/不想活了/活着没意思/想伤害自己/kill myself/want to die/suicidal 等）；先剥离明确否定与预防讨论（不想自杀/自杀预防/not suicidal 等）再匹配；普通低落（心情不好/压力大/想哭/失眠）不触发（有参数化测试）。
  - `CRISIS_RESOURCES` 按地区配置：CN=全国统一心理援助热线 12356、北京心理危机研究与干预中心 010-82951332、紧急 110/120；预留 US=988/911。`CRISIS_REGION` 环境变量选择（config.py，默认 CN），注释写明部署地区上线前须核对号码。
  - `crisis_reply_text(character_name)`：固定人工审定模板，第一人称知己口吻，明说自己是 AI 虚拟人物、不是咨询师、不能替代真人帮助，给热线、鼓励联系信任的人/去急诊；不含任何方法、鼓励、恋人表述；通过既有 `validate_reply` 内容过滤（有测试）。
- 接入点（最小侵入，两个点）：
  - `main.send_letter`：发信时检测，命中则回信到期日改为当天（不等慢信 1–3 天周期），且发信响应立即带 `crisis_resources` 字段，热线信息不等回信。检测本身不记录任何东西。
  - `replies.process_due_replies`：生成前检测，命中则完全跳过 LLM 自由生成与记忆整合（consolidation），直接存模板回信；同时覆盖协议上线前已排队的危机信。后台只记聚合计数 `violation_stats` 类型「危机转介」（date/type/count，无文本无设备，沿用 classify_violation 聚合模式），每封危机信记一次（回信时记，发信时不记，避免双计）。
- 隐私政策公开：`backend/app/email_auth.py` PRIVACY_TEXT 与 App `privacy_policy.txt` 同步更新（2026-12-20，两处逐字一致、仍 ≤600 字——为腾出危机段落压缩了其他句子，未删任何既有承诺）：新增危机处理段（加快回信+热线 12356+只统计次数+不能替代专业帮助+110/120）。
- 根 README 同步危机协议说明。

### 测试改动

- 新增 `backend/tests/test_crisis_protocol.py`（16 项）：检测命中/不误判参数化、模板安全完整、发信响应带热线+当日到期、回信不调 LLM（mock 抛错断言）、聚合计数 +1 且表结构无文本列、普通低落信走正常 LLM 路径。
- `test_birthdate_gate.py`：legacy age-only 两项改写为「age-only 注册被拒（30/16/13/无年龄）+ 拒绝不烧验证码」；老账号测试改为直插旧行模拟（旧 minor 账号仍可登录、旧设备仍可认证）；新增匿名只读设备测试（能浏览、不能发信）。
- 其余测试文件注册辅助函数从 age 改为 birth_date；test_penpal/test_error_codes 年龄门预期更新。

## 设计取舍（请核查方重点看）

1. **匿名未知年龄设备**：任务要求 age-only 新设备一律拒绝、且不破坏匿名只读浏览。现行 App 首次启动只传 device_id（不传 age），此前新设备其实会被旧门拒绝。取舍：无 age 无 birth_date = 匿名只读（age NULL），声称年龄才进 18+ 门。只读由既有 _is_registered 强制（发信/积分/关系全拦），年龄门在邮箱注册处。minor_mode 对未知年龄默认 1。
2. **危机回信不用 LLM**：模板可控、可审、 无 LLM key 也能发；代价是回信不针对来信内容个性化。共情+转介优先于个性化。
3. **发信响应立即带热线**：慢信回信最快也要等调度（小时级），热线信息不能等。App 端尚未消费 crisis_resources 字段（本轮只加了错误码映射），字段为增量添加，旧 App 忽略；App 展示是后续项，已列残余风险。
4. **检测词表保守**：只抓明确表达，宁可漏掉隐晦表达也不误伤普通低落；否定剥离只处理最常见的几种说法。词表不是医学筛查工具，隐私政策与模板均未声称能识别所有危机。
5. **危机信跳过记忆整合**：避免危机内容被蒸馏进 persona 记忆；但来信原文仍按既有规则加密保存、后续上下文节选仍可能带到（既有行为，未改）。
6. **隐私文本压缩**：600 字上限是既有测试约束；压缩只改措辞不删承诺，请核对新旧文本承诺等价。

## 测试结果

- 基线（改动前，6962edb）：105 passed。
- 改动后：**122 passed**（backend 全量 pytest，含新增危机 16 项与改写的年龄门测试），2 warnings（既有 Starlette 弃用警告）。
- 未做：App 编译（仅改 ErrorMessages 一行映射+隐私文本）、真机、生产部署验证。

## 给 Gemini / ChatGPT 的核查问题清单

只核本轮改动项，按 P0（必须修）/P1（应该修）/P2（建议）分级，每条给出文件与行号依据；无问题请明确说「无 P0/P1」。

1. 年龄门：是否存在任何新设备/新账号绕过 birth_date 18+ 的路径（auth/device、auth/register、直调 get_or_create_device、merge_device_data、linked anonymous device）？
2. 匿名未知年龄设备：只读是否真的全覆盖（发信、积分、关系、解锁、拉新、process-due）？minor_mode=1 + age NULL 会不会在某条路径被当作成年或导致崩溃（age 为 None 的算术/比较）？
3. 老账号：旧行（age-only、minor_mode=1、无 birth_date）登录、认证、发信是否都不受影响？
4. 错误码契约：birth_date_required 的 detail/code 与 errors.py 推断规则、App 映射是否一致；旧码保留是否合理？
5. 危机检测：词表误判/漏判边界（否定句、转述他人、新闻讨论、英文变体、繁体、拼音、空格拆字）——哪些是 P0/P1，哪些可接受？
6. 危机回信模板：措辞是否安全（无鼓励/方法/保证、无恋人表述、明确 AI 身份与非咨询师、热线正确呈现）；12356 与 010-82951332 的标注方式是否恰当？
7. 时序与计数：发信检测+回信检测是否可能双计或漏计；危机信当日到期后调度是否真能当日回；process-due 手动触发与 scheduler 两条路是否都覆盖？
8. 隐私：危机处理是否只记聚合计数；模板回信与来信的存储/上下文/记忆整合处理有无新增泄露面；隐私文本新旧承诺是否等价、危机段披露是否充分？
9. 回归：普通信件路径、注册/登录、匿名浏览、积分、关系阶段是否被本轮改动影响（对照测试改动是否掩盖了真实回归——尤其把辅助函数 age→birth_date 的批量修改）？

## 残余风险（实施方自报）

- App 未消费 crisis_resources 字段：用户发信后要等回信才看到热线（回信当日、调度小时级）。建议下一轮 App 在发信响应含该字段时立即弹窗展示。
- 检测词表覆盖有限：隐晦、繁体、谐音、拆字表达会漏检；这是保守取舍，非医学筛查。
- 热线号码需部署时按地区复核（12356 为全国统一心理援助热线、010-82951332 为北京中心，均按任务给定写入，未独立拨测）。
- 旧客户端若仍以 age-only 注册会被拒并看到 AGE_INVALID 文案（文案未专门解释需填出生日期），属预期行为，文案可后续优化。
- 未编译 App、未真机验证、未部署。

---

## 第二轮整改（两家核查意见合并，2026-12-20 晚）

第一家：1 P0 / 3 P1 / 5 P2。第二家追加：App 出生日期注册 P0 等。逐项处理：

### 第一家
- **P0 危机原文跨轮进 LLM**：已修。`context.build_reply_context`（及 dict 版）过滤用户危机信与 AI 危机模板回信（不留占位）；`evolution.run_consolidation` 过滤 events 中危机信/模板（用全文检测，避开 events_since 120 字截断）。回归测试断言下一轮上下文与 consolidation prompt 均不含危机原文与热线。
- **P1-1 App 文案 14 岁**：已修。err_age_invalid 中英改为 18+ 出生日期口径；ErrorMessages DETAIL_RULES 补 `birth_date is required`。
- **P1-2 危机回信时序空窗**：已修。`send_letter` 命中危机同步落库模板回信（`replies.deliver_crisis_reply`），不等小时级 scheduler；process-due 保留兜底。
- **P1-3 繁体漏检+英文拼词**：已修。`_normalize` 极简繁转简映射覆盖词表/否定词表用字；英文否定剥离改空格替换。补繁体命中、繁体否定不误报、英文否定不误报测试。
- **P2 referrals 匿名拦截**：已修（并入第二家权限矩阵）。
- **P2 否定词补充**：已补「不是想自杀」「don't want to kill myself」（及 do not 版）；转折句「我不是想自杀，我是真的想死」仍命中，有测试。
- **P2 紧急提示**：模板与资源 note 补「或当地紧急电话」。
- **P2 老账号发信测试**：已补 POST /letters 201。
- **P2 scheduler 并发锁**：未做独立锁；但第二家幂等整改的原子领取（见下）已消除重复回信/双计竞态，scheduler 本身的并发调度仍属既有架构问题，留待后续批次。

### 第二家
- **P0 App 出生日期注册**：已修。从主工作区暂存区只读导出 patch 并入本分支（ErrorMessages 手工合并）：AccountScreen 出生日期输入+日期选择、checkBirthDate 本地校验、按钮以 OfAge 为条件（不再 age>=14）、Repository/ViewModel 传 birthDate、RegisterRequest.birthDate 序列化为 birth_date；后端仍独立算年龄。含 BirthDateTest/ErrorMessagesTest 新增用例。**App 单元测试未能运行**：本机无 Java/Android SDK（java: command not found）；已跑 app/check_strings.py 全过。需在有 Android 环境处补跑 testDebugUnitTest 与编译。
- **P1 危机热线进 App**：已修。LetterDto.crisisResources；WriteLetterViewModel 成功/失败两路都取热线，WriteLetterScreen 立即 AlertDialog 展示（中英文案）。后端危机检测提前到业务规则之前：未注册/已有未回复/超上限/未解锁/名额满/内容不合法被拒时，错误响应经 ApiError.extra 附带 crisis_resources；有后端测试（匿名 403 与每日上限两路）。
- **P1 匿名只读权限矩阵**：已修。`_require_registered` 统一覆盖 read_letter、process_due（核对为用户设备鉴权、非管理员用途）、end/reconnect_relationship、record_referral；匿名 403 anonymous_letter_forbidden，已注册正常，有矩阵测试。
- **P1 危机回信幂等**：已修。`mark_letter_replied` 改原子领取（UPDATE 带 status='in_transit' 并查 rowcount），领取成功才建回信与记计数；普通 LLM 回信同样先领取再落库。重复 process-due 测试：只一封回信、计数只记一次、二次领取返回 None。
- **P1 地区热线**：12356 note 改「服务时间以当地公布为准」；未知/未配置 CRISIS_REGION 不回退 CN 号码、也不报错（产品决定：配置缺口不向用户暴露无关报错），改为通用指引「暂未获取当地统一援助热线：请联系身边信任的人（立即危险先拨当地紧急电话）」；有测试。
- **P2 否定词**：补「我不想死」「我不想伤害自己」，有测试。
- **P2 模板运行时校验**：`deliver_crisis_reply` 经 `_crisis_text` 调用 validate_reply，失败记内部错误日志并降级为更简安全模板（同热线、同 AI 身份披露），降级模板再失败则仍发原模板——危机回信永不因校验失败而缺席。
- **P2 模板结尾**：改为强调现实支持（联系信任的人/专业热线、不把虚拟人物当唯一支持），AI 身份与热线段不变。
- **P2 测试 helper 清理**：删除 test_account_linking/test_penpal/test_photos/test_letters_read_delivery/test_error_codes/test_email_auth 中无效 age 参数（已核对全部调用方均为默认年龄）。
- **隐私政策删承诺指控**：第二家已撤销；已核对两项承诺仍在两份副本中，本轮未动隐私文本。

### 本轮测试
- 后端全量 pytest：**135 passed**（上轮 122，新增 13），2 warnings（既有弃用警告）。
- App：check_strings.py 全过；单元测试/编译因无 Java/Android SDK 未跑（见上）。
- 未合 main、未部署、未真机验证。

## 第三轮（第二家第二轮复核 2 项 P1 + P2 收口）

基点 a6d182c（其后 e5d68da 为 CI 工作流加单元测试步骤；GitHub Actions run 50610233063 已跑通 testDebugUnitTest + assembleDebug，App 编译残余已清）。第一家第二轮复核无 P0/P1，仅 2 个轻微 P2，其中 ErrorMessages 映射一项本轮顺带修（见下）。

- **P1-A 事务原子性**：已修。新增 `database.claim_and_create_reply`：条件领取（status='in_transit'+rowcount）、可选聚合计数（`_record_violation`）、回信插入（`_insert_reply_letter`）在同一连接同一事务内提交，任一步失败整体回滚、原信保持 in_transit 可重试。危机路径（`deliver_crisis_reply`）与普通 LLM 回信路径均改用之；`mark_letter_replied`/`create_reply_letter`/`record_violation` 保留兼容。测试：模拟插入阶段 encrypt 抛错，危机与普通两路均断言原信仍 in_transit、无回信、计数未增，重试成功且只一封回信/只记一次。
- **P1-B 历史危机记忆隔离**：已修。新增 `crisis.contains_crisis_content`（detect_crisis 或 is_crisis_template 命中）；`build_reply_context` 与 `build_reply_context_dict` 过滤含危机内容的 memories、persona summary 命中则不放入（回退默认句/空）；`run_consolidation` 传给 `_consolidation_prompt` 的现存 memories 同样过滤；`_rule_based_summary` 取 top memory 前也过滤，避免历史危机内容被写回 summary。测试：预置含危机内容的 memory 与 persona summary，断言回信上下文（字符串与 dict 版）及 consolidation prompt 均不含其文本，普通 memory 不受影响。
- **P2 GET /unlocks 匿名副作用**：已修。`evaluate_unlocks(device_id, grant=...)`，匿名设备 grant=False 只计算 entitled 不写 unlocks 表（与只读边界一致且不改变接口形态）；已注册照常落库。测试：带 100 积分的旧匿名设备 GET /unlocks 返回 entitled 且 unlocks 表零写入。
- **P2 ErrorMessages 映射**（第一家）：新增 ErrorKey.BIRTH_DATE_INVALID→err_birth_date_invalid、BIRTH_DATE_FUTURE→err_birth_date_future，错误码映射与 DETAIL_RULES（英文 detail 与后端中文 detail）一并补；check_strings.py 全过（ErrorKey 48 项全映射）。
- **产品边界（本轮不做，明确记录）**：匿名用户无信件输入入口，危机资源展示依赖注册用户发信路径（成功/被拒两路弹窗）；不另设匿名公共求助入口。CRISIS_REGION 是部署地区配置，单部署服务单一地区；跨地区用户所在地识别列为后续产品项。

### 本轮测试
- 后端全量 pytest：**139 passed**（上轮 135，新增 4），2 warnings（既有弃用警告）。
- App：check_strings.py 全过；Kotlin 改动经 GitHub Actions 工作流验证（见提交后 CI）。
- 未合 main、未部署、未真机验证。
