"""
分數門檻分析 —— 「幾分以上才值得買？幾分以下別碰？」

前面的回測都是「排名取前N名」，但實務上你看到的是一個**分數**。本分析改為
依分數分桶（不是排名），回答：
  · 某個分數區間的歷史勝率與報酬是多少
  · 分數低到哪裡開始，超額報酬轉負 → 建議別買
  · 同一個模型，持有多久勝率最高

用法:
    python3 score_threshold_analysis.py [--every N] [--years N]
    python3 score_threshold_analysis.py --start 2005-01-03 --every 1 [--stocks N]

資料、換股日與持有期報酬走共用引擎（services/backtest_engine）。第 5 步起預設是新設定：
股票池 pit（當日未還原成交金額前 --stocks 檔、同樣 2000 萬門檻、排除停牌、過期與已下市的資料）、
次日開盤成交、大盤日曆持有期，快照預設用最新的證交所官方快照。重現第 5 步以前的結果：
    python3 score_threshold_analysis.py --snapshot 20261022-1737 --universe legacy --execution close --forward legacy
舊的股票池（--universe legacy）是每個換股日納入**所有**近 20 日「還原收盤 × 量」平均 ≥ 2000 萬的股票
（不設檔數上限，停牌的也照算）。
"""

import argparse
import statistics as stat
import sys


sys.path.insert(0, ".")

from services import trial_ledger as ledger
from services.technical import (
    calculate_technical_score, calculate_horizon_scores, analyze_volume_price,
)
from services.potential import calculate_potential_score
from services.price_snapshot import open_snapshot, add_cli_arg as add_snapshot_arg
from services.backtest_engine import (
    ResearchData, MIN_HISTORY, min_len_for, add_research_args, check_research_args, engine_note, official_guard,
)

FWD = (5, 20, 60)
HZ_NAME = {5: "1週", 20: "1個月", 60: "3個月"}
ROUND_TRIP_COST = 0.585
MIN_TURNOVER = 2e7          # 近 20 日平均成交金額門檻（兩種股票池都用）

# 分數桶邊界（左閉右開）
BUCKETS = [(0, 35), (35, 45), (45, 50), (50, 55), (55, 60),
           (60, 65), (65, 70), (70, 75), (75, 80), (80, 101)]

# 要分析的分數類型： key → (取值函式, 說明)
SCORE_TYPES = {
    "長線+量能確認": (lambda s: s["h_long"] if s["vol_adj"] >= 0 else None,
                  "長線結構分（僅取量價未轉弱者）"),
    "長線結構分": (lambda s: s["h_long"], "四週期中的長線分"),
    "中線分": (lambda s: s["h_medium"], "四週期中的中線分"),
    "短線分": (lambda s: s["h_short"], "四週期中的短線分"),
    "極短線分": (lambda s: s["h_ultra"], "四週期中的極短線分"),
    "綜合技術分": (lambda s: s["tech"], "calculate_technical_score"),
    "潛力分": (lambda s: s["pot"], "低基期為主（話題/前瞻中性）"),
    "低基期分": (lambda s: s["low_base"], "純粹『還沒漲』的程度"),
}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--stocks", type=int, default=450,
                    help="--universe pit 時每期取當日成交金額前 N 檔（舊設定不設上限）")
    ap.add_argument("--pool", type=int, default=0)      # 0 ＝全部上市
    ap.add_argument("--every", type=int, default=5)
    ap.add_argument("--years", type=float, default=5.0)
    add_research_args(ap)
    add_snapshot_arg(ap)
    args = ap.parse_args()
    check_research_args(ap, args)

    print("① 讀取價格快照…")
    # 價格、上市清單、產業分類一律來自凍結的價格快照（services/price_snapshot），
    # 不再即時下載 —— 同一份快照重跑，結果逐位元相同。
    snap = open_snapshot(args.snapshot)
    bad = official_guard(snap, forward=args.forward)
    if bad:
        sys.exit("❌ " + bad)
    print(f"價格快照 {snap.id}（資料截止 {snap.asof.date()}）")
    print("② 計算指標…")
    data = ResearchData.load(snap, period="max" if args.start else "5y", pool=args.pool,
                             min_len=min_len_for(args.universe, MIN_HISTORY + max(FWD)))
    enriched, common = data.enriched, data.common
    print(f"   {len(enriched)} 檔可用")

    rebal = data.grid(args.years, args.every, fwd_max=max(FWD), phase=args.phase, start=args.start)
    if not rebal:
        sys.exit("沒有任何換股日（資料太短，或 --start 太晚）")
    print(f"③ 換股日 {len(rebal)} 個（{common[rebal[0]].date()} ~ "
          f"{common[len(common) - max(FWD) - 1].date()}）\n")

    # obs[score_type][bucket_idx][horizon] = list of (ret, excess)
    obs = {k: {i: {h: [] for h in FWD} for i in range(len(BUCKETS))}
           for k in SCORE_TYPES}

    for n, i in enumerate(rebal, 1):
        date = common[i]
        day = []
        if args.universe == "pit":
            members = [(code, pos) for _to, code, pos in
                       data.universe(date, args.stocks, MIN_TURNOVER, mode="pit")]
        else:
            members = [(code, None) for code in enriched]
        for code, pos in members:
            d = enriched[code]
            try:
                if pos is None:
                    # 舊做法：近 20 日（還原收盤 × 量）平均 ≥ 2000 萬就算，不設上限、不看是否停牌。
                    # 已經下市的不算（官方快照才有下市日）：否則它最後 20 根一直留著，每天都以 0% 報酬入選
                    if data.gone_on(code, date):
                        continue
                    sl = d.loc[:date]
                    if len(sl) < MIN_HISTORY:
                        continue
                    if float((sl["Close"] * sl["Volume"]).tail(20).mean()) < MIN_TURNOVER:
                        continue
                    pos = d.index.get_indexer([date], method="ffill")[0]
                else:
                    sl = d.iloc[:pos + 1]
                base = float(sl["Close"].iloc[-1])
                if base <= 0:
                    continue
                # 舊做法（--forward legacy）：該股自己的第 h 列，未來不足 h 列就剔除（用到未來資訊）
                fwd = data.forward_returns({"stock_id": code, "_pos": pos, "_close": base}, i, FWD,
                                           execution=args.execution,
                                           calendar="own" if args.forward == "legacy" else "market")
                if fwd is None:
                    continue
                hz = calculate_horizon_scores(sl)
                tech, _ = calculate_technical_score(sl)
                vol = analyze_volume_price(sl)
                pot = calculate_potential_score(
                    sl, {}, {}, 50, {"positive": [], "negative": []}, None)
                day.append({
                    "h_long": hz["long"]["score"], "h_medium": hz["medium"]["score"],
                    "h_short": hz["short"]["score"], "h_ultra": hz["ultra_short"]["score"],
                    "tech": tech, "pot": pot["total"], "low_base": pot["low_base"],
                    "vol_adj": vol.get("score_adj", 0), "fwd": fwd,
                })
            except Exception:
                continue

        if len(day) < 30:
            continue
        bench = {h: stat.mean(x["fwd"][h] for x in day) for h in FWD}
        for st_name, (getter, _) in SCORE_TYPES.items():
            for x in day:
                sc = getter(x)
                if sc is None:
                    continue
                for bi, (lo, hi) in enumerate(BUCKETS):
                    if lo <= sc < hi:
                        for h in FWD:
                            obs[st_name][bi][h].append(
                                (x["fwd"][h], x["fwd"][h] - bench[h]))
                        break
        if n % 20 == 0 or n == len(rebal):
            print(f"   進度 {n}/{len(rebal)}")

    # ── 報表 ──────────────────────────────────────────────────────────────────
    print("\n" + "=" * 100)
    print("■ 各分數區間的歷史表現（勝率＝該區間個股上漲比率；超額＝報酬 − 當日全體平均）")
    print("=" * 100)

    summary = {}
    for st_name, (_, desc) in SCORE_TYPES.items():
        print(f"\n【{st_name}】{desc}")
        print(f"{'分數區間':<12}{'樣本':>8}" +
              "".join(f"{HZ_NAME[h] + '勝率':>10}{HZ_NAME[h] + '超額':>10}" for h in FWD))
        rows = []
        for bi, (lo, hi) in enumerate(BUCKETS):
            cells, n_any = [], 0
            rec = {"range": f"{lo}-{hi if hi <= 100 else 100}"}
            for h in FWD:
                ob = obs[st_name][bi][h]
                if len(ob) < 50:
                    cells.append(("—", "—"))
                    continue
                n_any = len(ob)
                wr = sum(1 for r, _ in ob if r > 0) / len(ob) * 100
                ex = stat.mean(e for _, e in ob)
                cells.append((f"{wr:.1f}%", f"{ex:+.2f}%"))
                rec[h] = {"win_rate": round(wr, 1), "excess": round(ex, 2),
                          "n": len(ob)}
            if n_any:
                line = f"{rec['range']:<12}{n_any:>8}"
                for wr, ex in cells:
                    line += f"{wr:>10}{ex:>10}"
                print(line)
                rows.append(rec)
        summary[st_name] = rows

        # 建議門檻：超額報酬（1個月）由負轉正的分數
        cut = None
        for rec in rows:
            d = rec.get(20)
            if d and d["excess"] > 0:
                cut = rec["range"].split("-")[0]
                break
        neg = [rec["range"] for rec in rows
               if rec.get(20) and rec[20]["excess"] < 0]
        if cut:
            print(f"  → 1個月超額轉正的門檻約在 **{cut} 分**；"
                  f"以下區間為負：{'、'.join(neg) if neg else '無'}")
        else:
            print("  → 各區間 1個月超額報酬皆非正，無明確可買門檻")

    # 哪個持有期勝率最高
    print("\n" + "=" * 100)
    print("■ 「長線+量能確認」各持有期比較（取高分區間 70 分以上）")
    print("=" * 100)
    print(f"{'持有期':<10}{'樣本':>8}{'勝率':>10}{'平均報酬':>12}{'扣成本後':>12}{'超額報酬':>12}")
    for h in FWD:
        pool = []
        for bi, (lo, hi) in enumerate(BUCKETS):
            if lo >= 70:
                pool.extend(obs["長線+量能確認"][bi][h])
        if len(pool) < 50:
            continue
        wr = sum(1 for r, _ in pool if r > 0) / len(pool) * 100
        mr = stat.mean(r for r, _ in pool)
        ex = stat.mean(e for _, e in pool)
        print(f"{HZ_NAME[h]:<10}{len(pool):>8}{wr:>9.1f}%{mr:>11.2f}%"
              f"{mr - ROUND_TRIP_COST:>11.2f}%{ex:>11.2f}%")

    import json
    payload = {"data_snapshot": snap.describe(),
               "engine": engine_note(args),
               "start": args.start,
               "buckets": [f"{lo}-{hi}" for lo, hi in BUCKETS],
               "periods": len(rebal), "scores": summary}
    with open("score_thresholds.json", "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    print("\n已存出 score_thresholds.json")
    ledger.record_quietly("score_threshold_analysis.py",
                          ledger.cells_score_thresholds(payload, every=args.every),
                          config=ledger.config_of(args), argv=sys.argv[1:],
                          snapshot=snap.describe(), outputs=["score_thresholds.json"])


if __name__ == "__main__":
    main()
