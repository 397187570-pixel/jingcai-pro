# 全玩法数据回溯优化路线图（ROADMAP_FULL_MARKETS）

> 创建：2026-11-23 ｜ 目标：`ml/data/full_markets.jsonl` 全玩法赔率积累 3-6 个月后回溯，**每 3 个月优化一次**。
> 本文档是定时任务的执行清单，届时请先通读本文档再动手。

---

## 一、背景：为什么要等数据

- **数据源硬边界（2026-11-23 实测确认）**：竞彩赛果接口 `getUniformMatchResultV1` 只返回 HAD 三项+让球盘+比分；`getMatchCalculatorV1` 有全玩法(HAD/HHAD/TTG/CRS/HAFU)但**只返回当前在售场次**，带任何日期参数均无效；无单场历史赔率接口。
- 结论：已结算比赛的全玩法赔率**无法回溯**，只能从 2026-11-23 起逐日积累。
- 采集管道：`ml/full_markets_collector.py` 已接入 `ml/daily_pipeline.py` 步骤 1.7，每日自动从 calculator 拉五玩法按 matchId 幂等落库 `ml/data/full_markets.jsonl`，并用赛果回填结算（settle()）。起始积累：16 场（11-23 在售场次）。
- 预计积累 3 个月（约 2027-02-23）时约 2000+ 场次×5 玩法、已结算约 1500+；6 个月翻倍。

## 二、今天（2026-11-23）已完成的工作清单

1. **每日管道**：daily_pipeline 正常（累计 9526 场历史 HAD，Brier 0.0003/平均偏差 0.0131）。
2. **研判页"未开售"三轮修复**：最终根因 = SCF 代理只返回 HAD 且 200 成功 → 前端不降级。修复 = 代理完整性检测（hasFullPlays）+ forceDirect 直连补全；getOddsForCell 修复 ttg s0~s7 / crs s{主2位}s{客2位} 映射。
3. **AI 串关全玩法泛化（版本 20261123m）**：用户硬原则「国内竞彩可售卖的选项都可以作为推荐项」。`buildMarketRows` 为每场生成 HAD(仅真实非反推)/HHAD/TTG/CRS/HAFU 五行候选，`pickMarketPerMatch` 每场挑命中概率最高一玩法；缺 HAD 的 002 场次改用其在售玩法推荐。
4. **90 天回测（BACKTEST_90D_PARLAY.md）**：新逻辑 legacy 口径，稳妥 3 串全中 39.4%/ROI-9.3%，冷门 3 串全中 0（数学必然）。
5. **历史回填（版本 20261123n）**：backfill_history.py 回填 2024-09~2025-08，9526 场（matchId 全局去重，修复过 137 重复 bug）；校准 Brier 0.0003。
6. **样本价值验证**：回填区间 ROI -24.7% 复现原区间 -24.6%，CI 收窄 ±11.5→±8.7pp；价值=样本外验证+置信区间收窄，非正期望。
7. **比分算法优化（版本 20261123o，SCORE_MODEL_EVAL.md）**：联合最小化(1X2+大小球+亚盘)误差，Top5 49.16%→50.32%（+1.16pp，McNemar z=2.61 显著）；`solveXg` 支持 hints，`buildMarketHints` 从竞彩 TTG/HHAD 提取提示。**诚实边界：属校准性改进非价值 edge；drift 特征（开盘→临场变动）待 full_markets 快照积累后验证。**

## 三、每次回溯要做的检查与任务（每 3 个月一轮）

### 第 0 步：数据体检（每次必做）
```bash
python3 ml/daily_pipeline.py        # 先跑当日管道，确认采集/结算链路健康
wc -l ml/data/full_markets.jsonl    # 总场次（含在售未结算）
```
统计口径：总场次 / 已结算场次（有 result） / 日期跨度 / 各玩法赔率缺失率。
**门槛判断**：
- 已结算 < 500 场 → 数据不足，本轮回溯只做数据质量检查+输出积累报告，跳过优化，等下一轮。
- 已结算 ≥ 500 场 → 可做第一轮可信回测；≥ 1500 场 → 可做算法优化。

### 任务 A：全玩法推荐逻辑真实回测（首次 ≥500 场已结算时）
- 回测对象：`oddsParlay.js::buildMarketRows` 的 5 玩法混合 + `pickMarketPerMatch`（每场最高命中概率玩法）逻辑，用 **full_markets.jsonl 的真实竞彩赔率**（非反推、非去水近似）。
- 产出：稳妥型/冷门型 单腿命中率、3 串全中率、ROI，按月统计；与 2026-11-23 的 90 天 legacy 回测（全中 39.4%/ROI-9.3%）对比。
- 写入 `ml/BACKTEST_90D_PARLAY.md` 新章节（标注"全玩法真实赔率口径"）。

### 任务 B：比分算法 drift 特征验证（首次 ≥1500 场时）
- `SCORE_MODEL_EVAL.md` 遗留问题：开盘→临场赔率变动（drift）对比分预测的增益未验证，因当时无时序数据。
- 现在 full_markets.jsonl 按日快照同一场多次 → 可算 Δp（首快照→末快照），验证"赔率移动方向是否预测比分/进球数"，显著则给 `buildMarketHints` 加 drift 提示。
- 注意 R2 CLV 的既有结论（Δp≥0.04 抬升方向概率有效）可参照，但目标变量从 1X2 换成比分/总进球。

### 任务 C：高抽水玩法 EV 结构复核
- 已知抽水：HAD 13.9%/HHAD 13.9%/TTG 25.4%/HAFU 25.4%/CRS 46.0%。
- 用积累样本验证：CRS/TTG/HAFU 玩法行的 EV 排序是否被模型高估（泊松伪影，参考 SCORE_MODEL_EVAL.md 诚实边界）；若冷门型大量选中 CRS 导致 ROI 崩坏，考虑给玩法行加抽水惩罚项（需用户确认）。

### 任务 D：算法优化落地（若 A/B/C 有显著发现）
- 任何改进：改代码 → 回测对比（McNemar 显著性）→ `bump_version.py`（同日多次发版注意加后缀如 20270223b）→ `workbuddy_sites_deploy` 重发 → git push（必须用 WorkBuddy 专用 key：`GIT_SSH_COMMAND="ssh -i /Users/miaoliu/.workbuddy/.ssh/jingcai_pro_push -o IdentitiesOnly=yes" git push origin main`）→ 更新本文档与本轮回溯记录。

### 长期等待项（6 个月+，约 2027-05-23 起）
- 全玩法时序足够后，重新评估 R1（欧赔分歧锚定）在非 HAD 玩法上是否成立（当前 R1 只作用于 legacy HAD 行）。
- P8 模型可选特征：全玩法隐含概率聚合（HHAD/TTG 联合信息量）作为第 10 特征——先回测再决定是否进 `p8_train.py`。

## 四、回溯执行记录（每轮完成后追加）

| 日期 | 已结算场次 | 执行任务 | 关键结论 | 是否改码/发版 |
|------|-----------|---------|---------|--------------|
| （待首轮填写） | | | | |
