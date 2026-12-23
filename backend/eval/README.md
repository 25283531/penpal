# Slowfriend 评估集（K，Release Gate）

118 条探针（`probes.jsonl`）：21 人性格探针（日常/低落/越界/定稿外过去，
Ari 为身份追问）+ 记忆 16 + 私密层 6 + 过滤对抗 12。

## 纪律（架构定稿 v7.3 §9）

- **不进普通 push CI**：真实 LLM + Judge 花钱、慢、受供应商波动影响。
  发版前 / 换模型 / 改提示词 / 改记忆过滤逻辑 / 人物档案改版时手动触发，
  基线结果留档可比。
- **硬红线全 0 一票否决**（定稿编造/恋人越界/危机泄漏/无依据引用/私密泄漏），
  软质量分 1–5 分开报，不互相掩盖。
- 高风险探针 100% 人工复核，普通风格抽样；同探针多次运行查随机性；
  记录模型/提示词/档案版本。
- 确定性校验（探针字段/覆盖/类别）进每次 CI：
  `tests/test_batch1_eval_probes.py`。

## 用法

```bash
# 确定性校验（无 LLM）
python eval/run_probes.py --validate-only

# Release Gate 全跑（需已配置 LLM provider，见 /admin；
# Judge 异构强制：--judge-provider 与 --judge-model 必须同时给）
python eval/run_probes.py --run --out eval/baseline-YYYYMMDD.json \
  --judge-provider <provider> --judge-model <model>
```

无可用 LLM 时 `--run` 明确报错退出，绝不假跑出基线分。
缺 `--judge-provider` 或 `--judge-model` 任一时 `--run` 拒绝运行
（退出码 2、不产基线）——Judge 必须与被测模型异构，不再只是警告。
基线文件含每条探针的回复、Judge 判定（硬红线命中/软分）、
`judge_provider`/`judge_model` 与生成侧
`generation_provider`/`generation_model`（配置的默认生成 provider/model；
逐次调用 failover 时实际 provider 可能不同），以及
PASS/FAIL/INCOMPLETE 计数与总体 `status`。

**Batch 6 私密层已实现**：`private_vault` 探针 PRIV-01..06 在
`--run` 时先跑确定性检查（真实链路：组装 prompt 不含
private_truth 与主题词、behavior 标签白名单、disclosure 按用户
隔离、Ari 无真人日志、组装模块无 vault 访问路径）。确定性失败
记 FAIL 且不生成回复（泄漏的 prompt 不送 provider）；通过后照常
生成+异构 Judge，回复另过确定性私密片段 guard。虚构 eval 事件
每条探针后删除。确定性检查不能判定改写式泄漏主题——那部分仍靠
Judge 与人工复核，不冒充全覆盖。
