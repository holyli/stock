
## 八、工具

- **`tools/backtest_filter.py`（2026-12-04 新增）**：过滤器回测入口。`--dim` 选维度、`--range start,end,step` 扫阈值、`--at` 单值、`--no-base-filter` 回测原始买点。维度注册在 `DIMS` 里，加新维度只需补一条 getter。**会自动把待评估维度从基础配置摘掉**，避免自我过滤。以后调参一律用它，不要再临时写 pandas。
- `tools/compare_chart.py`：真值 vs 算法 K 线对比图。
- `tools/plot_truth_vs_algo.py`：真值叠加标注图。
