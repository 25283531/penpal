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

# Release Gate 全跑（需已配置 LLM provider，见 /admin）
python eval/run_probes.py --run --out eval/baseline-YYYYMMDD.json
```

无可用 LLM 时 `--run` 明确报错退出，绝不假跑出基线分。
基线文件含每条探针的回复、Judge 判定（硬红线命中/软分）、模型与时间戳。
