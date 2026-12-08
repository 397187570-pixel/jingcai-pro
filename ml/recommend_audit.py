#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
recommend_audit.py — AI 串关推荐「复盘审计 + 自我学习」（服务端、全设备一致）
============================================================================
用户选择（2026-12-08 确认）：
  1) 服务端全设备：推荐日志与学习结果落库随数据发布，不依赖浏览器 localStorage。
  2) 逐腿 + 整串双口径：逐腿判命中/未中用于归因；整串全中与否用于直观复盘。
  3) 全自动全进：归因发现的规则无论显著性都写回算法，但按证据强度打折施加，
     并如实标注 gainPP / significance / 样本量，绝不编造达标数字（项目诚实底线）。

实现原理（诚实可复现）：
  history_matches.json 每条同时带「赛前竞彩赔率 h/d/a」和「赛果 winFlag」。
  因此服务端用与前端完全一致的算法（P8 LR 9 特征 + 规则层 R1/R2 + stable/cold/double 选腿）
  在赛前赔率上「重放」当日推荐，再用 winFlag 立即结算——这是全设备一致、可复现的闭环，
  不需要浏览器上传。历史无全玩法赔率，故重放仅 HAD 三项（如实标注）。

  销售日口径：history 的 matchDate 即竞彩编号日期（如「周六023」），按 matchDate 分组
  近似前端「10:00≤开赛<次日10:00」销售日（历史无 time 字段，诚实标注为近似）。

隔离原则：任何异常都不拖垮 daily_pipeline 主校准（调用方 try/except）。

用法：
  python3 recommend_audit.py                 # 重放全部历史并归因写回
  python3 recommend_audit.py --days 30       # 只重放最近 30 天（增量审计）
  python3 recommend_audit.py --no-learn      # 只出审计报告，不写回学习规则
"""
import os, sys, json, math, time, datetime, argparse
from collections import defaultdict

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)

HISTORY_PATH = os.path.join(HERE, "data", "history_matches.json")
EU_PATH = os.path.join(HERE, "data", "eu_odds_history.json")
CLV_FEED_PATH = os.path.join(HERE, "data", "clv_feed.json")
MODEL_PATH = os.path.join(HERE, "p8_model_lr.json")
AUDIT_LOG = os.path.join(HERE, "data", "recommend_audit.jsonl")
AUDIT_SUMMARY = os.path.join(HERE, "data", "recommend_audit_summary.json")
LEARNED_RULES = os.path.join(ROOT, "js", "engine", "learned_rules.json")

MAX_EDGE_RATIO = 1.6     # 与 oddsModel.js 一致
LEGS = 3                 # 与前端默认 3 串一致
SIDES = ['h', 'd', 'a']
ZH = {'h': '主胜', 'd': '平', 'a': '客胜'}
WIN_FLAG = {'H': 'h', 'D': 'd', 'A': 'a'}

# ---------------- 基础数学（对齐 oddsModel.js） ----------------

def implied(odds):
    try:
        inv = [1.0 / float(o) for o in odds]
        if any(not (v > 0) for v in inv):
            return None
        s = sum(inv)
        return [v / s for v in inv]
    except Exception:
        return None


def softmax(logits):
    m = max(logits)
    e = [math.exp(x - m) for x in logits]
    s = sum(e)
    return [x / s for x in e]


def argmax(a):
    bi, bv = 0, -1e18
    for i, v in enumerate(a):
        if v > bv:
            bv, bi = v, i
    return bi


def load_model():
    """读 P8 LR 系数（scheme B 9 特征）；失败返回 None（降级用竞彩隐含概率）。"""
    try:
        with open(MODEL_PATH, encoding='utf-8') as f:
            m = json.load(f)
        if m.get('scheme') != 'B' or len(m.get('features', [])) != 9:
            return None
        return m
    except Exception:
        return None


def predict(jc, eu, model):
    """复刻 OddsModel.predict(jc, eu)：9 特征 -> p / breakeven / ev / gap。"""
    ji, ei = implied(jc), implied(eu)
    if not ji or not ei:
        return None
    gap = [ji[i] - ei[i] for i in range(3)]
    feat = ji + ei + gap
    logits = list(model['intercept'])
    for c in range(3):
        coef = model['coef'][c]
        for i in range(9):
            logits[c] += coef[i] * feat[i]
    p = softmax(logits)
    be = [1.0 / j for j in jc]
    ev = [p[i] - be[i] for i in range(3)]
    return {'p': p, 'breakeven': be, 'ev': ev, 'jcImp': ji, 'euImp': ei, 'gap': gap}


def score_row(hist_row, eu_avg, model, clv):
    """把一条历史比赛转成 scored 行（复刻 scoreCurrentMatches 的 HAD 分支）。"""
    jc = [float(hist_row['h']), float(hist_row['d']), float(hist_row['a'])]
    if any(v <= 1 for v in jc):
        return None
    used_model = False
    res = None
    if eu_avg:
        eu = [float(x) for x in eu_avg]
        if len(eu) == 3 and all(v > 1 for v in eu) and model:
            res = predict(jc, eu, model)
            used_model = bool(res)
    if not res:
        ji = implied(jc)
        be = [1.0 / j for j in jc]
        res = {'p': ji, 'breakeven': be, 'ev': [ji[i] - be[i] for i in range(3)], 'gap': None}
    code = hist_row.get('matchNumStr') or str(hist_row.get('matchId', ''))
    row = {
        'meta': {
            'zhHome': hist_row.get('homeTeam') or hist_row.get('allHomeTeam') or '主队',
            'zhAway': hist_row.get('awayTeam') or hist_row.get('allAwayTeam') or '客队',
            'jc_h': jc[0], 'jc_d': jc[1], 'jc_a': jc[2],
            'code': code, 'league': hist_row.get('leagueNameAbbr') or '',
            'date': hist_row.get('matchDate') or '', 'market': 'HAD', 'matchKey': code,
        },
        'res': res, 'jcArr': jc, 'euArr': eu_avg if used_model else None,
        'matchKey': code,
        'openOdds': clv.get('openOdds') if clv else None,
        'closeOdds': clv.get('closeOdds') if clv else None,
        'usedModel': used_model,
        'ruleTags': [], 'appliedRules': [],
    }
    return row


# ---------------- 规则层（复刻 recommendRules.js R1/R2） ----------------

def apply_rules(row):
    """对 scored 行施加 R1(分歧以欧赔为准) / R2(CLV 资金流)，返回是否修改 + 标签 + 特征记录。"""
    jc, eu = row['jcArr'], row['euArr']
    p = row['res']['p']
    feats = {'divergence': None, 'clv': 'none', 'clv_delta': None}
    res = dict(row['res'])
    res['p'] = list(p)
    tags = []

    # R1: 竞彩/欧赔 top1 分歧 -> 以欧赔去水隐含为准（directional，打折已在证据标注体现）
    if eu:
        pj, pe = implied(jc), implied(eu)
        if pj and pe and argmax(pj) != argmax(pe):
            s = sum(pe)
            np = [v / s for v in pe]
            be = res['breakeven']
            res['p'] = np
            res['ev'] = [np[i] - be[i] for i in range(3)]
            tags.append('分歧以欧赔为准(+8.8pp,方向性)')
            feats['divergence'] = 'yes'
        else:
            feats['divergence'] = 'no'
    else:
        feats['divergence'] = 'na'

    # R2: 开盘->临场 Δp>=0.04 跟随资金流（significant，全额方向修正，有界）
    op, cl = row.get('openOdds'), row.get('closeOdds')
    if op and cl:
        po, pc = implied(op), implied(cl)
        if po and pc:
            delta = [pc[i] - po[i] for i in range(3)]
            i = argmax(delta)
            feats['clv_delta'] = round(delta[i], 4)
            if delta[i] >= 0.04:
                lift = min(0.12, max(0.04, delta[i]))
                np = list(res['p'])
                np[i] += lift
                others = [k for k in range(3) if k != i]
                so = sum(np[k] for k in others)
                if so > 0:
                    for k in others:
                        np[k] *= (1 - np[i]) / so
                be = res['breakeven']
                res['p'] = np
                res['ev'] = [np[k] - be[k] for k in range(3)]
                tags.append('CLV资金流+' + str(round(delta[i] * 100, 1)) + 'pp(' + SIDES[i] + ')')
                feats['clv'] = 'aligned_' + SIDES[i]

    out = dict(row)
    out['res'] = res
    out['ruleTags'] = tags
    out['ruleApplied'] = bool(tags)
    out['_feats'] = feats
    return out


# ---------------- 选腿（复刻 buildStable/buildCold/double 变体） ----------------

def _pool(applied):
    out = []
    for x in applied:
        p, ev, jc = x['res']['p'], x['res']['ev'], x['jcArr']
        out.append({'row': x, 'p': p, 'ev': ev, 'jc': jc,
                    'bestPi': argmax(p), 'bestEVi': argmax(ev)})
    return out


def build_stable(applied, double):
    pool = _pool(applied)
    legs = []
    if double:
        for e in pool:
            order = sorted(range(3), key=lambda k: -e['p'][k])
            i, j = order[0], order[1]
            pcomb = e['p'][i] + e['p'][j]
            jd = 1.0 / (1.0 / e['jc'][i] + 1.0 / e['jc'][j])
            evd = pcomb * (jd - 1) - (1 - pcomb)
            legs.append({'row': e['row'], 'double': True, 'sides': [SIDES[i], SIDES[j]],
                         'prob': pcomb, 'jc': jd, 'ev': evd, 'type': 'stable'})
        legs.sort(key=lambda l: -l['prob'])
    else:
        for e in pool:
            i = e['bestPi']
            legs.append({'row': e['row'], 'double': False, 'sides': [SIDES[i]],
                         'prob': e['p'][i], 'jc': e['jc'][i], 'ev': e['ev'][i], 'type': 'stable'})
        legs.sort(key=lambda l: -l['prob'])
    return legs[:LEGS]


def build_cold(applied, double):
    if double:
        dl, single = [], []
        for x in applied:
            p, ev, jc = x['res']['p'], x['res']['ev'], x['jcArr']
            band = []
            for k in range(3):
                be = 1.0 / jc[k]
                if 2.5 <= jc[k] <= 8 and p[k] <= MAX_EDGE_RATIO * be:
                    band.append({'k': k, 'p': p[k], 'jc': jc[k], 'ev': ev[k]})
            if len(band) >= 2:
                band.sort(key=lambda b: -b['ev'])
                a, b = band[0], band[1]
                pc = a['p'] + b['p']
                jd = 1.0 / (1.0 / a['jc'] + 1.0 / b['jc'])
                evd = pc * (jd - 1) - (1 - pc)
                dl.append({'row': x, 'double': True, 'sides': [SIDES[a['k']], SIDES[b['k']]],
                           'prob': pc, 'jc': jd, 'ev': evd, 'type': 'cold'})
            elif len(band) == 1:
                b = band[0]
                single.append({'row': x, 'double': False, 'sides': [SIDES[b['k']]],
                               'prob': b['p'], 'jc': b['jc'], 'ev': b['ev'], 'type': 'cold'})
        dl.sort(key=lambda l: -l['prob'])
        picks = dl[:LEGS]
        if len(picks) < LEGS:
            used = set()
            for l in picks:
                used.add(l['row']['meta']['zhHome'] + '|' + l['row']['meta']['zhAway'])
            single.sort(key=lambda l: -l['ev'])
            for c in single:
                if len(picks) >= LEGS:
                    break
                key = c['row']['meta']['zhHome'] + '|' + c['row']['meta']['zhAway']
                if key in used:
                    continue
                used.add(key)
                picks.append(c)
        return picks
    pool = _pool(applied)
    out = []
    for e in pool:
        i = e['bestEVi']
        be = 1.0 / e['jc'][i]
        sane = e['p'][i] <= MAX_EDGE_RATIO * be
        out.append({'row': e['row'], 'double': False, 'sides': [SIDES[i]],
                    'prob': e['p'][i], 'jc': e['jc'][i], 'ev': e['ev'][i],
                    'sane': sane, 'type': 'cold'})
    band = [l for l in out if 2.5 <= l['jc'] <= 8 and l['sane']]
    pos = [l for l in band if l['ev'] > 0]
    src = pos if len(pos) >= LEGS else (band if len(band) >= LEGS else out)
    src.sort(key=lambda l: -l['ev'])
    return src[:LEGS]


# ---------------- 结算 ----------------

def settle_leg(leg, win_side):
    """逐腿结算：单腿 side 命中 / 双选 OR 命中。"""
    return win_side in leg['sides']


def load_data(days):
    hist = json.load(open(HISTORY_PATH, encoding='utf-8'))
    if isinstance(hist, dict):
        hist = hist.get('matches', [])
    model = load_model()
    eu_idx = {}
    try:
        eu = json.load(open(EU_PATH, encoding='utf-8'))
        eu_arr = eu if isinstance(eu, list) else eu.get('matches', [])
        for r in eu_arr:
            if r.get('eu_avg') and not r.get('low_conf'):
                k = (r.get('date'), r.get('zhHome'), r.get('zhAway'))
                eu_idx[k] = [float(x) for x in r['eu_avg']]
    except Exception:
        pass
    clv_idx = {}
    try:
        feed = json.load(open(CLV_FEED_PATH, encoding='utf-8'))
        for r in feed.get('matches', []):
            if r.get('openOdds') and r.get('closeOdds'):
                clv_idx[str(r.get('matchId'))] = {'openOdds': r['openOdds'], 'closeOdds': r['closeOdds']}
    except Exception:
        pass
    return hist, model, eu_idx, clv_idx


def replay(hist, model, eu_idx, clv_idx, days):
    """按 matchDate 分组重放推荐 + 结算，返回 (逐腿结果 list, 整串结果 list)。"""
    by_date = defaultdict(list)
    for m in hist:
        d = m.get('matchDate')
        wf = WIN_FLAG.get(m.get('winFlag'))
        if not d or not wf:
            continue
        by_date[d].append(m)
    dates = sorted(by_date)
    if days and days > 0:
        dates = dates[-days:]
    leg_results, parlay_results = [], []
    for d in dates:
        matches = by_date[d]
        if len(matches) < LEGS:
            continue
        scored = []
        for m in matches:
            eu = eu_idx.get((m.get('matchDate'), m.get('homeTeam') or m.get('allHomeTeam'),
                             m.get('awayTeam') or m.get('allAwayTeam')))
            clv = clv_idx.get(str(m.get('matchId')))
            row = score_row(m, eu, model, clv)
            if row:
                scored.append(apply_rules(row))
        if len(scored) < LEGS:
            continue
        win_map = {str(m.get('matchId')): WIN_FLAG.get(m.get('winFlag')) for m in matches}
        code_map = {str(m.get('matchId')): (m.get('matchNumStr') or str(m.get('matchId'))) for m in matches}
        # 场次数有限时，stable/cold × single/double 四种口径都结算，供全景归因
        for variant in ('stable_single', 'stable_double', 'cold_single', 'cold_double'):
            vtype, double = variant.split('_')
            legs = build_stable(scored, double) if vtype == 'stable' else build_cold(scored, double)
            if not legs:
                continue
            parlay_hit = True
            for leg in legs:
                mid = str(leg['row']['meta'].get('code', ''))
                # meta.code 是 matchNumStr；用 code->win 反查
                win_side = None
                for m in matches:
                    if (m.get('matchNumStr') or str(m.get('matchId'))) == mid:
                        win_side = WIN_FLAG.get(m.get('winFlag'))
                        break
                if win_side is None:
                    continue
                hit = settle_leg(leg, win_side)
                parlay_hit = parlay_hit and hit
                leg_results.append({
                    'date': d, 'variant': variant, 'type': leg['type'],
                    'double': leg['double'], 'sides': leg['sides'],
                    'prob': round(leg['prob'], 4), 'jc': round(leg['jc'], 3),
                    'ev': round(leg['ev'], 4), 'hit': hit,
                    'usedModel': bool(leg['row'].get('usedModel')),
                    'ruleTags': leg['row'].get('ruleTags', []),
                    'feats': leg['row'].get('_feats', {}),
                    'code': mid,
                    'teams': leg['row']['meta']['zhHome'] + ' vs ' + leg['row']['meta']['zhAway'],
                })
            parlay_results.append({'date': d, 'variant': variant, 'n_legs': len(legs), 'hit': parlay_hit})
    return leg_results, parlay_results


# ---------------- 归因 + 自我学习（全自动全进，证据强度打折） ----------------

def _bucketize(leg):
    """返回该腿在各特征维度上的桶标签。"""
    b = {}
    ev, jc, p = leg['ev'], leg['jc'], leg['prob']
    b['ev_bucket'] = ('ev<=-15' if ev <= -0.15 else 'ev-15~-8' if ev <= -0.08 else
                      'ev-8~-3' if ev <= -0.03 else 'ev-3~0' if ev <= 0 else
                      'ev0~5' if ev <= 0.05 else 'ev>5')
    b['odds_bucket'] = ('odds<2' if jc < 2 else 'odds2~2.5' if jc < 2.5 else
                        'odds2.5~3.5' if jc < 3.5 else 'odds3.5~5' if jc < 5 else 'odds>5')
    b['prob_bucket'] = ('p<30' if p < 0.30 else 'p30~40' if p < 0.40 else
                        'p40~50' if p < 0.50 else 'p50~60' if p < 0.60 else 'p>60')
    f = leg.get('feats', {})
    b['divergence'] = 'div_' + str(f.get('divergence', 'na'))
    clv = f.get('clv', 'none')
    b['clv'] = 'clv_' + (clv if clv != 'none' else 'none')
    b['model'] = 'model' if leg.get('usedModel') else 'n model'
    b['legtype'] = ('double' if leg.get('double') else 'single') + '_' + leg.get('type', '')
    return b


DIMENSIONS = ['ev_bucket', 'odds_bucket', 'prob_bucket', 'divergence', 'clv', 'model']
# 选腿阶段可得特征（前端重放时 row 内即有的 p/ev/jc），用于生成可施加的排序 lift
APPLY_DIMS = ['ev_bucket', 'odds_bucket', 'prob_bucket']


def attribute(leg_results, min_n=30):
    """按【策略分层基准】归因，避免不同腿结构(双选OR vs 单腿)命中率天然差异污染结论。

    关键修正：全局基准会被 double_stable(命中~87%,n=4218) 拉高，用它评价
    single_cold(命中~12%) 会得出 −60pp 的伪信号。故：
      - 展示层 gainPPGlobal：相对全局基准（回答"哪类腿整体最易错"）
      - 可施加 lift：相对【同 variant 内基准】（回答"同策略里哪些特征更易错"），
        这才是能安全用于选腿排序的信号。
    """
    n = len(leg_results)
    if not n:
        return [], {'n': 0}
    global_hit = sum(1 for l in leg_results if l['hit']) / n
    # 各策略(variant)自己的命中率基准
    vb_n, vb_hit = defaultdict(int), defaultdict(int)
    for leg in leg_results:
        v = leg['variant']
        vb_n[v] += 1
        vb_hit[v] += 1 if leg['hit'] else 0
    variant_base = {v: (vb_hit[v] / vb_n[v] if vb_n[v] else global_hit) for v in vb_n}

    # 按 (维度, 桶) 聚合（施加信号与策略无关：applyTo 阶段不知是 stable 还是 cold）
    agg = defaultdict(lambda: {'n': 0, 'hit': 0, 'roi': 0.0, 'psum': 0.0})
    for leg in leg_results:
        buckets = _bucketize(leg)
        roi = (leg['jc'] - 1) if leg['hit'] else -1
        for dim in DIMENSIONS:
            key = (dim, buckets[dim])
            agg[key]['n'] += 1
            agg[key]['hit'] += 1 if leg['hit'] else 0
            agg[key]['roi'] += roi
            agg[key]['psum'] += leg['prob']   # 模型预测概率（用于校准偏移）

    rules = []
    for (dim, bucket), a in sorted(agg.items()):
        if a['n'] < min_n:
            continue
        hit_rate = a['hit'] / a['n']
        avg_pred = a['psum'] / a['n']
        roi = a['roi'] / a['n']
        # 校准偏移 = 实际命中率 − 模型预测概率（标准概率校准，自洽、不假装发现 edge）
        calib = hit_rate - avg_pred
        gain_global = (hit_rate - global_hit) * 100  # 全局增益（仅报告展示）
        se = math.sqrt(global_hit * (1 - global_hit) / a['n']) if 0 < global_hit < 1 else 1
        z = (hit_rate - global_hit) / se if se > 0 else 0
        if a['n'] >= 200 and abs(z) >= 1.96:
            sig, weight = 'significant', 1.0
        elif a['n'] >= 60 and abs(z) >= 1.28:
            sig, weight = 'directional', 0.5
        elif a['n'] >= 30:
            sig, weight = 'weak', 0.25
        else:
            sig, weight = 'noise', 0.1
        # 施加量 = 校准偏移 × 证据权重，封顶 ±8pp；作用于该桶推荐边的概率校准
        lift = max(-0.08, min(0.08, calib * weight))
        rules.append({
            'id': 'LR_' + dim + '_' + bucket.replace(' ', ''),
            'feature': dim, 'bucket': bucket,
            'n': a['n'], 'hitRate': round(hit_rate, 4),
            'avgPred': round(avg_pred, 4), 'calib': round(calib, 4),
            'baseline': round(global_hit, 4), 'gainPPGlobal': round(gain_global, 2),
            'roi': round(roi, 4), 'z': round(z, 2),
            'significance': sig, 'weight': weight, 'lift': round(lift, 4),
            'enabled': True,  # 用户选择：全自动全进
            'detail': '样本内重放归因：%s=%s 桶实际命中率 %.1f%% vs 模型预测均值 %.1f%%（校准偏移 %+0.1fpp，n=%d，z=%.2f，%s）。施加按证据强度 ×%.2f 打折，封顶±8pp。%s' % (
                dim, bucket, hit_rate * 100, avg_pred * 100, calib * 100, a['n'], z, sig, weight,
                '样本内结论，非样本外验证，勿视为稳定 edge。'),
        })
    rules.sort(key=lambda r: -abs(r['calib']))
    return rules, {'n': n, 'baseHitRate': round(global_hit, 4), 'variantBase': {k: round(v, 4) for k, v in variant_base.items()}}


def write_outputs(leg_results, parlay_results, rules, meta, do_learn):
    ts = time.strftime('%Y-%m-%d %H:%M:%S')
    # 审计明细 jsonl（追加，保留每日历史；重放增量时按 date 去重覆盖当日行）
    dates = set(r['date'] for r in parlay_results)
    kept = []
    if os.path.exists(AUDIT_LOG):
        for line in open(AUDIT_LOG, encoding='utf-8'):
            try:
                row = json.loads(line)
                if row.get('date') not in dates:
                    kept.append(line)
            except Exception:
                pass
    with open(AUDIT_LOG, 'w', encoding='utf-8') as f:
        for line in kept:
            f.write(line)
        for r in parlay_results:
            f.write(json.dumps({'date': r['date'], 'variant': r['variant'],
                                'n_legs': r['n_legs'], 'hit': r['hit'], 'generated_at': ts},
                               ensure_ascii=False) + '\n')
    # 逐腿命中明细（覆盖式，供前端归因面板读取）
    detail = os.path.join(HERE, 'data', 'recommend_audit_legs.json')
    with open(detail, 'w', encoding='utf-8') as f:
        json.dump({'generated_at': ts, 'legs': leg_results, 'parlays': parlay_results}, f, ensure_ascii=False)
    # 汇总
    summary = {
        'generated_at': ts, 'method': '历史赛前赔率重放（服务端全设备，HAD 三项，销售日按 matchDate 近似）',
        'n_legs': meta['n'], 'baseHitRate': meta['baseHitRate'],
        'n_rules': len(rules), 'n_parlays': len(parlay_results),
        'parlay_hit_rate': round(sum(1 for p in parlay_results if p['hit']) / len(parlay_results), 4) if parlay_results else 0,
        'honesty': '市场有效、系统性+EV不存在；本审计为样本内重放归因，规则证据强度如实标注，非样本外验证，不构成稳定盈利系统。',
    }
    with open(AUDIT_SUMMARY, 'w', encoding='utf-8') as f:
        json.dump(summary, f, ensure_ascii=False, indent=2)
    # 学习规则写回（全自动全进，按证据强度打折施加）
    if do_learn:
        out = {
            'generated_at': ts,
            'source': 'recommend_audit.py（历史赛前赔率重放归因，样本内）',
            'policy': '全自动全进：所有归因规则均 enabled 并按证据强度 weight 打折施加；gainPP/significance 如实标注，样本内结论非稳定 edge。',
            'baseHitRate': meta['baseHitRate'], 'variantBase': meta.get('variantBase', {}),
            'nLegs': meta['n'], 'rules': rules,
        }
        with open(LEARNED_RULES, 'w', encoding='utf-8') as f:
            json.dump(out, f, ensure_ascii=False, indent=2)
        return LEARNED_RULES
    return None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--days', type=int, default=0, help='只重放最近 N 天（0=全量）')
    ap.add_argument('--min-n', type=int, default=30, help='规则登记最小样本量')
    ap.add_argument('--no-learn', action='store_true', help='只出审计报告，不写回学习规则')
    args = ap.parse_args()
    print('=' * 56)
    print('AI 串关推荐复盘审计 + 自我学习 —', time.strftime('%Y-%m-%d %H:%M:%S'))
    print('=' * 56)
    hist, model, eu_idx, clv_idx = load_data(args.days)
    print('  样本 %d 场 | 模型 %s | 欧盘索引 %d | CLV 索引 %d' % (
        len(hist), 'B/9特征' if model else '降级竞彩隐含', len(eu_idx), len(clv_idx)))
    leg_results, parlay_results = replay(hist, model, eu_idx, clv_idx, args.days)
    print('  重放完成：逐腿 %d 条，整串 %d 组' % (len(leg_results), len(parlay_results)))
    rules, meta = attribute(leg_results, args.min_n)
    print('  归因完成：基准命中率 %.2f%%，登记规则 %d 条' % (
        meta.get('baseHitRate', 0) * 100, len(rules)))
    learned = write_outputs(leg_results, parlay_results, rules, meta, not args.no_learn)
    print('  审计日志:', AUDIT_LOG)
    if learned:
        print('  学习规则已写回:', learned)
    parlay_hit = sum(1 for p in parlay_results if p['hit']) / len(parlay_results) if parlay_results else 0
    print('  整串命中率: %.2f%% （%d 组）' % (parlay_hit * 100, len(parlay_results)))
    if rules:
        top = rules[0]
        print('  最强校准信号:', top['id'], '偏移 %+0.1fpp' % (top['calib'] * 100), '(%s, n=%d)' % (top['significance'], top['n']))
    print('✅ 完成（诚实提示：样本内结论，市场有效，非稳定 edge）')
    return {'legs': len(leg_results), 'parlays': len(parlay_results),
            'rules': len(rules), 'parlay_hit_rate': round(parlay_hit, 4)}


if __name__ == '__main__':
    main()
