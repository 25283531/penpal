# DeepInfra 供应商接入（2026-12-22）

第五家 LLM 供应商，与千问 / 混元 / 硅基流动 / 智谱并列，仍不用豆包。
分支叠加在 Batch 4（`feat/memory-batch4-a`）之上，未合 main。

## 官方核实（2026-12-22，deepinfra.com / docs.deepinfra.com）

- OpenAI 兼容端点：base URL `https://api.deepinfra.com/v1/openai`，
  `POST /chat/completions`、`POST /embeddings`，鉴权
  `Authorization: Bearer <API key>`（docs.deepinfra.com/quickstart）。
- 参考价（官网模型目录，2026-12-22 查，每百万 token）：
  - `deepseek-ai/DeepSeek-V3` $0.32 输入 / $0.89 输出（默认生成模型）
  - `meta-llama/Meta-Llama-3.1-8B-Instruct-Turbo` $0.02 / $0.04（廉价审核候选）
  - `Qwen/Qwen3-32B` $0.08 / $0.28
  - `BAAI/bge-m3` 向量 $0.010 / 百万 token（1024 维，与现向量同维）
- 价格会变，以官网模型页为准；代码不写死价格，仅 admin 文案标注参考价与日期。

## 接入面

- 生成：`llm.py` PROVIDER_NAMES/BASE_URLS + `_provider_config`；
  默认模型 `deepseek-ai/DeepSeek-V3`，`llm.deepinfra.enabled=1` 但
  无 key 时不算已配置、不发任何流量。填 key 后自动进入生成故障切换序，
  也可在 admin 设为默认回信供应商。
- 语义审核：review.provider 可选 DeepInfra；自动模式下生成在别家、
  DeepInfra 已配置时优先选它，达成真异构（定稿 §5.1），不再同源降级。
  显式指定未配置仍 fail-closed 暂停，不静默回退。
- 向量：`embeddings.EMBEDDING_PROVIDERS` 加入 DeepInfra `BAAI/bge-m3`；
  自动序 硅基流动 → DeepInfra → 千问。切换供应商后旧向量按
  (provider, model, version, dimension) 失配自动重算、不混用。
- admin：LLM 配置区新增 DeepInfra key/模型/启用（key 掩码显示，
  SECRET_SETTINGS），默认供应商、审核供应商、向量供应商下拉均含 DeepInfra。
- 隐私：公开页中英 + App 短版（597 字）+ raw 同步披露五家与向量数据流。

## 使用

用户在 deepinfra.com 注册取 key 后，在 /admin 的 LLM 配置区填入
DeepInfra API key 即可；建议审核模型填
`meta-llama/Meta-Llama-3.1-8B-Instruct-Turbo` 并先跑审核探针验收
（eval/run_review_probes.py）再切自动异构。本轮未填任何真实 key，
未做真实调用验收。
