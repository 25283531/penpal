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
