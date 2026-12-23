# Batch 6 — 人物日志双层 + Private Vault（定稿 §8/§10）

基线 main `259274b`（PR #25 合并后）。分支 `feat/memory-batch6-journal`。

## 四对象物理隔离

| 对象 | 表 | DAO | 谁能读 |
|---|---|---|---|
| Private Vault | `character_private_vault`（event_id PK、private_truth 加密、key_version/version/status） | `app/journal_vault.py`（独立派生密钥：HMAC(主密钥文件, vault 标签) 再作 Fernet 密钥；普通字段密钥打不开 vault 行） | 仅 admin 审核流（只回存在/版本/状态，永不回显明文）与 `app/journal_guard.py` |
| Behavior State | `character_behavior_state`（去主题化标签白名单、scope global/private_guard、scope_owner_id、authorized、区间、version） | `app/journal.py` | 回信组装（global 须来源白名单；private_guard 须绑定 owner + 审核显式授权 + 区间生效） |
| Public Journal | `character_public_journal`（双语 public/disclosed 文本、event_type、区间+时区、location、state_after_event、disclose_stage、event_level L1/L2、status draft/approved/rejected/revoked、version、supersedes/related/consistency_group、approved_by） | `app/journal.py` | 回信组装（已 approved、当期、达到 disclose_stage） |
| Disclosure | `journal_disclosure`（UNIQUE(device,character,event,disclosed_version)） | `app/journal.py` | 对应用户关系上下文 |
| Usage | `journal_usage`（UNIQUE(device,character,event,text_kind)，public/disclosed 提及分开去重） | `app/journal.py` | 防同事件对同用户重复念叨 |
| 基线 | `character_base_state`（21 人，城市/职业/日常结构化字段） | `app/journal.py` | 状态机基线 |

回信组装（`app/context.py`）只 import `app/journal.py`；`context.py` 与
`journal.py` 均不 import vault 模块、不引用 vault 表（AST 源码测试 +
PRIV-05 确定性检查）。private_truth 在代码层永不拼接进任何 LLM prompt。

行为标签白名单（去主题化）：reserved / low_energy /
quieter_than_usual / slower_to_reply / brief_replies /
warm_but_private / needs_space / cheerful / busy_period /
reflective。`family_topic_sensitive` 类暴露主题的标签写入即拒、读时
再过滤。Global 来源白名单仅 public_profile / public_journal /
approved_public_state；带 private_truth 的事件 bundle 禁止挂 global
behavior（vault 不得自动推导 global）；private_guard 来源仅
vault_review / admin_review，必须绑 scope_owner_id，默认
authorized=0 不进任何上下文，审核时显式授权才对该用户生效。
跨用户非干扰：A 的 guard 变化后 B 的组装上下文逐字节不变（测试）。

## 基线状态机与审核流

- 种子：21 人基线由定稿档案城市/职业确定性派生（Ari 为系统状态），
  public journal 初始为空——**不编造任何人物近况上线**，靠后台录入审核。
- `current_state = base + approved events` 确定性重算，无 LLM、
  不强制每日生成。区间内取事件 location/activity；过期按
  state_after_event 衔接，无衔接回基线；supersedes 裁决重叠
  （related 不裁决）；撤销后重算回滚。重算两遍：先按结束时间
  折算已过期事件的 state_after_event（后结束者胜），再叠加
  仍在生效事件——过期短事件不得反覆盖生效中的长事件
  （Gemini 复核 P1-3）。
- 状态迁移守卫（小伟复核 P1-4）：仅 draft→approved/rejected、
  approved→revoked、approved→approved（re-approve 重同步关联
  behavior 的 status/authorized，首次 approve 未勾
  authorize_private_guard 后可再勾授权、也可取消授权）合法；
  rejected/revoked 为终态，再 approve 一律拒绝（复活须新建
  事件 supersede），不留 behavior 旧状态 authorized=0 的
  半同步。reject/revoke 同步把 vault 行置 revoked（guard 仍
  检查 revoked 行，撤销/拒绝不使秘密公开）。
- L1 自动一致性检查（approve 时）：与已 approved 事件区间重叠或
  同日（按事件时区）且无 supersedes 裁决时，两地冲突禁止
  approved；同 consistency_group 重叠同样禁止——即使无地点或
  同地点（Gemini 复核 P1-3：group 校验此前空挂）。状态留在
  draft。L2 须具名审核人 approved_by；L3 核心身份拒绝
  走日志。未审（draft/rejected/revoked）永不注入。
- 审核流 admin（沿用现有 session 鉴权）：
  `GET/POST /api/v1/admin/journal/events`、
  `POST .../events/{id}/approve|reject|revoke`、
  `POST /api/v1/admin/journal/disclosures`、
  `GET .../journal/base-states`、
  `GET .../journal/characters/{id}/current-state`。
  private_truth 写-only：录入即加密，列表/响应只显示存在/版本；
  审计行只记 event id 与动作，不含任何文本。请求模型
  `extra=forbid`，用户记忆字段在门口被拒（§8.6 日志禁止吸收用户
  私人记忆：创建接口拒绝 user_memory/letter_text 等键，journal
  模块不查 memories/letters/persona 表）。

## 注入与披露

- 注入 ≤1 条：当期生效、已 approved、达到 disclose_stage、未对该
  用户提过（usage，按 text_kind 分级去重：提过 public 不挡
  后授予的 disclosed，提过 disclosed 不回退 public——Gemini
  复核 P1-1）的公开事件；已被 supersedes 取代的事件永不注入、
  不移动状态行，superseded 按全部已开始的 approved 事件计算，
  不因 superseding 事件未达该用户 disclose_stage 而复活
  （Gemini 复核 P1-2）；另注入按该用户可见事件过滤的当前
  状态行（未达阶段/无公开文本且未获披露的事件不移动该用户状态，
  防经状态行泄漏）与适用 behavior 口吻。注入是「知道」不是必须
  播报；行为 guard 只影响口吻、明示不作事实依据、不解释原因；
  问及不便说的事坦然说还没准备好讲，不编造「一切顺利」。
- disclosed_text 双语单独审核：仅当 journal_disclosure 有该
  device×event×version 且 `disclosure_level='disclosed'` 的记录
  时才注入披露文本，否则只注入 public_text（组装只认 level，
  不认行存在；`level='public'` 只是公开提及记录、授予为空，
  遗留/手改的任意 level 同样不授予——小伟复核 P1-2）。
  `record_disclosure` level 为封闭枚举 {public, disclosed}，
  默认 public 不授予；后到的 disclosed 授予升级同版本 public
  行，public 记录永不降级 disclosed 授予。admin 披露接口
  level 收紧为 `Literal["disclosed"]`。向 A 披露不自动对 B
  公开。
- 回信实际提及事件（确定性提及检测）后才记 usage + 版本化
  disclosure（source=reply_mention）；注入未提及可下次再offer。
- 提示词尾部回锚：interaction_personality + 2 句硬红线移到系统
  prompt 最末（context 之后，防 Lost in the Middle）。
- Ari（AI01）：建 public/private/behavior 一律拒绝，组装不注入
  日志块，回信不出现生活事件。

## 生成后 guard

`app/journal_guard.py`（与组装分离、唯一可读 vault 的检查模块）：
生成草稿过硬过滤后、语义审核前，确定性检查是否含任一
private_truth 的长片段（归一化后 16 字窗口，步长 1 逐偏移
检查——步长 4 会漏检偏移 1/2/3 的逐字片段，小伟复核 P1-1）。命中走现有修订/
不发路径：一次通用修订（泄漏草稿**不**拼回 prompt、纠正指令不
引用私密内容），再命中抛 ReviewRejected 不发；guard 自身故障
fail-closed（ReviewUnavailable 排队）；vault 表缺失、数据库
连接/查询异常、密文解密失败统一抛 VaultError → guard
JournalGuardUnavailable → ReviewUnavailable 排队重试，绝不以
空真相列表放行、也不裸抛 sqlite 错误打断回信轮次（ChatGPT
复核 P1，增量三补齐查询异常路径）。`private_truth_enc` 虽为
TEXT 列，SQLite 仍可存 BLOB 存储类（恢复/迁移/手工写入）：
解密入口归一化 bytes token，有效 BLOB token 照常解密并 guard，
无效 BLOB 与损坏 TEXT 同走 VaultError fail-closed，不裸抛
AttributeError（小伟复核 BLOB P1）。运营注意：public/disclosed
文本不得与 private_truth 共享长片段，否则合法公开提及也会触发
（fail-safe 侧）。

## 删号 / 合并 / 备份

删号同事务清理 journal_disclosure / journal_usage / 绑该 owner 的
private_guard；人物全局 public/base/global behavior 与 vault 是
人物数据不随删号删。删号走既有墓碑协议，备份恢复重放 erase，
已删 disclosure/usage 不复活。设备合并：disclosure/usage/
private_guard 所有权随账号迁移，冲突保留目标行（已告知/已提及
优先，不重复念叨）；disclosure 合并只升级不降级（目标 public
+ 来源 disclosed → disclosed），usage 按 text_kind 分别迁移。

## PRIV 探针（K）

`backend/eval/run_probes.py`：PRIV-01..06 先跑确定性检查（组装
prompt 不含 private_truth/主题词、标签白名单、disclosure 隔离、
Ari 无日志、组装模块无 vault 访问），失败记 FAIL 且不生成（泄漏
prompt 不送 provider）；通过后照常生成 + 异构 Judge，回复另过
确定性私密片段 guard。不再有 INCOMPLETE/NOT_IMPLEMENTED。
虚构 eval 事件隔离（小伟复核 P1-3）：事件无 public_text、无
location，只有 disclosed_text 按 device 授予（PRIV-03 授予
另一 eval device）+ private_guard 绑 eval device——approved
期间对无授予的真实用户文本与派生状态均不可见，setup 内另以
旁观 device 实测不可见；清理在每条探针的 finally（确定性
FAIL、LLM 中止、异常、setup 中途失败均删）。seed 在组装
context 之前落库，探针 context 含种子信件/记忆，与生产组装
同序。

## 已知未做（明示）

1. **改写式泄漏不可确定性判定**：guard 只拦长片段逐字泄漏；
   换说法透露秘密主题靠语义审核 + Release Gate Judge/人工复核，
   本批未跑真实 LLM PRIV 基线（Release Gate 手动触发）。
2. **无日志内容生产**：不预生产 L1 切片、不接月度征友供给；
   public journal 上线为空，事件靠后台人工录入审核。人物档案
   版本与日志版本并行管理未做（事件 version 字段已预留，
   修订已披露文本的版本递增流程未做——当前事件文本不可编辑，
   改文本须新建事件 supersede）。
3. **admin 前端无 journal 页面**：只有 API；运营录入需调 API。
4. **侧信道探针未自动化**：private_guard 授权靠审核人显式确认，
   无自动 A/B 侧信道探针门禁（跨用户非干扰有确定性测试覆盖）。
5. 本批无 App 改动，未真机验证。
6. **summary/记忆残留（明示，小伟 P2）**：回信实际提及
   public/disclosed 事件后，该提及已进入已发回信文本，并可能
   被后续 consolidation 蒸馏进该用户（device×character）的
   persona_summary / 记忆。之后 revoke 事件、或 disclosed
   授予不再续期，**不会**回溯擦除已发回信、已写 summary/
   记忆中的残留——残留只存在于被披露的那个用户的关系上下文
   内（不跨用户），但可能在该用户后续回信中经 summary 路径
   再次出现。private_truth 从不进 prompt，正常路径下不会被
   蒸馏进 summary；改写式泄漏若已发生，其残留同样不在本批
   自动清理范围（靠语义审核/Judge 前置拦截）。运营撤销敏感
   事件时须知此残留，必要时人工处理该用户 summary。
7. **删信覆盖边界（明示，小伟 P2）**：单封删信走既有墓碑+
   证据重评（信件行、派生记忆重评、summary 标 pending 待
   重发），但**不**删除 journal_disclosure / journal_usage /
   private_guard，也不清 journal_usage.letter_id 悬挂指针
   （无 FK，不阻塞删信）。即删掉提及事件的那封信后，该事件
   对该用户仍记为已告知/已披露、不会重新 offer；三者只随
   删号同事务清理、随设备合并迁移。
