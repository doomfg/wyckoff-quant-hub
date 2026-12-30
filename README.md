# Wyckoff Quant Hub（威科夫投研工作台）

集成四个自动化投研模块与 GitHub Pages 四合一看板：

1. **威科夫交易模型 v6 & 100 万模拟盘**（`src/wyckoff/`）：覆盖 **沪深 300 ∪ 原 45 只科技股池（336 只）**，采用经 2015–2026 clean `hfq` 池外实证验证的 **方案 A（`adaptive_12`）**：A/B1 起涨点内核 + `DistVeto` 派发否决闸门 + 60 日 `RS` 相对强弱过滤/排序 + `HS300 < MA60` 自动降半仓（`0.5x`）+ 波动率自适应持有期（`5–25` 日）+ 《擒庄》四线宽度监控 + 地量黄金坑影子观察 + 最多 5 仓 + 零前视 1R 保本（`1.004`）。
   - **最新重跑校准口径（`HS300_excl45`，双边 `10bps` + 分日期印花税/过户费，剔除 `sh601377`，`pit_mode=false` 静态 2026 成分股池仍含幸存者偏差）**：
     - `V6_PROD_EXACT_MOO`（`adaptive_12 [5–25]` + `DistVeto` + `RS` + `soft05` + `1.004`）：2015–2026 `CAGR +14.47%`（超额等权 `-2.24%`）/ `MaxDD -23.3%` / `Sharpe 0.95` / `PF 1.46`；2019–2026 `+18.69%`（超额等权 `-0.66%`）/ `-23.5%` / `Sharpe 1.17` / `PF 1.53`。
     - `V6_PROD_EXACT_LIMIT1005`（`limit_buy = 1.005 * C[t-1]`）：2015–2026 `CAGR +14.45%`（超额等权 `-2.25%`）/ `MaxDD -22.4%` / `Sharpe 0.97` / `PF 1.48`；2019–2026 `+18.55%`（超额等权 `-0.80%`）/ `-21.1%` / `Sharpe 1.17` / `PF 1.53`。
     - 严格嵌套 Walk-Forward（候选 `[8, 10, 12, 15, 20]`）：拼接 OOS **`DSR = 0.8100`**（年化 SR `0.73` vs 门槛 SR₀ `0.42`）。详见 `research/wyckoff_v6_backtest_report.md` §6.6。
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
