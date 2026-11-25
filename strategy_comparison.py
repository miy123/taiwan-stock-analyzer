"""
把 App 的**每一個策略**放在同一次回測裡比較 —— 這樣「哪個比較強」才有答案。

## 為什麼非做不可

選股頁的策略說明本來寫的是形容詞（「✅實證最強」「✅族群動能有效」），
使用者根本無從判斷哪個強。而且更糟的是：那些數字來自**不同次回測**
（趨勢分來自 139 期的 factor_3y，族群來自 179 期的 main_3y），
本專案自己的結論就是「跨 run 名次會變，全距 0.6~0.76% 大於模型間差異，
只能在同一次執行內比較」。所以先前就算把數字寫上去，比較也是無效的。

## 做法

**直接呼叫 `services/strategies.select()`** —— 測的就是 App 實際在跑的那份定義，
而不是在這裡複製一份篩選邏輯（複製一份就會漂移，這個坑本專案踩過很多次）。

每個換股日建出與掃描結果同構的 row（stock_id / trend_score / pe_ratio /
potential / is_limit_up / max_streak），交給 select() 挑前 10 名，
再用 +20／+40／+60 交易日的實際報酬驗收。所有策略共用同一批日期、
同一個等權基準 → 直接可比。

Point-in-time：本益比在官方快照用證交所每日本益比（與 App 讀的官方本益比是同一個數字），
Yahoo 快照用月度 EPS 快照 × 當日股價；**同業中位數也用同一天的那批
本益比現算**（`sector.pe_medians`，與 App 同一個實作），不是拿今天的中位數回套；
漲停由當日價量判定
（呼叫 `limit_up.streaks_from_closes`，與 App 同一份定義與同一組常數）；
族群動能由當日往前 60 日報酬算。

第 5 步起的預設：最新的證交所官方快照（含期間內已下市的公司）、全部歷史、每個交易日都是進場點
（等於把所有換股相位一起算）、股票池 pit（未還原成交金額、排除停牌與已下市）、次日開盤成交、
大盤日曆持有期（持有期間下市就用最後收盤出場）。另外對 0050 算超額與 beta／alpha。

重現第 5 步以前的結果（舊設定、Yahoo 快照、近 5 年、每 5 日）：
    python3 strategy_comparison.py --snapshot 20261022-1737 --years 5 --every 5 \
        --universe legacy --execution close --forward legacy --eps-timeline legacy
（--eps-timeline legacy 是第 7 步加的：Yahoo 快照的本益比走 EPS 時間軸，舊結果用的是修正前的那一版。）
舊設定有兩處用到未來資訊（股票池用還原收盤排成交金額；「未來 60 列不存在的股票不放進當天排名」），
訊號日收盤其實買不到，而且 Yahoo 快照只有仍掛牌的公司（生存者偏誤）。（見 services/backtest_engine）
"""

import argparse
import json
import sys
from collections import defaultdict

import numpy as np

from services import trial_ledger as ledger
from services.price_snapshot import (
    open_snapshot, add_cli_arg as add_snapshot_arg, frozen_inputs_note,
)
from services.backtest_engine import (
    ResearchData, min_len_for, add_research_args, check_research_args, engine_note, official_guard, survivorship_note,
    add_eps_arg, eps_note, ledger_drop,
    survivorship_free,
)
from services.scoring import BUY_BAR
from services.strategies import STRATEGIES, select, PE_DISCOUNT_PCT
from services.backtest_stats import (
    t_stat, t_newey_west, nonoverlap, significance, paired_test, holm,
    excess_persistence, regress_nonoverlap,
)
from itertools import combinations

MIN_HISTORY = 260
FWD = [20, 40, 60]
ROUND_TRIP_COST = 0.585
RF_ANNUAL = 0.016          # 無風險利率（年），beta／alpha 迴歸先扣掉；與 backtest_engine.perf_summary 相同
TOPN_DEFAULT = 10


# 統計工具一律走 services/backtest_stats（唯一實作），這裡不再自己寫一份。
_t, _t_nw, _nonoverlap = t_stat, t_newey_west, nonoverlap


def main():
    ap = argparse.ArgumentParser()
    # --pool  用幾檔（0 ＝ 全部上市）。清單與排序是**建立價格快照那天**的，
    #         所以池子開越大、前視偏誤越小；預設全用。
    # --stocks 每個換股日實際可投資幾檔，改由**當日**流動性排序決定（見下方）。
    ap.add_argument("--pool", type=int, default=0)
    ap.add_argument("--stocks", type=int, default=400)
    ap.add_argument("--every", type=int, default=1,
                    help="每幾個交易日一個進場點（預設 1：每天都進場，等於把所有相位一起算）")
    # 預設 5 年（約 179 期）而不是 3 年（139 期）。
    # ⚠️ 理由：修正重疊視窗（Newey-West）之後標準誤變大，3 年的樣本讓每個
    #    正向策略的 t 都掉到 1.6 以下，分不出誰有效。同一批資料拉到 5 年後
    #    趨勢結構分 t 從 1.59 回到 2.03——**差別是樣本量，不是模型**。
    #    ⚠️ 2026-10 更正：5 年不是資料來源的上限，是 period="5y" 自己設的；
    #    yfinance 的台股日線大多回溯到 2000 年，價格快照也存了完整歷史。
    #    下載窗 5 年扣掉 260 列暖身與 60 日前瞻，實際換股期間只有約 3.7 年。
    ap.add_argument("--years", type=float, default=None,
                    help="只看最近幾年（預設：快照裡的全部歷史；第 5 步以前是 5.0）")
    ap.add_argument("--topn", type=int, default=TOPN_DEFAULT)
    ap.add_argument("--min-turnover", type=float, default=1e7)
    # 引擎選項（services/backtest_engine.add_research_args）：第 5 步起預設是新設定
    add_research_args(ap)
    add_eps_arg(ap)
    add_snapshot_arg(ap)
    args = ap.parse_args()
    check_research_args(ap, args)

    span = (f"{args.start} 起" if args.start else "全部歷史" if args.years is None else f"近{args.years}年")
    print(f"設定: 前{args.stocks}檔 / 每{args.every}日換股 / {span} / "
          f"選前{args.topn}名\n")

    # 價格、上市清單、產業分類一律來自凍結的價格快照（services/price_snapshot），
    # 不再即時下載 —— 同一份快照重跑，結果逐位元相同。
    snap = open_snapshot(args.snapshot)
    bad = official_guard(snap, forward=args.forward)
    if bad:
        sys.exit("❌ " + bad)
    print(f"價格快照 {snap.id}（資料截止 {snap.asof.date()}）")
    # 資料、換股日、股票池、每日訊號與持有期報酬一律走共用引擎（services/backtest_engine），
    # 不再在這裡自己寫一份迴圈 —— 同一套程式也給 portfolio_sim 用。
    period = "max" if (args.start or args.years is None) else "5y"
    data = ResearchData.load(snap, period=period, pool=args.pool,
                             min_len=min_len_for(args.universe, MIN_HISTORY + max(FWD)),
                             eps_mode=args.eps_timeline)
    codes = snap.pool(args.pool)
    print(f"可用 {len(data.enriched)} 檔")

    import pandas as pd

    # 本益比：官方快照用證交所每日本益比；Yahoo 快照用估值快照反推的 EPS 時間軸（2022-09 以前沒有）
    val_dates = data.val_dates if data.pe_source == "eps_timeline" else []
    if data.pe_source == "twse_daily":
        print("本益比：證交所每日本益比（官方快照）\n")
    else:
        print(f"估值快照 {len(val_dates)} 個日期，EPS 涵蓋 {data.eps_codes()} 檔"
              f"（EPS 時間軸 {data.eps_mode}）\n")

    common = data.common
    rebal = data.grid(args.years, args.every, fwd_max=max(FWD), phase=args.phase, start=args.start)
    if not rebal:
        sys.exit("沒有任何換股日（資料太短，或 --start 太晚）")
    # 0050：另一個基準（同池等權之外，投資人實際能買的大盤）。同一套成交規則算它的持有期報酬
    etf = ResearchData({"0050": snap.index("0050", period="max")})

    def etf_fwd(di):
        p0 = etf.exec_price("0050", common[di], args.execution)
        out_ = {}
        for h in FWD:
            p1 = etf.exec_price("0050", common[di + h], args.execution) if di + h < len(common) else None
            out_[h] = (p1 / p0 - 1) * 100 if (p0 and p1) else None
        return out_
    end_i = len(common) - max(FWD) - 1
    print(f"換股日 {len(rebal)} 個（{common[rebal[0]].date()} ~ {common[end_i].date()}）"
          f"　股票池 {args.universe}／成交 {args.execution}／持有期 {args.forward}／相位 {args.phase}\n")

    keys = [s["key"] for s in STRATEGIES]
    # 交叉篩選：同時擠進兩個策略前 N 名的股票。使用者會用這個選股，
    # 那就必須知道它到底有沒有比單一策略好——本專案已三次驗證「多加一層過濾更差」，
    # 交集本質上就是再加一層過濾，不能只憑「兩個都選中應該更可靠」的直覺。
    CROSS_N = 20
    pairs = list(combinations(keys, 2))
    res = {k: {h: [] for h in FWD} for k in keys}
    addon = {k: {h: [] for h in FWD} for k in keys}      # 疊上估值門檻後
    # 同一份數字再按日期存一份：配對檢定只比「兩邊都有選到股票的同一批日期」
    resd = {k: {h: {} for h in FWD} for k in keys}
    addond = {k: {h: {} for h in FWD} for k in keys}
    addon_n = defaultdict(list)
    cross = {f"{a}+{b}": {h: [] for h in FWD} for a, b in pairs}
    crossd = {f"{a}+{b}": {h: {} for h in FWD} for a, b in pairs}
    cross_n = defaultdict(list)
    picked_n = defaultdict(list)
    dates_used = []
    # beta／alpha 與對 0050 的超額要用「原始報酬」：選中的平均、同池等權、0050，按日期存
    rawd = {k: {h: {} for h in FWD} for k in keys}
    benchd = {h: {} for h in FWD}
    etfd = {h: {} for h in FWD}

    for k, di in enumerate(rebal):
        date = common[di]
        ds = date.strftime("%Y%m%d")
        if k % 20 == 0:
            print(f"  {k}/{len(rebal)}  {date.date()}", flush=True)

        # ① 投資範圍由**當日**的流動性決定 —— 不是拿今天的成交金額回頭挑池子。
        #
        # ⚠️ 這裡原本是「用今天的成交金額排序取前 400 檔」，那是直接與報酬相關的
        #    前視偏誤：2023 年冷門、後來才變熱門的股票會被放進池子，而
        #    「後來變熱門」常常就是因為它漲了很多。現在改成每個換股日各自用
        #    當日往前 20 日的平均成交金額排序取前 `--stocks` 檔。
        cand = data.universe(date, args.stocks, args.min_turnover, mode=args.universe)
        # 當日訊號：與 App 同一套函式。舊做法要求「未來 max(FWD) 列都存在」才放進排名，
        # 那用到了未來資訊；--forward market 就不看未來。
        rows = data.rows(date, cand, potential=True, pe=True, limitup=True,
                         require_future=(max(FWD) if args.forward == "legacy" else 0))
        kept = []
        for r in rows:
            f = data.forward_returns(r, di, FWD, execution=args.execution,
                                     calendar="own" if args.forward == "legacy" else "market")
            if f is None:
                continue
            r["_fwd"] = f
            kept.append(r)
        rows = kept
        if len(rows) < 50:
            continue

        dates_used.append(date)
        bench = {h: float(np.mean([r["_fwd"][h] for r in rows])) for h in FWD}
        ef = etf_fwd(di)
        for h in FWD:
            benchd[h][date] = bench[h]
            etfd[h][date] = ef[h]
        ctx = {"buy_bar": 58, "horizon_key": None, "trend_bar": BUY_BAR}

        # 估值門檻是使用者可以疊在**任一策略**上的加掛條件，所以每個策略都要量
        # 「加了它會怎樣」。體質門檻量不出來（財報沒有歷史快照），
        # 但估值門檻吃的 `pe_rel_pct` 在這裡是 point-in-time 算出來的，量得到。
        ctx_pe = {**ctx, "pe_bar": PE_DISCOUNT_PCT}
        for sdef in STRATEGIES:
            try:
                sel_pe = select(sdef, rows, ctx_pe)[:args.topn]
            except Exception:
                sel_pe = []
            addon_n[sdef["key"]].append(len(sel_pe))
            if sel_pe:
                for h in FWD:
                    r = float(np.mean([x["_fwd"][h] for x in sel_pe]))
                    addon[sdef["key"]][h].append(r - bench[h])
                    addond[sdef["key"]][h][date] = r - bench[h]

        topsets = {}
        for sdef in STRATEGIES:
            try:
                sel = select(sdef, rows, ctx)
            except Exception:
                sel = []
            topsets[sdef["key"]] = sel[:CROSS_N]
            sel = sel[:args.topn]
            picked_n[sdef["key"]].append(len(sel))
            if not sel:
                continue
            for h in FWD:
                r = float(np.mean([x["_fwd"][h] for x in sel]))
                res[sdef["key"]][h].append(r - bench[h])
                resd[sdef["key"]][h][date] = r - bench[h]
                rawd[sdef["key"]][h][date] = r

        for a, b in pairs:
            ida = {x["stock_id"] for x in topsets.get(a, [])}
            both = [x for x in topsets.get(b, []) if x["stock_id"] in ida]
            cross_n[f"{a}+{b}"].append(len(both))
            if len(both) < 2:       # 只有 1 檔的組合是雜訊，不計入
                continue
            for h in FWD:
                r = float(np.mean([x["_fwd"][h] for x in both]))
                cross[f"{a}+{b}"][h].append(r - bench[h])
                crossd[f"{a}+{b}"][h][date] = r - bench[h]

    print(f"\n有效換股日 {len(dates_used)} 個\n")
    print("=" * 100)
    print(f"同一次回測、同一批日期、同一個基準 —— 選前 {args.topn} 名的超額報酬")
    print("=" * 100)
    label_of = {s["key"]: s["label"] for s in STRATEGIES}
    # ⚠️ 對外報告的 t 一律是 **Newey-West**：每 `--every` 天換股、持有 h 天，
    #    相鄰 h/every 期的持有區間重疊，139 個觀測不是獨立樣本。
    #    `t_raw` 仍存進 json 供對照，但**不要拿它下結論**。
    print(f"{'策略':<22}{'有標的期數':>9}{'平均檔數':>8}"
          + "".join(f"{'+' + str(h) + '日':>10}{'tNW':>7}{'t舊':>7}{'贏率':>6}"
                    for h in FWD))
    def _vs_0050_and_beta(kk, h):
        """
        對 0050 的超額（逐期差、Newey-West＋校準門檻），以及 beta／alpha：
        選中的報酬對「同池等權」與「0050」迴歸（重疊序列每 h/every 期取一個、所有起始位移都做）。
        「超額」裡有多少只是 beta>1 的槓桿，看 alpha 才知道。
        """
        ds = [d for d in sorted(rawd[kk][h]) if etfd[h].get(d) is not None]
        if len(ds) < 20:
            return {}
        r = np.array([rawd[kk][h][d] for d in ds])
        b = np.array([benchd[h][d] for d in ds])
        e = np.array([etfd[h][d] for d in ds])
        diff = list(r - e)
        t_e = _t_nw(diff, h / args.every - 1)
        sg = significance(t_e, len(diff), h, args.every)
        rf_h = ((1 + RF_ANNUAL) ** (h / 252) - 1) * 100
        stride = h / args.every

        def ab(x):
            g = regress_nonoverlap(r, x, stride, lag=0, rf=rf_h)
            if g is None:
                return None
            g = {k_: (round(v_, 4) if isinstance(v_, float) else v_) for k_, v_ in g.items()}
            g["alpha_annual"] = round(g["alpha"] * 252 / h, 2)      # 每期 % → 年化 %（單利）
            return g
        return {"vs_0050": {"excess": round(float(np.mean(diff)), 2), "t": round(t_e, 2),
                            "t_crit": sg["t_crit"], "p_value": sg["p_value"],
                            "significant": sg["significant"], "periods": len(diff)},
                "beta_alpha": {"vs_universe": ab(b), "vs_0050": ab(e)}}

    out = {}
    for kk in keys:
        line = f"{label_of[kk]:<22}{len(res[kk][20]):>9}{np.mean(picked_n[kk]):>8.1f}"
        rec = {"periods_with_picks": len(res[kk][20]),
               "avg_picks": round(float(np.mean(picked_n[kk])), 1)}
        for h in FWD:
            xs = res[kk][h]
            if not xs:
                line += f"{'—':>10}{'—':>7}{'—':>7}{'—':>6}"
                rec[f"h{h}"] = None
                continue
            win = 100 * sum(1 for x in xs if x > 0) / len(xs)
            overlap = h / args.every           # 重疊的期別數
            tnw = _t_nw(xs, overlap - 1)
            sg = significance(tnw, len(xs), h, args.every)   # 校準門檻，不是 1.96
            line += f"{np.mean(xs):>+9.2f}%{tnw:>7.2f}{_t(xs):>7.2f}{win:>5.0f}%"
            rec[f"h{h}"] = {"excess": round(float(np.mean(xs)), 2),
                            "t": round(tnw, 2),          # ← 對外的 t 就是 NW
                            "t_crit": sg["t_crit"], "p_value": sg["p_value"],
                            "significant": sg["significant"],
                            # 校準門檻的前提檢查：持有期以外還有自我相關時，門檻可能偏低
                            "persistence": excess_persistence(xs, h, args.every),
                            "t_raw": round(_t(xs), 2),   # 舊的（高估），僅供對照
                            "overlap": round(overlap, 1),
                            "nonoverlap": _nonoverlap(xs, overlap),
                            "beat_rate": round(win, 1),
                            "periods": len(xs),
                            "net_excess": round(float(np.mean(xs)) - ROUND_TRIP_COST, 2)}
            rec[f"h{h}"].update(_vs_0050_and_beta(kk, h))
        print(line)
        out[kk] = rec

    # ── 對 0050 的超額、beta／alpha ─────────────────────────────────────────
    print()
    print("=" * 100)
    print("對 0050 的超額（* ＝校準門檻下顯著），以及 beta／alpha"
          "（選中的報酬對同池等權、對 0050 迴歸；不重疊子樣本的中位數，α 已扣無風險利率、年化）")
    print("=" * 100)
    nan = float("nan")
    for kk in keys:
        for h in FWD:
            r_ = out[kk].get(f"h{h}") or {}
            v_ = r_.get("vs_0050")
            if not v_:
                continue
            u_ = (r_.get("beta_alpha") or {}).get("vs_universe") or {}
            e_ = (r_.get("beta_alpha") or {}).get("vs_0050") or {}
            print(f"  {label_of[kk]:<22} +{h}日  對0050 {v_['excess']:+6.2f}% t={v_['t']:+5.2f}"
                  f"{'*' if v_['significant'] else ' '}"
                  f"   等權 β={u_.get('beta', nan):.2f} α={u_.get('alpha_annual', nan):+5.1f}%"
                  f"（t 中位 {u_.get('alpha_t', nan):+.2f}）"
                  f"   0050 β={e_.get('beta', nan):.2f} α={e_.get('alpha_annual', nan):+5.1f}%"
                  f"（t 中位 {e_.get('alpha_t', nan):+.2f}）")

    # ── 配對檢定：每個策略 vs 趨勢結構分，用同一批日期的逐期差 ──────────────
    # 比強弱不能看兩個 t 值誰大：兩個策略選到的股票高度重疊時，差的標準誤遠小於
    # 各自的標準誤。四個比較一起做，所以另外給 Holm 校正後的 p。
    if "trend" in keys:
        print("\n配對檢定：各策略 − 趨勢結構分（同一批日期；p_holm 只在同一持有期內校正）")
        for h in FWD:
            pv = {}
            for kk in keys:
                if kk == "trend" or not (out.get(kk) or {}).get(f"h{h}"):
                    continue
                pt = paired_test(resd[kk][h], resd["trend"][h], h, args.every)
                out[kk][f"h{h}"]["paired_vs_trend"] = pt
                pv[kk] = pt["p_value"]
            for kk, adj in holm(pv).items():
                pt = out[kk][f"h{h}"]["paired_vs_trend"]
                pt["p_holm"] = round(adj, 6) if adj is not None else None
                # 對外下結論用這個（同一持有期內同時比了好幾個策略）
                pt["significant_holm"] = bool(adj is not None and adj <= 0.05)
                if pt["mean_diff"] is not None:
                    print(f"  +{h}日 {label_of[kk]:<22} 差 {pt['mean_diff']:+.2f}%"
                          f"  t={pt['t']:+.2f}（門檻 ±{pt['t_crit']:.2f}）"
                          f"  p={pt['p_value']:.3f}  p_holm={pt['p_holm']:.3f}")

    print()
    print("=" * 100)
    print("完全不重疊的子樣本檢驗（每 h/every 期取一個，所有起始位移都算）")
    print("=" * 100)
    for h in FWD:
        print(f"  +{h}日（每組約 {int(len(rebal) / (h / args.every))} 期、"
              f"{int(h / args.every)} 組）")
        for kk in keys:
            no = (out[kk].get(f"h{h}") or {}).get("nonoverlap") or {}
            if not no:
                print(f"    {label_of[kk]:<22} 樣本不足")
                continue
            print(f"    {label_of[kk]:<22} t 中位 {no['t_med']:+5.2f}"
                  f"　範圍 {no['t_min']:+5.2f} ~ {no['t_max']:+5.2f}")

    # ── 交叉篩選：同時進兩個策略前 N 名 ──────────────────────────────────
    print("\n" + "=" * 100)
    print(f"交叉篩選：同時擠進兩個策略前 {CROSS_N} 名的股票（≥2檔才計入）")
    print("=" * 100)
    print(f"{'組合':<30}{'有交集期數':>10}{'平均檔數':>8}"
          + "".join(f"{'+' + str(h) + '日':>10}{'t':>7}" for h in FWD))
    cross_out = {}
    for a, b in pairs:
        kk = f"{a}+{b}"
        xs20 = cross[kk][20]
        if len(xs20) < 20:
            print(f"{kk:<30}{len(xs20):>10}{np.mean(cross_n[kk]):>8.1f}"
                  f"   期數不足，不下結論")
            continue
        line = f"{kk:<30}{len(xs20):>10}{np.mean(cross_n[kk]):>8.1f}"
        rec = {"periods": len(xs20), "avg_picks": round(float(np.mean(cross_n[kk])), 1)}
        for h in FWD:
            xs = cross[kk][h]
            _tnw = _t_nw(xs, h / args.every - 1)
            line += f"{np.mean(xs):>+9.2f}%{_tnw:>7.2f}"
            rec[f"h{h}"] = {"excess": round(float(np.mean(xs)), 2), "t": round(_tnw, 2),
                            "periods": len(xs),
                            **{k_: v_ for k_, v_ in significance(
                                _tnw, len(xs), h, args.every).items() if k_ != "t"}}
        print(line)
        cross_out[kk] = rec
        # 與「單獨用較強的那一個」比
        for h in (60,):
            solo = max(float(np.mean(res[a][h])), float(np.mean(res[b][h])))
            d = float(np.mean(cross[kk][h])) - solo
            print(f"{'':<30}  → +{h}日 比單獨用較強的那個 {d:+.2f}%"
                  f"（{'交集較優' if d > 0 else '交集較差'}）")
            cross_out[kk]["vs_best_solo_h60"] = round(d, 2)
            # ⚠️ 上面那個差是「不同批日期」的平均相減（交集有選到股的日期較少）。
            #    配對檢定只比同一批日期，才是公平的比較。
            best = a if float(np.mean(res[a][h])) >= float(np.mean(res[b][h])) else b
            cross_out[kk]["paired_vs_best_solo_h60"] = dict(
                paired_test(crossd[kk][h], resd[best][h], h, args.every), solo=best)

    # 走查：前後半段各自獨立，看名次穩不穩
    print("\n" + "=" * 100)
    print("走查：前半段 vs 後半段（名次會不會翻盤）")
    print("=" * 100)
    mid = len(dates_used) // 2
    wf_cells = []
    for h in FWD:
        print(f"\n  +{h}日")
        for kk in keys:
            xs = res[kk][h]
            if len(xs) < 20:
                print(f"    {label_of[kk]:<22} 樣本不足")
                continue
            m = len(xs) // 2
            a, b = xs[:m], xs[m:]
            _lag = h / args.every - 1
            # 試驗紀錄簿：輸出只存兩段的平均，印出來的 t 另外記
            wf_cells += [ledger.cell("walk_forward", f"{kk}:{half}", h, _t_nw(seg, _lag), len(seg),
                                     args.every, float(np.mean(seg)))
                         for half, seg in (("first_half", a), ("second_half", b))]
            print(f"    {label_of[kk]:<22} 前半 {np.mean(a):+6.2f}%"
                  f"（t={_t_nw(a, _lag):+5.2f}）　後半 {np.mean(b):+6.2f}%"
                  f"（t={_t_nw(b, _lag):+5.2f}）")
            out[kk].setdefault("walk_forward", {})[f"h{h}"] = {
                "first_half": round(float(np.mean(a)), 2),
                "second_half": round(float(np.mean(b)), 2),
            }

    # ── 加掛估值門檻的影響 ───────────────────────────────────────────────
    print()
    print("=" * 100)
    print(f"加掛「估值門檻：本益比低於同業 {abs(PE_DISCOUNT_PCT):.0f}%」之後（疊在每個策略上）")
    print("=" * 100)
    print(f"{'策略':<22}{'平均檔數':>8}"
          + "".join(f"{'+' + str(h) + '日':>10}{'差':>9}" for h in FWD))
    addon_out = {}
    for kk in keys:
        rec = {"bar": PE_DISCOUNT_PCT,
               "avg_picks": round(float(np.mean(addon_n[kk])), 1),
               "periods_with_picks": len(addon[kk][20])}
        line = f"{label_of[kk]:<22}{np.mean(addon_n[kk]):>8.1f}"
        for h in FWD:
            xs, base = addon[kk][h], res[kk][h]
            if len(xs) < 20:
                line += f"{'樣本不足':>10}{'':>9}"
                continue
            m, d = float(np.mean(xs)), float(np.mean(xs)) - float(np.mean(base))
            line += f"{m:>+9.2f}%{d:>+8.2f}%"
            _ta = _t_nw(xs, h / args.every - 1)
            rec[f"h{h}"] = {"excess": round(m, 2),
                            "t": round(_ta, 2),
                            **{k_: v_ for k_, v_ in significance(
                                _ta, len(xs), h, args.every).items() if k_ != "t"},
                            "delta_vs_base": round(d, 2), "periods": len(xs),
                            # 加門檻前後的同日逐期差（delta_vs_base 是不同期數的平均相減）
                            "paired_vs_base": paired_test(addond[kk][h], resd[kk][h],
                                                          h, args.every)}
        print(line)
        addon_out[kk] = rec

    payload = {
        "data_snapshot": snap.describe(),
        "engine": {"universe": args.universe, "execution": args.execution,
                   "forward": args.forward, "phase": args.phase},
        "frozen_inputs_missing": frozen_inputs_note(),
        "pe_source": data.pe_source,
        **eps_note(data),
        "survivorship_free": survivorship_free(snap, data.enriched),
        "eps_timeline_last": val_dates[-1] if val_dates else None,
        "generated_periods": len(dates_used),
        "start": args.start,
        "rf_annual": RF_ANNUAL,
        # 兩個基準的平均持有期報酬（%）：同池等權（超額報酬的基準）與 0050（投資人實際能買的大盤）
        "benchmarks": {"universe": {f"h{h}": round(float(np.mean(list(benchd[h].values()))), 2)
                                    for h in FWD if benchd[h]},
                       "0050": {f"h{h}": round(float(np.mean([v for v in etfd[h].values()
                                                               if v is not None])), 2)
                                for h in FWD if any(v is not None for v in etfd[h].values())}},
        "date_range": [str(dates_used[0].date()), str(dates_used[-1].date())],
        "topn": args.topn,
        "method": ("同一次回測、同一批換股日、同一個當日等權基準；"
                   "直接呼叫 services/strategies.select()，測的就是 App 實跑的定義"),
        "every": args.every,
        "universe": {
            "pool": len(codes),
            "per_period_cap": args.stocks,
            "selection": "每個換股日各自用當日往前 20 日的平均成交金額排序取前 N 檔",
            "min_turnover": args.min_turnover,
        },
        # ⚠️ 畫面上要講的限制。t 已用 Newey-West 修正重疊視窗；
        #    生存者偏誤：Yahoo 快照修不掉（只有仍掛牌的公司），只能標明；官方快照含已下市公司。
        "caveats": {
            "t_stat": ("t 值為 Newey-West（Bartlett kernel，lag = 持有天數/換股間隔 − 1）。它在重疊視窗下仍會偏大，所以顯著與否用模擬校準的門檻（t_crit、p_value），不是 1.96；significant 就是這個判定。同時比好幾個策略時沒有校正多重檢定；`t_raw` 是未修正的舊算法，僅供對照"),
            "survivorship": survivorship_note(
                snap, f"股票池取自價格快照建立日（{snap.built_date.date()}）仍在上市的公司，"
                      "區間內已下市者完全不在樣本中——所有策略的數字都因此偏樂觀",
                loaded=data.enriched),
        },
        "strategies": out,
        "cross_screen": {"top_n_per_strategy": CROSS_N, "pairs": cross_out},
        # 使用者加選的估值門檻疊在每個策略上的實際影響。
        # 畫面上的說明由它生成（`app._pe_evidence_note`），不要寫死。
        "addon_pe": addon_out,
    }
    if val_dates and dates_used and (dates_used[-1] - pd.Timestamp(val_dates[-1])).days > 45:
        print(f"⚠️ 估值快照只到 {val_dates[-1]}，換股日延伸到 {dates_used[-1].date()} —— "
              "之後的本益比用的是較舊的 EPS（建快照前先跑 prefetch_histdata.py 補估值）")
    _miss = frozen_inputs_note()
    if _miss:
        print("⚠️ 價格快照裡凍結的估值／資券快照缺日期（相關模型用到的資料較少）："
              + "、".join(f"{k} {v['n']} 天" for k, v in _miss.items()))
    with open("strategy_comparison.json", "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    print("\n已存出 strategy_comparison.json")
    # 試驗紀錄簿：這次看過的每一格都記下來（多重檢定的分母，見 services/trial_ledger）
    ledger.record_quietly("strategy_comparison.py",
                          ledger.cells_strategy_comparison(payload, walk_forward=False) + wf_cells,
                          config=ledger.config_of(args, drop=ledger_drop(data)), argv=sys.argv[1:],
                          snapshot=snap.describe(), outputs=["strategy_comparison.json"])


if __name__ == "__main__":
    main()
