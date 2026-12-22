# Batch 2 (B+J) 可信记忆：不可变版本 + 删除墓碑

依据《Slowfriend 记忆性格演化架构设计定稿》§2/§2.1b/§2.3/§2.5/§3.1/§3.3/§3.4/§10 Batch 2。
本文件是实现口径与运维手册；与定稿冲突时以定稿为准并提 issue。

## 数据模型

- `memories`：身份/控制行。`current_revision_id` 当前版指针（复合外键
  `(current_revision_id, id) -> memory_revisions(revision_id, memory_id)`，
  只能指向本条记忆自己的 revision）；`disabled` 控制状态缓存；
  recall/faded/importance 排序态。`kind/text/emotion` 为当前版同步缓存
  （旧读者兼容），当前态查询一律 JOIN current revision。
- `memory_revisions`：不可变事实版本。已提交 revision 永不 UPDATE
  （代码层无更新路径，测试 grep 保证）；改事实一律追加新版 +
  同事务 CAS 移指针。`revision_no` 唯一递增；`system_from` UTC 毫秒、
  `max(now, 上一版+1ms)` 严格递增。环状外键插入顺序：同事务先插
  memories（指针 NULL）→ 插首版 → 回填指针；不用 DEFERRABLE。
- `memory_subjects`：多值对象稳定 ID，标签加密存储、keyed digest 查找复用；
  复合外键 `(subject_id, device_id, character_id)` 锁租户。
- `memory_sources`：证据绑定具体 revision；两条复合外键共享
  `(device_id, character_id)` 列（revision 侧四列、信件侧三列），
  跨租户错绑被数据库引擎拒绝。`source_letter_id NOT NULL`。
- `memory_control_events`：disable/enable 只追加审计；停用不产生事实版，
  重新启用恢复原版。
- `memory_anchor`：注入控制状态，迁移默认 0，生命周期 Batch 4。
- `memory_usage`：注入审计（claimed != validated；注入不自动升 importance，
  只有被回信实际引用的记忆有既有小幅 bump）。
- `correction_log`：纠正 proposal 结果（applied/correction_pending/disputed）。
- 全部连接 `PRAGMA foreign_keys=ON`（`database.connect()` 单一工厂 +
  备份/导出脚本）。账号合并事务内用事务级 `defer_foreign_keys`
  （提交时全量校验），schema 本身保持立即外键。
- importance 口径：revision 里是事实变更时快照；memories.importance 是
  运营排序态（recall bump / fading 衰减），不 mint revision。用户经 API
  改 importance 属事实编辑，追加 revision。

## 迁移（§3.4）

旧库在 `init_db` 内单事务重建 letters/memories（复合唯一 + 环状外键），
存量记忆逐条迁为首个 revision：`anchor=0 / confidence=medium /
status=active / entity=user / fact_key=other`，密文原样复制（加密迁移
先于 revision 迁移，明文旧行先加密再复制）。幂等：重复 init 不新增版；
NULL 指针的遗留原始行在迁移/首次写入时补首版，读取走 LEFT JOIN 兜底。
重建后 `PRAGMA foreign_key_check` 必须为空才提交；子表已有数据而父表
是旧形状时拒绝重建（防静默丢数据）。

## 提炼（§3.1/§3.3/§2.3）

- 去截断：`events_since` 整封进提炼（旧 300 汉字/600 英文字符节选已删）；
  prompt 按封分段、逐段提炼后合并去重；积压总长超 12000 字符时拆为
  顺序分段 job（各自幂等键），不截断单封。危机信仍全程剔除。
- Schema v2：受控 `entity`（含 `user.family.<role>` 固定词表）/
  `fact_key` 15 值 / `confidence` / `update_reason` / 双时间字段 /
  `corrections` proposals。旧 v1 payload 仍合法，归一化形状不变；
  extractor/prompt/schema 版本 bump 到 v2（新幂等键 = 有意重提炼）。
- 冲突仲裁（确定性）：单值槽位仅在带类型化 `update_reason`
  （correction/new_period，temporary_location 的 temporary_change）
  且带 valid 时间时 supersede 旧版（旧版追加 superseded 版，不改写）；
  unknown/contradiction/时间不明 → 新事实 `disputed`，旧版保留。
  多值槽位永不按 key 自动覆盖，靠 `subject_label`→稳定 `subject_id`
  区分（两只猫不互盖）；`other` 走纠正/去重。
- 纠正 proposal：prompt 给已有记忆 `[#id]`；后端校验 target 属当前
  (device, character) 且在展示集合内，单事务追加 correction 版
  （confidence=high、证据类型 correction）+ CAS 指针 + correction_log。
  找不到/跨租户/歧义 → correction_pending；CAS 冲突 → disputed；
  触发信已失效时整批不落（job 留 pending），防污染洗白。
- 注入：superseded/historical/resolved 不进当前池；disputed/low 标注
  「不确定，如提起请用试探口吻」；过期 valid_until 标注过往计划。

## 删除墓碑与独立故障域（§2.5）

删除承诺的形成条件是**独立故障域持久化确认**，不是本地 checkpoint。
顺序：序号高水位独立+本地双确认（正式分配）→ 本地 intent 墓碑 fsync
→ 独立域持久化墓碑+高水位 → **原子发布 commit manifest/checkpoint
（提交点）** → 本地 checkpoint 镜像（恒 ≤ 独立 checkpoint）→ 删主库
→ 才向用户确认成功。API 在独立域不可确认时返回 503
`deletion_pending`，目标隔离停用，绝不假报已删。

独立故障域选定方案 (a) 对象存储接口抽象（S3 兼容，stdlib SigV4）：
`PENPAL_TOMBSTONE_OBJECT_ENDPOINT/BUCKET/PREFIX/ACCESS_KEY/SECRET_KEY/REGION`。
布局：`highwater.json`、`tombstones/<seq>.json`（先持久化）、
`commit-manifest.json`（单对象 PUT = 原子提交点）。

**未配置对象存储时降级为本地独立目录**
（`PENPAL_TOMBSTONE_INDEPENDENT_DIR`，默认 `DATA_DIR/tombstone-independent`，
manifest 原子 rename+fsync）。**故障模型明文限定**：该目录与主库同卷时
**不是**独立故障域——它防的是主库备份回滚复活已删数据，**不防整卷丢失**；
整卷丢失且主库从旧备份恢复时，已确认删除可能复活。删除承诺口径必须
如实限定，不得宣称无条件不复活。生产要获得完整承诺，必须配置对象
存储（或把独立目录放到第二块物理介质/独立卷）。

序号：全局单调、串行分配、永不复用。预留后崩溃的废号在恢复时补签名
abort 墓碑填平，checkpoint 填平后才可越过。HMAC + `key_version`
（`PENPAL_TOMBSTONE_HMAC_KEY/_VERSION`、`_HMAC_KEYS_JSON` 轮换；
默认 `DATA_DIR/.tombstone-hmac.key` 0600，须与主库备份分开保管；
密钥丢失 = 墓碑不可验证 = 硬阻断人工恢复）。

启动恢复（`init_db` 内、对外服务前）四分支：
1. 超 checkpoint 的连续合法 intent → 续同步独立域形成承诺后删库重放；
   独立域不可达 → pending 隔离、不确认。
2. 已承诺序号墓碑缺失 / 本地镜像 > 独立 checkpoint → 硬阻断。
3. checkpoint 以下断号 / 完整记录 HMAC 失败 / 不可识别记录 → 硬阻断；
   高水位可解释的废号先 abort 填平再按 1 继续。
4. EOF 残缺记录且 `seq > independent_checkpoint`（从未承诺、未向用户
   确认成功）→ 安全截断后继续。截断条件是独立 checkpoint，
   不是 high_watermark。

注：独立域在 intent 落盘前就不可达时，删除请求本身未持久化，
客户端收到 503 后需重试（目标已隔离停用）；intent 已落盘的删除
在恢复时自动续完。独立域配置错误/宕机时启动恢复 fail-closed
（无法证明已承诺删除齐全就不对外服务），修好配置后重启即可。

内部去重/容量淘汰不是用户删除承诺，不走墓碑（回滚复活的重复/弱记忆
会被重新去重/淘汰）；用户删除记忆与删除信件走完整协议。

## 删来源信件重评（§2.1b）

删信同事务（应用层显式，不靠 CASCADE）：查受影响当前记忆
（memory_sources 证据 + lineage 派生）→ 删证据行 → 按剩余独立证据
重评（correction 证据保 high；≥2 封不同信保原置信；剩 1 封封顶
medium；剩 0 封降 low+disputed）→ 变化追加 `evidence_removed` 版
（剩余证据带到新版）+ CAS 指针 → 切 lineage 边（派生摘要降 pending
待下次提炼重发）→ 删信件行。历史 revision 不改写。

## 运维

- 备份：主库备份回滚后必须先跑启动恢复（init_db 自动重放墓碑）
  再对外服务；墓碑本地文件 + 独立域 + HMAC 密钥与主库分开备份。
- 状态查看：`tombstones.status()`（模式/水位，不含记录内容）。
- 部署 env 见 `deploy/slowfriend-sg/docker-compose.yml` 注释；
  未配置对象存储时删除承诺按上文降级口径。

## 双审修复（2026-12-22，PR #17 复核轮）

- 删除 pending 隔离：信件/记忆删除未提交时，本体与全部派生对象
  （lineage 后代、证据引用记忆、persona 摘要）立即标
  `pending/deletion_pending` 阻断上下文与提炼；删信提交后派生记忆
  按剩余证据重评并恢复，摘要保持 pending 待重发。危机 ineligible
  永不被降为 pending。
- 纠正 proposal 原子门：全部源信件（用户+AI）资格+快照版本、输入
  记忆 prompt 阶段 revision、纠正目标资格在
  `apply_correction_proposals` 同一事务内校验，失败整批回滚计
  publish_failed 走 pending；lineage 边仅为实际 applied 的目标在
  同事务写入。CAS 期望值是 prompt 展示的 revision，不在应用时重读。
  多值 fact_key 纠正须 subject 一致（不得改归属、无 subject 不落、
  单值带 subject 不落）；非活跃目标不复活。
- 提炼输入 revision 快照：publish 事务内比对输入记忆
  current_revision_id（纠正/supersede 不 bump 资格版本），
  validated result 指纹含 revision，变化即弃用重生成。
  分段提炼（>12000 字符）每段前刷新 memories、信件资格与快照。
- supersede 原子化与恢复：旧事实退役在新事实 publish 事务内完成
  （CAS 冲突整批回滚）；dedupe 重试重仲裁；启动恢复把单值槽位
  双 active 收敛为一（valid_from/system_from/id 定胜负，幂等；
  第二轮起仅收敛 eligible、无复活分支，见下）。
- 删信重评不复活 superseded/historical/resolved；user_edit 新版
  继承上一版 memory_sources 证据。
- 对象存储：ListObjectsV2 分页（IsTruncated/
  NextContinuationToken）、SigV4 query 排序+`quote(safe='')`、
  非 dict JSON 硬阻断；独立域单独核验 seq≤checkpoint，单侧丢失
  从 HMAC 有效副本补写并重发 manifest，本地不得掩盖独立域丢失。
- `memory_usage`/`correction_log` 租户复合外键（含存量重建迁移：
  孤儿指针净化、外国纠正目标记入无 FK 的
  `attempted_target_memory_id`）；账号合并 memory_settings 取
  `MAX(disabled_all)` fail-closed。
- 运营 importance 留 memories 不 mint revision 的口径经双审同意，
  本轮未改。

## 双审修复第二轮（2026-12-22，PR #17 复核轮 2）

- 删信恢复与隔离对称：隔离时经证据引用记忆（memory_sources，
  无 lineage 边）到达的派生后代，删信提交后同样恢复
  （仅恢复本次 deletion_pending 的记忆；摘要仍 pending 待重发）。
- supersede 启动恢复只收敛 eligible：pending/ineligible/
  deletion_pending/未评估的 active 事实既不胜出也不被退役，
  不得顶掉活着的 eligible 事实。无条件复活分支移除：
  后继行缺失无法区分「新事实未落库」与「用户正式删除新事实」，
  superseded 旧事实永不自动恢复 active（publish+supersede
  同事务，半截 supersede 不会悬空槽位）。
- supersede writer 回写：publish 事务内退役旧事实产生的新
  revision，发布提交后回写 `source_memory_revisions`，
  同批后续纠正/摘要/条目按新 revision 做 TOCTOU 校验；
  回滚时不回写（指针未实际移动）。

## 双审修复第三轮（2026-12-22，PR #17 复核轮 3）

- 跨删除请求恢复守卫：`deletion_pending` 标记不记录是哪次删除
  请求隔离的，删信提交后不得仅凭标记恢复。恢复前重算每个候选
  记忆的剩余证据信（memory_sources，被删信除外）与 lineage
  来源（被删信边除外）的有效资格，任一 pending/ineligible/
  无记录即不恢复、保持 deletion_pending，等该来源自身删除提交
  后再重算；lineage 来源是同批候选记忆时须其先可恢复（不动点
  判定），派生后代不抢先于被挡住的祖先恢复。

## 双审修复第四轮（2026-12-22，PR #17 复核轮 4）

- 恢复入口：`deletion_pending` 记忆不再只靠下一次删除事件恢复。
  `database.reevaluate_deletion_pending_memories()`（及同事务
  conn 版）在一个 `BEGIN IMMEDIATE` 事务内重算全部
  `deletion_pending` 记忆的剩余证据/lineage 来源有效资格
  （同批候选不动点、只动 `pending/deletion_pending`、危机
  ineligible 与其他原因 pending 永不解除、恢复后同事务危机
  文本复扫、幂等）。触发点：`set_eligibility(..., eligible)`、
  `publish_derived` / `commit_lineage_and_publish` 成功（同事务）、
  `init_db` 启动、scheduler 每 pass 兜底。
- 历史证据语义定版：当前事实只依赖当前 revision 的证据。
  隔离、删信受影响判定、恢复重算三处证据查询均按
  `memory_sources.revision_id = memories.current_revision_id`
  过滤（current 指针为 NULL 的存量行保留全行兜底）；历史
  revision 证据行仍是审计记录，删信时一并清除，但其
  pending/ineligible 不再挡住当前事实恢复。
