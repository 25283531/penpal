# Batch 5 — F 双维度演化 + 五离散性格标签 + summary 版本（定稿 §6/§7/§10）

基线 main `e5bad8d`（PR #24 合并后）。分支 `feat/memory-batch5-f-personality`。

## 五离散标签（app/personality.py）

不做多维浮点参数化；死字段 `pride` 已删（traits 只剩 warmth 兼容标量，
读旧数据时 pride 被丢弃）。每人物五标签，映射为中英双套具体行为句注入
回信上下文；`reply_length` 另映射生成 `max_tokens` + 字数提示
（short 900/700、medium 1600/1100、long 2500/1800，zh/en）。
硬约束（不恋人化、不编造定稿、Ari AI 身份诚实）不参数化、不随互动漂移。

21 人标定表定版（依据各人定稿 `interaction_personality` 标定，
改标签 = 改人物档案，须重跑区分度检查）：

| 人物 | reply_length | directness | comfort_style | initiative_style | humor_style |
|---|---|---|---|---|---|
| US01 Margaret "Maggie" Ellis | medium | balanced | accompany | moderate | light |
| US02 James Carter | short | blunt | action | reserved | serious |
| US03 Sofia Reyes | medium | balanced | action | proactive | natural |
| US04 David Kim | medium | blunt | action | moderate | serious |
| US05 Walter "Walt" Greene | long | balanced | perspective | moderate | light |
| US06 Earl Thompson | long | gentle | perspective | moderate | light |
| UK01 Clara Finch | medium | gentle | perspective | reserved | light |
| UK02 Thomas Reid | medium | blunt | action | reserved | light |
| UK03 Priya Sharma | medium | balanced | action | moderate | serious |
| CA01 Claire Dubois | medium | gentle | accompany | moderate | light |
| CA02 Noah Tremblay | medium | gentle | accompany | reserved | serious |
| CA03 Josephine "Jo" Cardinal | long | gentle | perspective | reserved | light |
| AU01 Sarah Mitchell | medium | blunt | action | moderate | natural |
| AU02 Liam O'Connor | medium | balanced | perspective | proactive | natural |
| AU03 Helen Papas | long | balanced | action | proactive | natural |
| SG01 Mei-Lin Tan（陈美玲） | short | blunt | perspective | reserved | serious |
| SG02 Nur Aisyah Rahman | medium | gentle | action | proactive | light |
| TW01 陳怡君（Yi-Chun Chen） | medium | gentle | accompany | reserved | light |
| TW02 林志豪（Chih-Hao Lin） | medium | balanced | perspective | moderate | natural |
| HK01 陳志偉（Daniel Chan） | medium | balanced | action | moderate | light |
| AI01 Ari | medium | blunt | accompany | moderate | serious |

档位词表：reply_length 短/中/长；directness 委婉/平和直率/犀利坦诚；
comfort_style 先陪伴/拆行动/拉远视角；initiative_style 克制/适度延展/
主动开话题（不连环问隐私）；humor_style 严肃/偶尔轻松/自然幽默
（悲伤时降频）。

21 人区分度（确定性离线检查，进 CI）：21 个五标签元组互不相同、
中英行为句块互不相同、每标签在全队至少取 2 个值（含后标定的
initiative/humor）。真实 LLM 回信的区分度是 Release Gate 人工/Judge
判断，不以离线检查冒充——本批未跑真实 LLM 区分度。

## 双维度演化（persona 扩列 + evolution.record_interaction）

- 维度 A 累计关系阶段：初识→熟悉→默契→知己，门槛沿用
  （默契 ≥7 封+深度≥2，知己 ≥15+深度≥3，危机信不计深度）。
  **阶段与 `relationship_depth`（深度分高水位）永不因断联/删信/
  深度分回落而降级**；只有用户明确重置才可重置（本批未新增重置入口）。
- 维度 B 联络节奏 `cadence_state`：`active`（≤30 天）→ `quiet`
  （31–90 天：久别重逢温和寒暄，不指责不催促不假设近况）→
  `dormant`（>90 天：先暖场问近况再续深聊）；dormant 后首封及时
  来信为 quiet 暖场、再下一封恢复 active（往来 1–2 封恢复）。
  阈值可配置 `memory.cadence_quiet_days` / `memory.cadence_dormant_days`
  （后台记忆设置，校验 1–730，运行时再钳制 quiet<dormant）。
  快照字段 `cadence_gap_days` / `last_interaction_at` 随每封来信更新，
  回信上下文读快照（回信延迟生成不丢暖场口吻）。
- `interaction_familiarity`（近期熟悉度）：断联超过 quiet 阈值后
  每满 30 天回落 0.05，地板按阶段 初识 0.2/熟悉 0.4/默契 0.55/
  知己 0.65；每封新信 +0.05 逐步恢复，上限按阶段
  0.4/0.65/0.8/0.95。上下文以熟悉度调亲疏口吻（替代旧 warmth 行为句）。
- 情绪标签直接驱动本封语气（context 关键词标记：grief/low/anxious/
  happy，中英）：悲伤/低落抑制幽默标签；不再给 warmth +0.05
  （consolidation 的 recent_low nudge 已删）。
- 用户表达不适（别问了/太私人/stop asking 等）→ 本封降低主动性；
  冲突（你根本不懂/别敷衍等）→ 修复口吻（承认感受、不争辩）。

## persona_summary 版本与回滚

- `persona_summary_versions`：每次 summary 变更同事务归档一版
  （加密正文 + 加密 unified diff + lineage 来源快照 sources_json +
  change_reason）；`persona.summary_version` 为当前版号。
  写入路径全覆盖：LLM 提炼与 rule 摘要经 publish 事务内的
  `write_persona_summary_conn`（正文+版本+lineage+资格同事务），
  `database.update_persona` 直写同理。未变更不铸版。
- 存量 summary 迁移为 v1，`sources_json=NULL`（出处未记录）。
  空列表 `[]` 与未传 `summary_sources` 同样是出处未记录，归一化
  为 NULL；直写不自动快照当前 lineage（小伟审核 P1-2）。
- `evolution.rollback_persona_summary(device, character, version)`：
  回滚铸新版（历史不重写）；fail-closed 门禁——目标版须有出处快照
  （NULL 拒绝）、目标文本过 banned/危机扫描、快照每个来源当前仍
  eligible（已删/失效来源阻断复活）、当前 summary 有效资格 eligible。
  回滚经 `commit_lineage_and_publish(replace=True)` 同事务切换
  lineage 边到目标版来源并在事务内复验来源资格/版本——回滚后
  删目标来源，门禁随即挡下复活文本（小伟审核 P1-1）。
  运营动作，暂无用户端入口。
- 删号删版本表；设备合并版本随胜出 persona 行走（落败行版本同删）。

## 验收对应（§10 Batch 5）

- 断联口吻探针 + 阶段不降：`test_cadence_context_notes_no_blame`、
  `test_record_interaction_cadence_and_familiarity_decay`、
  `test_stage_and_depth_never_downgrade_on_dip`。
- 标定表定版 + 区分度：`test_calibration_covers_21_*`、
  `test_distinctness_*`（离线确定性；真实 LLM 区分度未跑，见上）。
- summary 可回滚：`test_summary_versions_archive_diff_and_rollback`
  + 两条拒绝门禁测试 + 密文落盘测试。

## 三家审核修复（小伟/ChatGPT/Gemini P1）

- 回滚同事务切换 lineage 到目标版来源，事务内复验（P1-1）；
  空/未传 sources = 出处未记录，归一化 NULL 拒绝回滚（P1-2）。
- cadence 每封快照：letters.cadence_state_snapshot/gap，发送时
  写入，回信上下文按信快照（延迟生成不串话）；危机信不触发
  after_interaction（不计数、不消费暖场、不提炼）。
- 存量 persona last_interaction_at 回填最新用户信时间。
- 增量 summary 归档出处继承旧 lineage + 本轮输入。
- 同批 P2：cadence 阈值后台校验 quiet<dormant；回滚竞态由
  原子事务关闭。其余 P2（情绪子串误伤、finish_reason 截断
  检测、familiarity 衰减起始月、版本表保留策略、标定商榷）
  记下一批。
