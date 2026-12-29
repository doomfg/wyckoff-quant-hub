# Wyckoff Quant Hub（威科夫投研工作台）

集成三个自动化投研模块与全新的 GitHub Pages 三合一看板：

1. **威科夫交易模型 v6 & 100 万模拟盘**（`src/wyckoff/`）：覆盖 **沪深 300 ∪ 原 45 只科技股池（336 只）**，采用经 2015–2026 clean `hfq` 池外实证验证的 **方案 A（`adaptive_12`）**：A/B1 起涨点内核 + `DistVeto` 派发否决闸门 + 60 日 `RS` 相对强弱过滤/排序 + `HS300 < MA60` 自动降半仓（`0.5x`）+ 波动率自适应持有期（`5–25` 日）+ 《擒庄》四线宽度监控 + 地量黄金坑影子观察 + 最多 5 仓 + 零前视 1R 保本（`1.003`）。
   - 池外 `HS300_excl45` 样本外（2019–2026，双边 `10bps` 滑点）：`CAGR +19.56% / MaxDD -18.4% / Sharpe 1.27`（对比现役 v5 `+15.28% / -31.5% / 0.76`）。
2. **市场底部五维评估模型**（`src/bottom_model/`）：信贷 → 周期 → 政策方向 → 政策落地 → 情绪（满分 100，含顺序闸门、LPR 自动降息检测与数据健康监控）。
3. **高分红科技股估值监控**（`src/watchlist/`）：动态财报年化 + 合理 PE/PB 区间三档点位排序。

## 目录结构

- `config/`：`universe_hs300.json`（300 只）、`universe_45.json`（45 只科技股池 + 沪深 300 基准）、`watchlist_tech.json`（12 只科技股估值锚）
- `src/common/`：统一时区（`Asia/Shanghai`）、336 只并发行情更新与前复权拼缝检测
- `src/wyckoff/`：`scan_v6.py`、模拟盘（`max_pos=5`）、确定性计划生成、自检（保留 `scan_v5.py` 供历史对照）
- `src/bottom_model/`：五维模型主程序、月度居民中长贷/工业营收库存采集
- `src/watchlist/`：估值监控
- `src/workbench/`：构建 `docs/data/` 静态数据
- `docs/`：GitHub Pages 三合一工作台前端
- `data/`：历史与每日输出数据（由 GitHub Actions 自动更新提交）
- `research/`：8 本原著审计知识库（`wyckoff_v6_knowledge_base.md`）与 Walk-Forward 实证报告（`wyckoff_v6_backtest_report.md`）；不含原著正文与大体积历史 CSV

## 自动化（混合架构 · 零第三方 LLM API 费用）

- **GitHub Actions（客观高频层）**：
  - `.github/workflows/daily_pipeline.yml`：工作日北京时间 17:30 与 19:00 自动执行三大任务（336 只并发更新 + v6 扫描/模拟盘 + 估值 + 底部模型）并更新 Pages
  - `.github/workflows/monthly_macro.yml`：每月 15 日与 28 日自动抓取央行/统计局月度宏观数据
- **Antigravity Cloud Automations（主观低频层）**：
  - 模板见 [`docs/AUTOMATION_PROMPTS.md`](docs/AUTOMATION_PROMPTS.md)：每周日联网复核 `data/bottom/policy_events.json` 及漏抓宏观数据并提交 Pull Request，人工确认 Merge 后自动生效；季报后按需复核 `config/watchlist_tech.json`。

*仅作量化研究与技术参考，不构成投资建议。*
