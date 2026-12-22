# 多模型注册表与忙闲时调度（2026-12-22）

背景：用户故意把生成切到 DeepInfra（比硅基流动便宜）；同一供应商
只能填一个模型不方便（文本/嵌入/重排序及多个文本模型都可能由
同一供应商提供）；希望模型可按北京时间忙/闲时启用，只启用闲时
时把生成分散到闲时处理。

## 模型

- `llm.models_json`：条目列表
  `{id, provider, model, kind: chat|embedding|rerank, enabled,
  busy_enabled, idle_enabled, idle_start, idle_end}`。
  闲时段为北京时间 HH:MM（默认 02:00–08:00，可跨午夜）。
- 角色指派：`generation.entry` / `review.entry` /
  `embedding.entry` / `rerank.entry`（重排序为预留注册，尚无
  调用方）。留空 = 沿用旧的单供应商/单模型配置，行为不变。
- 后台「多模型注册表」可增删行、勾选忙/闲时、选角色模型。

## 调度语义

- 生成条目只勾闲时：忙时 `generate_reply_text` 抛
  `LLMDeferred`，回信保持 in_transit 排队
  （`queued_schedule/model_schedule_deferred`，带下个可用时间），
  不计失败、不改走忙时模型；闲时每轮最多生成
  `llm.idle_batch_limit`（默认 20）封，分散积压。
- 记忆提炼（consolidation）同样走生成条目，闲时外软失败重排。
- 审核条目时段外：`ReviewUnavailable` 暂停动态回信
  （fail-closed，绝不未审发送）。生成与审核同供应商时按既有
  口径记同源降级（同模型/不同模型子计数），后台文案提示异构。
- 向量条目时段外：`EmbeddingUnavailable`，关键词回退/回填等待。
- 危机静态模板不经过生成/审核，调度永不延迟危机回复。
- 角色条目不存在/类型不符/供应商未配置：一律硬失败，
  不静默回退旧配置。

## 生产切换建议（用户定）

生成指派 DeepInfra 便宜文本模型；审核指派另一供应商模型实现
真异构（如硅基流动闲时模型只勾闲时则忙时回信会暂停——审核
建议全时段启用）。硅基流动模型可只勾闲时作生成，积压在
02:00–08:00 分散处理，但首封约 1 小时回信承诺在忙时会被
推迟到闲时，这是成本取舍，须用户明确选择。
