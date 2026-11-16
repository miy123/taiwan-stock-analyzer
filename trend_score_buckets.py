"""
連續趨勢結構分的「分數區間 → 後續表現」。

為什麼要單獨測：
  舊的 70 分門檻是在**離散長線分**上量出來的，那是完全不同的量表
  （離散分最高 94、有 49% 並列；連續分是百分位、0~100 連續）。
  直接把 70 沿用過來只是「數字剛好一樣」，不是證據。持股頁上那段
  「70 分門檻怎麼來的」引用的就是舊表——本檔就是要把它換成新分數自己的數字。

也順便回答「分數越高是不是真的越好」：對每個十分位算後續超額報酬，
看單調性，而不是只看前 10 名。

資料、取樣日、股票池與持有期報酬走共用引擎（services/backtest_engine）。第 5 步起預設是：
最新的證交所官方快照（含已下市公司）、全部歷史、每個交易日都取樣（等於所有相位一起算）、
股票池 pit、次日開盤成交、大盤日曆持有期（見 `add_research_args`）。重現第 5 步以前的結果：
    python3 trend_score_buckets.py --snapshot 20261022-1737 --years 3 --every 5 \
        --universe legacy --execution close --forward legacy
（舊的持有期報酬會把「持有期間下市」的股票事先剔除，所以官方快照不准配 --forward legacy。）
"""

import argparse
import json
import sys
from collections import defaultdict

import numpy as np

from services import trial_ledger as ledger
from services.price_snapshot import open_snapshot, add_cli_arg as add_snapshot_arg
from services.scoring import raw_factors, pct_rank_column, FACTOR_WEIGHTS
from services.backtest_stats import t_stat, t_newey_west, nonoverlap, significance
from services.backtest_engine import (
    ResearchData, MIN_HISTORY, min_len_for, add_research_args, check_research_args, engine_note, official_guard,
    survivorship_note,
)

FWD = [20, 40, 60]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--pool", type=int, default=0)      # 0 ＝全部上市
    ap.add_argument("--stocks", type=int, default=400)   # 每期可投資前 N 檔
    ap.add_argument("--every", type=int, default=1,
                    help="每幾個交易日一個進場點（預設 1：每天都進場，等於把所有相位一起算）")
    ap.add_argument("--years", type=float, default=None,
                    help="只看最近幾年（預設：快照裡的全部歷史；第 5 步以前是 3.0）")
    ap.add_argument("--min-turnover", type=float, default=1e7)
    add_research_args(ap)
    add_snapshot_arg(ap)
    args = ap.parse_args()
    check_research_args(ap, args)

    # 價格、上市清單、產業分類一律來自凍結的價格快照（services/price_snapshot），
    # 不再即時下載 —— 同一份快照重跑，結果逐位元相同。
    snap = open_snapshot(args.snapshot)
    bad = official_guard(snap, forward=args.forward)
    if bad:
        sys.exit("❌ " + bad)
    print(f"價格快照 {snap.id}（資料截止 {snap.asof.date()}）")
    codes = snap.pool(args.pool)
    period = "max" if (args.start or args.years is None) else "5y"
    data = ResearchData.load(snap, period=period, pool=args.pool,
                             min_len=min_len_for(args.universe, MIN_HISTORY + max(FWD)))
    enriched, common = data.enriched, data.common
    print(f"可用 {len(enriched)} 檔")

    dates = data.grid(args.years, args.every, fwd_max=max(FWD), phase=args.phase, start=args.start)
    if not dates:
        sys.exit("沒有任何取樣日（資料太短，或 --start 太晚）")
    print(f"取樣日 {len(dates)} 個（{common[dates[0]].date()} ~ "
          f"{common[len(common) - max(FWD) - 1].date()}）\n")

    BUCKETS = [(0, 10), (10, 20), (20, 30), (30, 40), (40, 50),
               (50, 60), (60, 70), (70, 80), (80, 90), (90, 101)]
    # obs[hold][bucket][date] = 當日該區間的平均超額；先日內平均再跨日統計，
    # 否則同一天幾百檔高度相關的觀測會被當成獨立樣本，t 值虛胖。
    obs = {h: defaultdict(dict) for h in FWD}
    absr = {h: defaultdict(dict) for h in FWD}

    for k, di in enumerate(dates):
        date = common[di]
        if k % 20 == 0:
            print(f"  {k}/{len(dates)}  {date.date()}", flush=True)
        # 可投資範圍由**當日**流動性決定（不是用今天的成交金額回頭挑池子）
        day = []
        for _to, code, pos in data.universe(date, args.stocks, args.min_turnover, mode=args.universe):
            sl = enriched[code].iloc[:pos + 1]
            close = float(sl["Close"].iloc[-1])
            # 舊做法（--forward legacy）：該股自己的第 h 列，未來不足 h 列就剔除（用到未來資訊）
            fwd = data.forward_returns({"stock_id": code, "_pos": pos, "_close": close}, di, FWD,
                                       execution=args.execution,
                                       calendar="own" if args.forward == "legacy" else "market")
            if fwd is None:
                continue
            day.append({"f": raw_factors(sl), "fwd": fwd})

        if len(day) < 50:
            continue
        ranks = {f: pct_rank_column([x["f"].get(f) for x in day])
                 for f in FACTOR_WEIGHTS}
        tw = sum(FACTOR_WEIGHTS.values())
        scores = [sum(ranks[f][i] * w for f, w in FACTOR_WEIGHTS.items()) / tw
                  for i in range(len(day))]
        bench = {h: float(np.mean([x["fwd"][h] for x in day])) for h in FWD}

        per = {h: defaultdict(list) for h in FWD}
        pera = {h: defaultdict(list) for h in FWD}
        for i, x in enumerate(day):
            b = next((bb for bb in BUCKETS if bb[0] <= scores[i] < bb[1]), None)
            if not b:
                continue
            for h in FWD:
                per[h][b].append(x["fwd"][h] - bench[h])
                pera[h][b].append(x["fwd"][h])
        for h in FWD:
            for b, xs in per[h].items():
                obs[h][b][date] = float(np.mean(xs))
            for b, xs in pera[h].items():
                absr[h][b][date] = float(np.mean(xs))

    print("\n" + "=" * 88)
    print("連續趨勢結構分：分數區間 → 後續表現（超額 = 減去當日全市場等權平均）")
    print("=" * 88)
    for h in FWD:
        lab = {20: "1個月", 40: "2個月", 60: "3個月"}[h]
        print(f"\n── 持有 {h} 交易日（約{lab}）" + "─" * 50)
        print(f"{'分數區間':>10} {'期數':>6} {'絕對報酬':>9} {'超額報酬':>9} {'t值':>7} "
              f"{'贏大盤期數比':>11}")
        for b in BUCKETS:
            series = list(obs[h][b].values())
            if len(series) < 20:
                continue
            a = list(absr[h][b].values())
            win = 100 * sum(1 for x in series if x > 0) / len(series)
            mark = "  ⬅ 買進線" if b[0] == 70 else ""
            print(f"{b[0]:>4}-{b[1] if b[1] <= 100 else 100:<5} {len(series):>6} "
                  f"{np.mean(a):>+8.2f}% {np.mean(series):>+8.2f}% "
                  f"{t_newey_west(series, h / args.every - 1):>7.2f} "
                  f"{win:>10.0f}%{mark}")
        # 單調性
        pts = [(b[0], float(np.mean(list(obs[h][b].values()))))
               for b in BUCKETS if len(obs[h][b]) >= 20]
        if len(pts) >= 5:
            xs = np.argsort(np.argsort([p[0] for p in pts]))
            ys = np.argsort(np.argsort([p[1] for p in pts]))
            print(f"  單調性 Spearman ρ = {float(np.corrcoef(xs, ys)[0, 1]):+.3f}")
        # 轉正門檻
        pos = [b[0] for b in BUCKETS
               if len(obs[h][b]) >= 20 and np.mean(list(obs[h][b].values())) > 0]
        if pos:
            print(f"  超額報酬轉正的最低區間：{min(pos)} 分以上")

    # 落地供 App 引用 —— UI 不該再寫死任何分桶數字（寫死的那份已經過期兩次了）
    out = {"periods": len(dates), "buckets": {},
           "data_snapshot": snap.describe(),
           "engine": engine_note(args),
           "start": args.start,
           # 方法與限制跟著檔案走，畫面才引用得到（見 ui.backtest_method_note）
           "every": args.every,
           "universe": {"pool": len(codes), "per_period_cap": args.stocks,
                        "selection": "每個取樣日各自用當日往前 20 日的平均成交金額排序取前 N 檔"},
           "caveats": {
               "t_stat": ("t 值為 Newey-West（Bartlett kernel，lag = 持有天數/換股間隔 − 1）。它在重疊視窗下仍會偏大，所以顯著與否用模擬校準的門檻（t_crit、p_value），不是 1.96；significant 就是這個判定。同時比好幾個策略時沒有校正多重檢定；`t_raw` 是未修正的舊算法，僅供對照"),
               "survivorship": survivorship_note(
                   snap, f"股票池取自價格快照建立日（{snap.built_date.date()}）仍在上市的公司，"
                         "期間內已下市者不在樣本中，數字偏樂觀", loaded=enriched),
           }}
    for h in FWD:
        rows = []
        for b in BUCKETS:
            series = list(obs[h][b].values())
            if len(series) < 20:
                continue
            tnw = t_newey_west(series, h / args.every - 1)
            sg = significance(tnw, len(series), h, args.every)   # 校準門檻，不是 1.96
            rows.append({
                "range": f"{b[0]}-{min(b[1], 100)}", "lo": b[0], "hi": min(b[1], 100),
                "excess": round(float(np.mean(series)), 2),
                "abs_return": round(float(np.mean(list(absr[h][b].values()))), 2),
                # 對外一律 Newey-West（重疊視窗）；t_raw 僅供對照
                "t": round(tnw, 2),
                "t_crit": sg["t_crit"], "p_value": sg["p_value"],
                "significant": sg["significant"],
                "t_raw": round(t_stat(series), 2),
                "nonoverlap": nonoverlap(series, h / args.every),
                "beat_rate": round(100 * sum(1 for x in series if x > 0) / len(series), 1),
                "periods": len(series),
            })
        pts = [(r["lo"], r["excess"]) for r in rows]
        rho = None
        if len(pts) >= 5:
            xs = np.argsort(np.argsort([q[0] for q in pts]))
            ys = np.argsort(np.argsort([q[1] for q in pts]))
            rho = round(float(np.corrcoef(xs, ys)[0, 1]), 3)
        first_pos = next((r["lo"] for r in rows if r["excess"] > 0), None)
        out["buckets"][str(h)] = {"rows": rows, "spearman": rho,
                                  "turns_positive_at": first_pos}
    with open("trend_score_thresholds.json", "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=2)
    print("\n已存出 trend_score_thresholds.json")
    ledger.record_quietly("trend_score_buckets.py", ledger.cells_trend_buckets(out),
                          config=ledger.config_of(args), argv=sys.argv[1:],
                          snapshot=snap.describe(), outputs=["trend_score_thresholds.json"])


if __name__ == "__main__":
    main()
