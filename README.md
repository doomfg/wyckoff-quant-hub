# Wyckoff Quant Hub（威科夫投研工作台）

集成四个自动化投研模块与 GitHub Pages 四合一看板：

1. **威科夫交易模型 v6 & 100 万模拟盘**（`src/wyckoff/`）：覆盖 **沪深 300 ∪ 原 45 只科技股池（336 只）**，采用经 2015–2026 clean `hfq` 池外实证验证的 **方案 A（`adaptive_12`）**：A/B1 起涨点内核 + `DistVeto` 派发否决闸门 + 60 日 `RS` 相对强弱过滤/排序 + `HS300 < MA60` 自动降半仓（`0.5x`）+ 波动率自适应持有期（`5–25` 日）+ 《擒庄》四线宽度监控 + 地量黄金坑影子观察 + 最多 5 仓 + 零前视 1R 保本（`1.003`）。
   - **口径说明（含幸存者偏差提示）**：历史报告中 `HS300_excl45`（2019–2026，双边 `10bps`）`CAGR +19.56% / MaxDD -18.4% / Sharpe 1.27`（对比现役 v5 `+15.28% / -31.5% / 0.76`）实为固定 10 日方案 **`V61_DistVeto_f10_soft05_RS`** 在 **2026 静态成分股池** 上的指标，同期静态等权池 `EW_HS300_excl45` 为 `+19.84%`（超额 `-0.28%`，存在静态成分幸存者偏差）。现役生产 `adaptive_12 (5–25 日)`（2025–2026 MOO 研究实测 `+14.61% / Sharpe 0.83`）待补齐点时历史成分股并基于修复后 `DistVeto` 重跑校准。
2. **市场底部五维评估模型**（`src/bottom_model/`）：信贷 → 周期 → 政策方向 → 政策落地 → 情绪（满分 100，含顺序闸门、LPR 自动降息检测与数据健康监控）。
3. **高分红科技股估值监控**（`src/watchlist/`）：动态财报年化 + 合理 PE/PB 区间三档点位排序。
4. **中美流动性与信用风险监控**（`src/liquidity/`）：每日免费官方源自动更新（零付费 API）：
   - **美国五段传导链**：FRED（IPv4）+ 财政部 DTS 日频 TGA + NY Fed Markets API（SOFR/SRF/ON RRP）；动态 `SOFR - IORB` 走廊阈值、Fed 净流动性（`WALCL - TGA - ON RRP`）、补齐 `BAA10Y` 并显式标注两项免费代理（`CCC OAS` 代理 CMBS BBB、`SOFR-EFFR + STLFSI4` 代理 FRA-OIS）。
   - **中国 6 层级监控**：央行 OMO/LPR/RRR/资产负债表 + CFETS `DR001/DR007` & `Shibor` + `FR007/FDR007` 分层利差 + 上交所 `GC001/GC007` + 中债 AAA 商行债 1Y（NCD 代理）+ 税期/月末/季末日历扰动检测 + 中美 10Y 利差。

## 目录结构

- `config/`：`universe_hs300.json`（300 只）、`universe_45.json`（45 只科技股池 + 沪深 300 基准）、`watchlist_tech.json`（12 只科技股估值锚）
- `src/common/`：统一时区（`Asia/Shanghai`）、336 只并发行情更新与前复权拼缝检测
- `src/wyckoff/`：`scan_v6.py`、`intraday_audit.py`（关键日腾讯 `5m` 微观体检影子层）、模拟盘（`max_pos=5`）、确定性计划生成、自检（保留 `scan_v5.py` 供历史对照）
- `src/bottom_model/`：五维模型主程序、月度居民中长贷/工业营收库存采集
- `src/watchlist/`：估值监控
- `src/liquidity/`：`us_liquidity.py`、`cn_liquidity.py`、`run_daily.py`（中美流动性与信用风险日频监控）
- `src/workbench/`：构建 `docs/data/` 静态数据
- `docs/`：GitHub Pages 四合一工作台前端
- `data/`：历史与每日输出数据（由 GitHub Actions 自动更新提交）
- `research/`：8 本原著审计知识库（`wyckoff_v6_knowledge_base.md`）、Walk-Forward 实证报告（`wyckoff_v6_backtest_report.md`）与关键日分钟线实证报告（`wyckoff_intraday_report.md`）；不含原著正文与大体积历史 CSV

## 自动化（混合架构 · 零第三方 LLM API 费用）

- **GitHub Actions（客观高频层）**：
  - `.github/workflows/daily_pipeline.yml`：工作日北京时间 17:30 与 19:00 自动执行四大任务（336 只并发更新 + v6 扫描/模拟盘 + 估值 + 底部模型 + 中美流动性监控）并更新 Pages
  - `.github/workflows/monthly_macro.yml`：每月 15 日与 28 日自动抓取央行/统计局月度宏观数据
- **Antigravity Cloud Automations（主观低频层）**：
  - 模板见 [`docs/AUTOMATION_PROMPTS.md`](docs/AUTOMATION_PROMPTS.md)：每周日联网复核 `data/bottom/policy_events.json` 及漏抓宏观数据并提交 Pull Request，人工确认 Merge 后自动生效；季报后按需复核 `config/watchlist_tech.json`。

*仅作量化研究与技术参考，不构成投资建议。*
