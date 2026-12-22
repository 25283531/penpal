# Batch 4 — 加密向量 + 混合召回（定稿 §4 / §2.1）

基线 main `9e40fdd`（Batch 3 合并后）。分支 `feat/memory-batch4-a`。

## 选型核实（2026-12-22，实施前）

- SiliconFlow `BAAI/bge-m3`：OpenAI 兼容 `POST /v1/embeddings`，1024 维，
  100+ 语言；模型页当时标免费（有限流，目录可能变）。生产已有
  SiliconFlow key（生成+审核），默认自动选它。
- 阿里云 DashScope `text-embedding-v4`：兼容模式 `/embeddings`，
  默认 1024 维，北京区牌价约 ¥0.5/百万 token（v3 同价）。
- 混元/智谱未核实 embedding 端点，**不作向量目标**；显式指定会报错，
  不静默换家（与 Batch 3 审核同口径）。

## 数据模型

`memory_embeddings`（§2.1）：`revision_id` PK + 复合 FK
`(revision_id, memory_id, device_id, character_id)` → `memory_revisions`；
`embedding` 为单位归一化 float32 的 Fernet 密文 BLOB，零明文落盘；
含 provider/model/version/dimension/created_at/eligible 及回填
attempts/last_error_code/next_retry_at。`memory_anchor_events` 记录
anchor 变更日志。`memory_settings.embedding_enabled` 为用户按人物开关。

## 生成与回填

- 调度器每 pass（5 分钟）`process_embedding_backfill(limit=20)`：
  当前 revision 无向量 / 模型版本不符 / 失败退避到期者批量向量化。
  只发记忆短文本，不带用户/人物/设备标识（内容本身可识别，不称匿名化）。
- 门禁顺序：全局开关+可用供应商 → 用户开关 → 内容资格
  （危机派生永不向量化，已有向量删除）→ 高敏感资格
  （health 前缀 fact_key/emotion/危机及健康·家庭矛盾等敏感文本
  只走关键词，记 eligible=0 行）。
- 双审修复轮：来信查询文本走同一高敏感门禁（敏感来信不发查询
  向量、该次召回走关键词；embed_query 内复检）；回填写回在
  BEGIN IMMEDIATE 内原子复检 current_revision/disabled/faded/
  用户开关/有效资格，关开关与删向量同事务，失效（ineligible/
  pending/deletion_pending）同事务删向量 + 回填 pass 兜底清扫；
  设备合并后开关为 0 的人物向量同事务删除。查询向量单次尝试、
  总超时上限 5 秒后回退关键词。
- 失败：单次调用重试 ≤2 次；行级 attempts + 5m→30m→6h 退避；
  置空待回填，永不阻塞回信。
- 新 revision（PATCH/纠正/supersede 等）同事务删旧 revision 向量；
  停用同事务删向量+解除 anchor；删除记忆/删号/设备合并全覆盖。
  重新启用恢复原 revision，回填重算。
- 换供应商/模型：旧向量按 (model, version) 匹配失效、不可见，
  回填全量重算，不混用。

## 混合召回（context.select_memories）

先资格过滤（disabled/失效状态不注入），再评分：
`0.35·语义 + 0.20·关键词 + 0.15·importance + 0.15·recency + 0.15·confidence`
（confidence high=1/medium=0.6/low=0.3；recency 按 kind：
profile/milestone 不衰减，progress/note 快衰减）。
无向量记忆的语义权重并入关键词，同尺度评分不系统性垫底。
disputed / 过期计划评分减半（冲突背景/过往计划，不冒充当前事实）。

配额：anchor 常驻（生命周期有效：高置信+active+未过期+非 disputed
的 profile/milestone，硬上限 5 + 800 token 预算）+ 召回至 12 条
（含 2 探索位）+ insight ≤1。anchor 由 `refresh_anchors`
（调度器每 pass）按 importance+最近确认重算前 5，变更留日志；
supersede/disputed/停用/删除立即解除。注入时再验生命周期，
过期 flag 不骑乘。

性能：向量写时归一化，召回为点积；解密向量进程内缓存
（每 call 以 DB 查询结果为准校验 revision 集合，删除/停用/
PATCH/换模型不复活旧向量），300 条评分目标 <20ms。

## 用户开关与隐私

- App API：`PUT /api/v1/memories/settings` 新增可选
  `embedding_enabled` / `keep_existing_embeddings`（旧客户端兼容）；
  列表接口回显开关。关闭默认删已存向量；显式保留仅免重开时重算，
  关闭期间不参与召回（无本地查询模型）。
- 隐私政策公开页中英 + App 摘要 + raw 文件同步披露向量数据流、
  高敏感不发送、关闭语义、供应商保留口径、删号不撤回已处理数据。

## 验收

- 单元测试 `tests/test_batch4_embeddings.py`（脚本化向量替身）。
- 难例集 `eval/recall_probes.jsonl`（30 记忆 + 25 同义/跨语言查询，
  关键词基线 Recall@5 36%）；`eval/run_recall_probes.py --run`
  在服务器用真实供应商测：Top-5 相对提升 ≥30% 或绝对 ≥85%。
  CI 只验数据集与基线，不声称测过模型质量。

## 已知取舍

- 查询向量每封回信 1 次小调用（无向量存量时不发）；失败回退关键词。
- anchor 自动晋升只认 profile/milestone 高置信事实，不足 5 条不凑数。
- 高敏感判定为规则式（health 前缀 fact_key/kind/危机词/健康·
  家庭矛盾等中英敏感词网），存量记忆与来信查询共用同一门禁；
  仍非语义分类器，新颖表述可能漏网，误伤代价仅为该次关键词召回。

## 双审第二轮修复（8b8de37 之后）

- lineage 来源收紧到 pending（不止 ineligible）时，后代记忆向量
  同事务删除（后代自身资格记录不动，来源恢复即恢复有效资格）；
  `load_vectors` 与回填清扫均按有效资格（lineage 继承）过滤，
  不只看记忆自身记录。
- 高敏感词网加繁体→简体本地归一化，zh-Hant 健康/家庭冲突文本
  （確診高血壓、鬧到要離婚、懷孕流產等）与简体同门禁。
- 危机词表补 `killing myself`、跳楼、遗书（跳楼机/跳楼价排除，
  繁体跳樓/遺書同检）。
