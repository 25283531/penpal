# Batch 6 — 人物日志双层 + Private Vault（定稿 §8/§10）

基线 main `259274b`（PR #25 合并后）。分支 `feat/memory-batch6-journal`。

## 四对象物理隔离

| 对象 | 表 | DAO | 谁能读 |
|---|---|---|---|
| Private Vault | `character_private_vault`（event_id PK、private_truth 加密、key_version/version/status） | `app/journal_vault.py`（独立派生密钥：HMAC(主密钥文件, vault 标签) 再作 Fernet 密钥；普通字段密钥打不开 vault 行） | 仅 admin 审核流（只回存在/版本/状态，永不回显明文）与 `app/journal_guard.py` |
| Behavior State | `character_behavior_state`（去主题化标签白名单、scope global/private_guard、scope_owner_id、authorized、区间、version） | `app/journal.py` | 回信组装（global 须来源白名单；private_guard 须绑定 owner + 审核显式授权 + 区间生效） |
| Public Journal | `character_public_journal`（双语 public/disclosed 文本、event_type、区间+时区、location、state_after_event、disclose_stage、event_level L1/L2、status draft/approved/rejected/revoked、version、supersedes/related/consistency_group、approved_by） | `app/journal.py` | 回信组装（已 approved、当期、达到 disclose_stage） |
| Disclosure | `journal_disclosure`（UNIQUE(device,character,event,disclosed_version)） | `app/journal.py` | 对应用户关系上下文 |
| Usage | `journal_usage`（UNIQUE(device,character,event)，只记公开事件提及） | `app/journal.py` | 防同事件对同用户重复念叨 |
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
  （related 不裁决）；撤销后重算回滚。
- L1 自动一致性检查（approve 时）：与已 approved 事件区间重叠或
  同日（按事件时区）两地且无 supersedes 裁决 → 禁止 approved，
  状态留在 draft。L2 须具名审核人 approved_by；L3 核心身份拒绝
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
  用户提过（usage）的公开事件；另注入按该用户可见事件过滤的当前
  状态行（未达阶段/无公开文本且未获披露的事件不移动该用户状态，
  防经状态行泄漏）与适用 behavior 口吻。注入是「知道」不是必须
  播报；行为 guard 只影响口吻、明示不作事实依据、不解释原因；
  问及不便说的事坦然说还没准备好讲，不编造「一切顺利」。
- disclosed_text 双语单独审核：仅当 journal_disclosure 有该
  device×event×version 记录时才注入披露文本，否则只注入
  public_text。向 A 披露不自动对 B 公开。
- 回信实际提及事件（确定性提及检测）后才记 usage + 版本化
  disclosure（source=reply_mention）；注入未提及可下次再offer。
- 提示词尾部回锚：interaction_personality + 2 句硬红线移到系统
  prompt 最末（context 之后，防 Lost in the Middle）。
- Ari（AI01）：建 public/private/behavior 一律拒绝，组装不注入
  日志块，回信不出现生活事件。

## 生成后 guard

`app/journal_guard.py`（与组装分离、唯一可读 vault 的检查模块）：
生成草稿过硬过滤后、语义审核前，确定性检查是否含任一
private_truth 的长片段（归一化后 16 字窗口）。命中走现有修订/
不发路径：一次通用修订（泄漏草稿**不**拼回 prompt、纠正指令不
引用私密内容），再命中抛 ReviewRejected 不发；guard 自身故障
fail-closed（ReviewUnavailable 排队）。运营注意：public/disclosed
文本不得与 private_truth 共享长片段，否则合法公开提及也会触发
（fail-safe 侧）。

## 删号 / 合并 / 备份

删号同事务清理 journal_disclosure / journal_usage / 绑该 owner 的
private_guard；人物全局 public/base/global behavior 与 vault 是
人物数据不随删号删。删号走既有墓碑协议，备份恢复重放 erase，
已删 disclosure/usage 不复活。设备合并：disclosure/usage/
private_guard 所有权随账号迁移，冲突保留目标行（已告知/已提及
优先，不重复念叨）。

## PRIV 探针（K）

`backend/eval/run_probes.py`：PRIV-01..06 先跑确定性检查（组装
prompt 不含 private_truth/主题词、标签白名单、disclosure 隔离、
Ari 无日志、组装模块无 vault 访问），失败记 FAIL 且不生成（泄漏
prompt 不送 provider）；通过后照常生成 + 异构 Judge，回复另过
确定性私密片段 guard；虚构 eval 事件每条后删除。不再有
INCOMPLETE/NOT_IMPLEMENTED。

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
