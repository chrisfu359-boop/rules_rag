# 测试与评测

在独立副本中安装测试依赖并创建样例库。以下命令使用 PowerShell，虚拟环境需已激活。

```powershell
python -m pip install -r requirements.txt
$env:LLM = "off"
$env:FM_OFFLINE = "1"
$env:REDIS_MODE = "off"
$env:RERANK = "off"
$env:VECTOR_BACKEND = "npz"
python -m pipeline.init_sample
python tests/authz_e2e.py
python tests/reliability_smoke.py
python eval/gen_eval_set.py --check
python eval/run_regression.py
python eval/gate.py
```

自动回归范围见 `.github/workflows/ci.yml`。可靠性测试覆盖超时、限流、格式错误、事务回滚和重复售后请求。验证本地向量检索时，先按[运行配置](deployment.md)准备模型和索引，再运行 `python tests/retrieval_smoke.py`。

## 如何读结果

300 条评测题来自 `data/eval/eval_300.csv`。在无本地向量索引的全新副本上，可用上述配置复现基础检索评测。`eval/gate.py` 根据环境和 `reports/baseline.json` 检查条款引用准确率、时效正确率、时效一致性和高风险漏答率。

查看 `reports/regression_latest.json` 中的失败样例。先核对题目的目标条款，再看召回和引用结果。比较两个版本时保持题集、规则库、模型和检索配置一致。
