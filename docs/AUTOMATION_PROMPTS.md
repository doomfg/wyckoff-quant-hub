# Antigravity Cloud Automations 启用模板

本项目采用 **混合自动化架构**（零第三方 LLM API 费用）：
- **GitHub Actions**（客观高频层，已上线）：工作日北京时间 17:30 / 19:00 跑 336 只行情、威科夫 v6 扫描与模拟盘、高分红科技股估值、底部客观 81 分指标（含 LPR 自动降息检测）及发布 Pages；每月 15/28 日抓取居民中长贷与工业营收库存。
- **Antigravity Cloud Automations**（主观低频层）：只需创建 **1 个二合一每周自动化**，联网搜集官方政策公告、兜底核查月度宏观，并在财报季首个周日顺带复核高分红科技股估值锚，仅在有确证变更时提交 Pull Request。

> **创建参数（关键）**
> - **Project**：必须选择 **`Wyckoff`**（不要选 `Standalone`，否则不会自动挂载仓库 `doomfg/wyckoff-quant-hub` 与 PR 写入权限）
> - **Trigger**：`Every week` · 每周日 `20:00`（`GMT+8`）
> - **Model**：`Flash` 或 `Pro`

---

## 二合一模板：每周政策复核 + 宏观兜底 + 季度科技股估值锚（推荐）

直接粘贴以下 Prompt 到 `/automation`（完成一次试跑授权并开启开关）：

```text
请复核仓库 doomfg/wyckoff-quant-hub 的底部模型政策库、月度宏观兜底，并在财报季顺带复核高分红科技股估值锚（仅在有确证变更时提交 Pull Request，严禁直接推送到 main）：

1. 检查并拉取仓库 doomfg/wyckoff-quant-hub 最新 main 分支，确认当前北京时间（Asia/Shanghai）。
2. 【每周必做 · 底部模型政策库】联网检索近 14 天中国权威部门发布的重大宏观与资本市场政策（央行、财政部、金融监管总局、证监会、国务院常务会议、中央经济工作会议/政治局会议），重点核查：
   - 货币政策工具变化（非例行操作；注意：降准和 LPR 降息已由脚本自动采集，勿重复虚增）；
   - 财政政策（超长期特别国债、赤字率、大规模贴息/“两新”延续或退坡、化债/基建工具）；
   - 资本市场政策（平准基金/汇金、互换便利 SFISF、股票回购增持再贷款、分红回购/并购制度等）。
   审核 data/bottom/policy_events.json：
   - 剔除已过期条目（valid_until < 今天）；
   - 仅收录有权威官方或主流财经 URL 佐证的重大政策（每条含 date、valid_until、type[货币|财政|资本市场]、title、score[1-6]、direct[1-3]、source、source_url）；严禁编造或收录传闻；
   - 更新 "last_reviewed_at" 为当天北京时间 YYYY-MM-DD。
3. 【每周顺带 · 月度宏观漏抓兜底】
   - 若今天 >= 16 日且 data/bottom/household_loan.json 缺失上月 ok 记录，检索央行上月《金融统计数据报告》核实“住户部门中长期贷款增加/减少X亿元”（区分正负，勿混淆同比多增），仅在有权威来源时补入；
   - 若今天 >= 29 日且 data/bottom/industry_data.json 缺失上月数据，检索统计局《全国规模以上工业企业利润》核实营收累计同比与产成品存货同比并补入。
4. 【季度条件触发 · 高分红科技股估值锚】仅当今天北京时间月份 ∈ {1, 5, 9, 11} 且日期 ∈ 1..7（每年 4 次，财报季首个周日）时执行；其余周日直接跳过本步：
   - 读取 config/watchlist_tech.json（主池 `stocks` 11 只与暂缓观察池 `paused_stocks` 分层），逐只检索最新正式季报/年报（或 1 月业绩预告）扣非净利润、同比增速、分红率、3年FCF覆盖及股权再融资情况；
   - 核验 est_override 中的 est_year 与修正利润值是否过时（仅适用于尚未发布年报的当年预期；正式年报公布后脚本自动失效并标黄提示清理），按需更新 `est_override`、`normal_profit_yi`、`target_div_yield_pct` 或调整 `paused_stocks`。
5. 【提交 PR】若以上均无实质变更，仅输出核查摘要结束，不提 PR；若有变更，创建分支 chore/weekly-review-<YYYYMMDD>，提交涉及的 JSON 变更，若修改了底部模型数据则运行 `python3 src/bottom_model/bottom_model_v2.py` 预览新旧评分对比（不提交生成的 data_v2/reports_v2），向 main 发起 Pull Request，PR 描述列明每条变更依据、来源 URL 及评分/估值前后对比。
```

---

## 备注：如需单独拆分季度任务（可选）

Antigravity Automations 界面最长周期为 `Every week`（无 `Monthly` 选项）。若仍想把科技股估值锚拆成独立任务：选 **`Every week`（每周日 20:30 GMT+8）+ Project `Wyckoff`**，在 Prompt 开头加守卫条件“仅在 `Asia/Shanghai` 月份 `∈ {1, 5, 9, 11}` 且日期 `∈ 1..7` 时执行，其余周日直接跳过结束”，然后只保留上述第 4 步并提 PR。
