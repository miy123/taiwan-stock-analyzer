"""
滾動持倉模擬 —— 回答「照這個策略實際操作，賺不賺得到錢」。

## 為什麼非做不可

本專案**所有**回測量的都是同一件事：「在第 t 天買進前 10 名，持有 h 天，
超額報酬多少」。那回答的是「訊號有沒有預測力」，**不是「實際操作會賺多少」**。
兩者差在三個地方：

1. **成本被當成固定一次 0.585%**。實際上每次換股只有「換掉的那幾檔」要付錢，
   但如果你每 5 天換一次，一季就付了 12 次——原本 +5.4% 的季超額會被吃光。
   換股頻率是**使用者每天都要做的決定**，而專案從來沒量過它。
2. **重疊的進場點不能相加**。139 個進場點各自持有 60 天，彼此重疊 12 層，
   那是統計樣本，不是一條可以實現的報酬曲線。
3. **最大回檔完全沒量過**。一個年化 +15% 但中途 -40% 的策略，多數人抱不住。

## 做法

一次把最細的網格算好，粗網格直接取子集——所以測 5 種換股頻率只付一次計算成本。
第 6 步起預設**每個交易日都評分**（`--grid 1`）：每 5／10／20／40／60 個交易日換股的模擬
就各有 5／10／20／40／60 條起始位移不同的路徑，等於把所有相位一起算；只跑一條路徑的話，
換股起始日錯開一兩天，每 5 日換股的年化超額就能差十個百分點以上（第 3 步量過）。
成本只對**真正換掉的部位**收取：賣出 0.1425%+0.3%（證交稅）、買進 0.1425%，
換掉比例 f 就付 f × 0.585%（`--reweight drift` 時改成依權重調整量收費，
留著的股票被調回等權的那部分也要付）。

基準：同一批可投資股票的等權組合，**不收成本**（對策略不利，是刻意的——寧可低估自己）。
第 6 步起每條模擬路徑各配一條基準，**跟那條路徑同一批換股日**、持有期間權重一樣漂移
（`--bench path`）：每 60 日換股的策略就跟每 60 日重設一次等權的基準比。舊做法（`--bench grid`）
是一條每個網格點都重設等權的基準給所有路徑共用 —— 每天評分時那等於每天重設，
跟每 60 日才換股的策略比的是兩種不同的換股節奏。

資料、股票池、成交價與模擬都在 services/backtest_engine。第 6 步起命令列預設是新設定
（最新的官方快照、全部歷史、股票池 pit、次日開盤成交、缺價用自己的價格、權重漂移、逐日記淨值）。
重現第 6 步以前的結果（Yahoo 快照、近 5 年、每 5 日評分、只跑相位 0、共用一條基準）：
    python3 portfolio_sim.py --snapshot 20261022-1737 --years 5 --grid 5 --bench grid \
        --universe legacy --execution close --missing drop --reweight free --mark grid
"""

import argparse
import json
import os
import sys

import numpy as np

from services import trial_ledger as ledger
from services.price_snapshot import open_snapshot, add_cli_arg as add_snapshot_arg
from services.strategies import STRATEGIES
from services.scoring import BUY_BAR
# 資料、網格評分、基準與持倉模擬一律走共用引擎（與 strategy_comparison 同一套）
from services.backtest_engine import (
    ResearchData, score_grid, benchmark as engine_benchmark, simulate as engine_simulate,
    grid_prices, max_drawdown, REALISTIC, EXECUTIONS, UNIVERSES, MISSINGS, REWEIGHTS, MARKS, SIZINGS,
    min_len_for, official_guard, survivorship_free, add_eps_arg, eps_note, ledger_drop,
    SELL_COST, BUY_COST, ROUND_TRIP_COST,
)

MIN_HISTORY = 260
ROUND_TRIP = ROUND_TRIP_COST      # 0.585%：賣出 0.4425%（含證交稅）＋買進 0.1425%
INTERVALS = (5, 10, 20, 40, 60)   # 換股頻率（交易日）；出場規則固定每 EXIT_EVERY 個交易日評估
EXIT_EVERY = 10
BENCHES = ("path", "grid")


_max_drawdown = max_drawdown      # 最大回檔（%），算法在 services/backtest_engine


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--pool", type=int, default=0)
    ap.add_argument("--stocks", type=int, default=400)
    ap.add_argument("--years", type=float, default=None,
                    help="只看最近幾年（預設：快照裡的全部歷史；第 6 步以前是 5）")
    ap.add_argument("--start", default=None,
                    help="第一個網格點不早於這一天（YYYY-MM-DD）；有給就讀完整歷史、不看 --years")
    ap.add_argument("--topn", type=int, default=10)
    ap.add_argument("--grid", type=int, default=1,
                    help="評分網格（交易日）。預設 1＝每個交易日都評分，換股頻率的每一條起始位移都跑到；"
                         "第 6 步以前是 5。換股頻率（5／10／20／40／60 日）與出場規則的評估間隔（10 日）"
                         "都要是它的倍數，所以只能 1 或 5")
    ap.add_argument("--strategy", default="trend")
    ap.add_argument("--min-turnover", type=float, default=1e7)
    # 引擎選項（services/backtest_engine）。第 6 步起預設是**新設定**；舊設定用旗標重現（見模組說明）
    ap.add_argument("--universe", choices=UNIVERSES, default=REALISTIC["universe"],
                    help="股票池：pit＝未還原收盤、當天滿 260 列就算、排除停牌與已下市（預設）；"
                         "legacy＝還原收盤 × 20 日均量排名、每檔要 320 列以上（舊；用到未來）")
    ap.add_argument("--execution", choices=EXECUTIONS, default=REALISTIC["execution"],
                    help="成交時點：next_open＝次日開盤（預設）、next_close＝次日收盤、close＝網格日收盤（舊）"
                         "（次日成交遇到停牌就這次不交易；已下市的以最後收盤出清）")
    ap.add_argument("--missing", choices=MISSINGS, default=REALISTIC["missing"],
                    help="持股的價格：own＝用該股自己的價格（預設）；drop＝只用下一期仍在股票池的收盤，"
                         "跌出池子那段報酬丟掉（舊，等於用期末的成員資格篩選報酬）")
    ap.add_argument("--reweight", choices=REWEIGHTS, default=REALISTIC["reweight"],
                    help="權重：drift＝持有期間漂移、換股時依權重調整量收成本（預設）；"
                         "free＝每個網格點免費重設成等權（舊）")
    ap.add_argument("--mark", choices=MARKS, default=REALISTIC["mark"],
                    help="淨值取樣：daily＝逐日按市值（預設）；grid＝只在網格點（舊，回檔會被低估）")
    ap.add_argument("--bench", choices=BENCHES, default="path",
                    help="基準：path＝每條路徑各配一條同一批換股日、期間權重漂移的等權基準（預設；"
                         "要配 --missing own、--reweight drift）；grid＝所有路徑共用一條每個網格點"
                         "都重設等權的基準（舊；--grid 1 時等於每天重設）")
    ap.add_argument("--sizing", choices=SIZINGS, default="equal",
                    help="持股比例：equal＝等權（預設）；invvol＝依訊號日以前 60 日的波動取倒數（波動大的少買）。"
                         "要配 --reweight drift。基準仍是同池等權。invvol 的結果寫到 portfolio_sim_invvol.json，"
                         "不蓋掉畫面讀的 portfolio_sim.json")
    ap.add_argument("--phase", type=int, default=0,
                    help="網格起始日相位（0 ~ grid−1）。--grid 1 時沒有意義（所有相位都在裡面）")
    add_eps_arg(ap)
    add_snapshot_arg(ap)
    args = ap.parse_args()
    if args.missing == "drop" and (args.execution != "close" or args.reweight != "free"
                                   or args.mark != "grid"):
        ap.error("--missing drop（舊做法）只能配 --execution close、--reweight free、--mark grid："
                 "其他組合會用不同的規則處理同一筆缺價。要換設定請先加 --missing own")
    if not 0 <= args.phase < args.grid:
        ap.error(f"--phase 要在 0 ~ {args.grid - 1}（--grid {args.grid}）")
    if args.sizing != "equal" and args.reweight != "drift":
        ap.error("--sizing invvol 要配 --reweight drift（free 每個網格點都免費重設成等權）")
    if args.bench == "path" and (args.missing != "own" or args.reweight != "drift"):
        ap.error("--bench path（基準跟路徑同日換股、期間權重漂移）要配 --missing own 與 --reweight drift；"
                 "權重每個網格點免費重設（free）的模擬請配 --bench grid")
    bad_iv = [d for d in INTERVALS + (EXIT_EVERY,) if d % args.grid]
    if bad_iv:
        ok = [g for g in range(1, min(INTERVALS) + 1)
              if not any(d % g for d in INTERVALS + (EXIT_EVERY,))]
        ap.error(f"--grid {args.grid} 不能整除換股頻率／出場評估間隔 {bad_iv}"
                 f"（可用 {'、'.join(map(str, ok))}）")

    sdef = next(s for s in STRATEGIES if s["key"] == args.strategy)
    span = (f"{args.start} 起" if args.start else "全部歷史" if args.years is None else f"近 {args.years} 年")
    print(f"策略：{sdef['label']}　選前 {args.topn} 名　{span}\n")

    # 價格、上市清單、產業分類一律來自凍結的價格快照（services/price_snapshot），
    # 不再即時下載 —— 同一份快照重跑，結果逐位元相同。
    snap = open_snapshot(args.snapshot)
    bad = official_guard(snap, missing=args.missing)
    if bad:
        sys.exit("❌ " + bad)
    print(f"價格快照 {snap.id}（資料截止 {snap.asof.date()}）")
    # 5 年以內照舊只讀 5 年（逐位元重現舊結果）；更長的期間要讀全部歷史，否則 --years 8 其實只有 3.9 年
    period = "5y" if (args.years is not None and args.years <= 5 and not args.start) else "max"
    data = ResearchData.load(snap, period=period, pool=args.pool,
                             min_len=min_len_for(args.universe, MIN_HISTORY + 60),
                             eps_mode=args.eps_timeline)
    print(f"可用 {len(data.enriched)} 檔")
    common = data.common
    grid = data.grid(args.years, args.grid, fwd_max=0, phase=args.phase, start=args.start)
    if len(grid) < 3:
        sys.exit("沒有足夠的網格點（資料太短，或 --start 太晚）")
    print(f"網格 {len(grid)} 點（{common[grid[0]].date()} ~ {common[grid[-1]].date()}）"
          f"　股票池 {args.universe}／成交 {args.execution}／缺價 {args.missing}／權重 {args.reweight}"
          f"／回檔 {args.mark}／基準 {args.bench}／相位 {args.phase}"
          + ("（每天評分：所有相位一起算）" if args.grid == 1 else "") + "\n")

    # ── 一次算好每個網格點的股票池、選中名單、完整排序與分數 ──────────────
    ctx = {"buy_bar": 58, "horizon_key": None, "trend_bar": 50}
    # 趨勢分只需要價格；其他策略要潛力分（族群、低基期）、本益比、漲停 —— 不算的話它們
    # 一檔都選不到，整條淨值就是空倉（曾經就這樣靜靜輸出「超額」= −基準年化報酬，
    # 預設 3.9 年是 −31.5%）。
    # 趨勢分維持不算：算潛力分失敗的股票會被剔除，股票池就跟舊結果不同了。
    rows_kw = {} if args.strategy == "trend" else dict(potential=True, pe=True, limitup=True)
    book = score_grid(data, grid, sdef, ctx, topn=args.topn, stocks=args.stocks,
                      min_turnover=args.min_turnover, rows_kw=rows_kw, universe=args.universe,
                      progress=lambda k, n, d: print(f"  評分 {k}/{n}  {d.date()}", flush=True))
    if not any(b and b["picks"] for b in book):
        sys.exit(f"❌ 策略 {args.strategy} 在每個網格點都選不到股票，模擬沒有意義（沒有寫出結果）")

    years = (common[grid[-1]] - common[grid[0]]).days / 365.25
    sim_kw = dict(execution=args.execution, missing=args.missing,
                  reweight=args.reweight, mark=args.mark)
    # 所有路徑（策略與基準）共用同一份網格價格快取：每天評分時有上百條路徑，不共用要重查幾億次價
    prices = grid_prices(data, grid, book, args.execution, args.missing)
    bench_memo, paths_memo = {}, {}

    def _bench(step, offset):
        """
        這條路徑的基準 → (期末淨值, 最大回檔)。--bench path：跟路徑同一批換股日、期間權重漂移；
        --bench grid：共用一條每個網格點都重設等權的基準（舊）。
        """
        key = (step, offset) if args.bench == "path" else (1, 0)
        if key not in bench_memo:
            b = engine_benchmark(data, grid, book, execution=args.execution, missing=args.missing,
                                 mark=args.mark, step=key[0], offset=key[1], prices=prices)
            bench_memo[key] = (b["eq"], _max_drawdown(b["curve_daily"]))
        return bench_memo[key]

    def _years(offset):
        """
        路徑的年數。--bench path 從這條路徑第一次換股算起（之前是現金，基準也是）；
        --bench grid 一律用整段網格（舊）。
        """
        if args.bench == "grid":
            return years
        return (common[grid[-1]] - common[grid[offset]]).days / 365.25

    def _ann(eq, step, offset):
        """
        年化超額（對這條路徑的基準）。⚠️ 不滿一年不要年化 —— 0.5 年的 1/years 次方會把雜訊放大成
        −100% 這種長多部位不可能出現的數字（實測短視窗印出過 −127%）。
        """
        yrs = _years(offset)
        if yrs < 1.0:
            return None
        return ((eq ** (1 / yrs)) - (_bench(step, offset)[0] ** (1 / yrs))) * 100

    def _simulate(step, offset=0, exit_mode="rank", hold_days=None, buf_mult=2):
        """
        跑一條淨值曲線 —— 算法在 `backtest_engine.simulate`（含 `time` 出場「到期真的賣、
        當期不補回同一檔」的修正、開倉只付買進成本、右設限的未平倉統計）。
        """
        return engine_simulate(data, grid, book, step=step, offset=offset,
                               exit_mode=exit_mode, hold_days=hold_days, buf_mult=buf_mult,
                               topn=args.topn, grid_days=args.grid, buy_bar=BUY_BAR,
                               prices=prices, sizing=args.sizing, **sim_kw)

    def _med_days(lives):
        return float(np.median(lives)) if lives else None

    def _paths(step, **kw):
        """
        每一條起始位移跑一次 → [(位移, 結果)]。位移要落在最後一個能換股的網格點以前，
        而且那條路徑至少換過一次股 —— 視窗比換股間隔還短時，後面那幾條從頭到尾都是現金，
        不能算成一條「超額 = −基準」的路徑。
        """
        key = (step,) + tuple(sorted(kw.items()))
        if key not in paths_memo:
            runs = [(off, _simulate(step, off, **kw)) for off in range(min(step, len(grid) - 1))]
            paths_memo[key] = [(off, r) for off, r in runs
                               if len(r["curve"]) >= 3 and r["rebalances"] > 0]
        return paths_memo[key]

    # ── 換股頻率 ──────────────────────────────────────────────────────────
    print("\n" + "=" * 112)
    print("實際操作模擬：成本只對換掉的部位收取" + ("（含調回等權的部分）" if args.reweight == "drift" else "")
          + "，基準為同池等權（不收成本）"
          + ("、與每條路徑同一批換股日" if args.bench == "path" else ""))
    print("=" * 112)
    print(f"{'換股頻率':<13}{'換手':>6}{'成本':>7}{'策略報酬(中位)':>15}"
          f"{'年化超額 中位':>14}{'[所有起始位移]':>22}{'最大回檔':>9}{'基準報酬':>9}{'基準回檔':>9}")
    out, short = {}, []
    for days_ in INTERVALS:
        step = days_ // args.grid
        runs = _paths(step)
        if not runs:
            continue
        anns = [a for a in (_ann(r["eq"], step, off) for off, r in runs) if a is not None]
        tots = [(r["eq"] - 1) * 100 for _, r in runs]
        mdds = [_max_drawdown(r["curve_daily"]) for _, r in runs]
        btots = [(_bench(step, off)[0] - 1) * 100 for off, _ in runs]
        bmdds = [_bench(step, off)[1] for off, _ in runs]
        runs = [r for _, r in runs]
        label = f"每 {days_} 交易日"
        if anns and len(anns) < len(runs):
            short.append((label, len(anns), len(runs)))
        ann_txt = (f"{np.median(anns):>13.1f}%"
                   f"{'[' + f'{min(anns):+.1f} ~ {max(anns):+.1f}' + ']':>22}"
                   if anns else f"{'不滿一年不年化':>35}")
        print(f"{label:<13}{np.mean([r['turnover'] for r in runs]) * 100:>5.0f}%"
              f"{np.mean([r['cost'] for r in runs]) * 100:>6.1f}%"
              f"{np.median(tots):>14.1f}%" + ann_txt + f"{np.median(mdds):>8.1f}%"
              f"{np.median(btots):>8.1f}%{np.median(bmdds):>8.1f}%")
        out[days_] = {
            "offsets": len(runs),
            # 年化超額只統計滿一年的路徑（視窗只比一年長一點時，起始位移晚的那幾條不到一年）
            "annualized_paths": len(anns),
            "avg_turnover": round(float(np.mean([r["turnover"] for r in runs])), 3),
            "avg_cost_pct": round(float(np.mean([r["cost"] for r in runs])) * 100, 2),
            "total_median_pct": round(float(np.median(tots)), 2),
            "excess_annual_median_pct": round(float(np.median(anns)), 2) if anns else None,
            "excess_annual_min_pct": round(float(min(anns)), 2) if anns else None,
            "excess_annual_max_pct": round(float(max(anns)), 2) if anns else None,
            "max_drawdown_median_pct": round(float(np.median(mdds)), 2),
            "bench_total_median_pct": round(float(np.median(btots)), 2),
            "bench_max_drawdown_median_pct": round(float(np.median(bmdds)), 2),
        }
    # 出場規則那張表（每 EXIT_EVERY 日評估）對照的基準：--bench path 是那一組路徑的基準中位數
    EXIT_STEP = EXIT_EVERY // args.grid
    exit_offsets = [off for off, _ in _paths(EXIT_STEP)] or [0]
    exit_bench = [_bench(EXIT_STEP, off) for off in exit_offsets]
    bench_eq = float(np.median([b[0] for b in exit_bench]))
    bench_mdd = float(np.median([b[1] for b in exit_bench]))
    if args.bench == "grid":
        print(f"\n  基準（同池等權、不收成本、每個網格點重設等權）：總報酬 {(bench_eq - 1) * 100:+.1f}%　"
              f"最大回檔 {bench_mdd:.1f}%")
    else:
        print(f"\n  基準（同池等權、不收成本）：每條路徑各一條，跟路徑同一批換股日、期間權重漂移；"
              f"上表右兩欄是各頻率的中位數")

    # ── 出場規則 ──────────────────────────────────────────────────────────
    print("\n" + "=" * 100)
    print(f"出場規則比較（每 {EXIT_EVERY} 交易日重新評估、"
          f"買進一律取前 {args.topn} 名、所有起始位移都跑）")
    print("=" * 100)
    print(f"{'出場規則':<26}{'換手':>6}{'成本':>7}{'年化超額':>10}"
          f"{'[範圍]':>20}{'最大回檔':>9}{'中位持有':>9}{'未平倉':>7}")
    exits = [("rank   掉出前 N 名就賣", "rank", None),
             ("buffer 掉出前 2N 名才賣", "buffer", None),
             ("bar    跌破買進線才賣", "bar", None),
             ("time   持滿 20 日就賣", "time", 20),
             ("time   持滿 60 日就賣", "time", 60)]
    exit_out = {}
    for label, mode, hd in exits:
        runs = _paths(EXIT_STEP, exit_mode=mode, hold_days=hd)
        if not runs:
            continue
        anns = [a for a in (_ann(r["eq"], EXIT_STEP, off) for off, r in runs) if a is not None]
        runs = [r for _, r in runs]
        if anns and len(anns) < len(runs):
            short.append(("出場 " + " ".join(label.split()), len(anns), len(runs)))
        mdds = [_max_drawdown(r["curve_daily"]) for r in runs]
        lives = [x for r in runs for x in r["lives"]]
        med = _med_days(lives)
        rng = (f"[{min(anns):+.1f} ~ {max(anns):+.1f}]" if anns else "—")
        # 不滿一年時 anns 是空的，印「—」而不是 nan%
        ann_txt = (f"{np.median(anns):>9.1f}%" if anns else f"{'—':>10}")
        print(f"{label:<26}{np.mean([r['turnover'] for r in runs]) * 100:>5.0f}%"
              f"{np.mean([r['cost'] for r in runs]) * 100:>6.1f}%"
              + ann_txt + f"{rng:>20}"
              f"{np.median(mdds):>8.1f}%"
              f"{(f'{med:.0f}日' if med is not None else '—'):>9}"
              f"{int(np.mean([r['open_at_end'] for r in runs])):>6}檔")
        exit_out[mode + (str(hd) if hd else "")] = {
            "label": label,
            "paths": len(runs),
            "annualized_paths": len(anns),
            "avg_turnover": round(float(np.mean([r["turnover"] for r in runs])), 3),
            "cost_pct": round(float(np.mean([r["cost"] for r in runs])) * 100, 2),
            "excess_annual_pct": round(float(np.median(anns)), 2) if anns else None,
            "excess_annual_min_pct": round(float(min(anns)), 2) if anns else None,
            "excess_annual_max_pct": round(float(max(anns)), 2) if anns else None,
            "max_drawdown_pct": round(float(np.median(mdds)), 2),
            # ⚠️ None 而不是 NaN：`float("nan")` 會被 json.dump 寫成裸 NaN，
            #    那不是合法 JSON（Python 讀得回來，但 node 的 JSON.parse 會炸），
            #    而且畫面會印出「中位持有 nan 日」。
            "median_holding_days": round(med, 1) if med is not None else None,
            "closed_positions": len(lives),
            "open_at_end": int(np.mean([r["open_at_end"] for r in runs])),
        }
    print("\n  ⚠️ `rank` 這一列與上表「每 "
          f"{EXIT_EVERY} 交易日」是同一組模擬（只持有當期前 N 名"
          "＝每期換股一次），列在這裡是當作其他出場規則的對照基準，不是第五個策略。")
    print("  ⚠️ 中位持有天數只統計**已平倉**的部位；仍開著的那幾檔必然活最久，"
          "所以這個數字是偏低的（右設限）。")

    print("\n讀表說明：")
    if args.reweight == "drift":
        print("  · 換手 = 每次換股時賣出與買進的權重（買賣兩邊取平均），包含把留著的股票調回等權")
    else:
        print("  · 換手 = 每次換股時，前 N 名裡有多少比例換掉（買賣兩邊取平均）")
    print(f"  · 成本 = 賣出比例 × {SELL_COST}%（含證交稅）＋ 買進比例 × {BUY_COST}%。"
          "開倉那一次只付買進成本")
    if args.bench == "path":
        print("  · 基準 = 同一批可投資股票等權，**跟每條路徑同一批換股日**、期間權重漂移，"
              "但**不收成本**（刻意對策略不利）")
    else:
        print("  · 基準 = 同一批可投資股票等權，每個網格點重設等權，**不收成本**（刻意對策略不利）")
    if args.mark == "daily":
        print("  · 最大回檔**逐日**按市值計算")
    else:
        print("  · 最大回檔在**每個網格點**按市值計算，不是只在換股日取樣（網格點之間的低點看不到）")
    print("  · ⚠️ 每個頻率與每個出場規則都把**所有起始位移**跑過。")
    print("       看範圍再看中位數——如果範圍互相重疊，代表那個差異是雜訊。")
    if years < 1.0:
        print(f"  · ⚠️ 本次只有 {years:.2f} 年，**不年化**（不滿一年年化會把雜訊"
              "放大成長多部位不可能出現的數字）")
    elif args.bench == "path":
        print("  · 年化從每條路徑第一次換股那天算起（之前是現金，基準也是）")
    for label, n_ann, n in short:
        print(f"  · ⚠️ {label}：{n} 條路徑只有 {n_ann} 條滿一年，年化超額的中位數與範圍只統計這 {n_ann} 條")
    payload = {
        "data_snapshot": snap.describe(),
        "engine": {"universe": args.universe, "execution": args.execution,
                   "missing": args.missing, "reweight": args.reweight, "mark": args.mark,
                   "phase": args.phase, "bench": args.bench, "sizing": args.sizing},
        "survivorship_free": survivorship_free(snap, data.enriched),
        # 只有算了本益比（趨勢分以外的策略）而且用的是 EPS 時間軸（非官方快照）才寫
        **(eps_note(data) if rows_kw.get("pe") else {}),
        "strategy": args.strategy, "topn": args.topn,
        "years": round(years, 2), "grid": args.grid, "start": args.start,
        "date_range": [str(common[grid[0]].date()), str(common[grid[-1]].date())],
        "phases_pooled": args.grid == 1,
        "exit_every": EXIT_EVERY,
        # 基準一起存檔：畫面要講「策略回檔 X% 而基準只有 Y%」時才有得讀，
        # 不必在 UI 字串裡寫死（那是本專案犯過三次的錯）。--bench path 時是出場規則那組路徑
        # （每 EXIT_EVERY 日換股）的基準中位數；各頻率自己的基準在 by_interval 裡。
        "benchmark": {"total_pct": round((bench_eq - 1) * 100, 2),
                      "max_drawdown_pct": round(bench_mdd, 2),
                      "rebalance_every": EXIT_EVERY if args.bench == "path" else args.grid},
        "by_interval": out, "by_exit_rule": exit_out,
    }
    # ⚠️ 用 __file__ 錨定，不要用 CWD：讀取端（services/evidence.load_portfolio_sim）
    #    是用 __file__ 定位的，從別的目錄執行會寫到別處，而畫面照樣顯示舊數字。
    # 波動調整（第 9 步的研究選項）另存一個檔，畫面讀的 portfolio_sim.json 只放等權的結果
    out_path = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                            "portfolio_sim.json" if args.sizing == "equal"
                            else f"portfolio_sim_{args.sizing}.json")
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    print(f"\n已存出 {out_path}")
    ledger.record_quietly("portfolio_sim.py",
                          ledger.cells_portfolio_sim(payload, exit_every=EXIT_EVERY),
                          config=ledger.config_of(args, drop=ledger_drop(data, bool(rows_kw.get("pe")))
                                                 # 等權就是加這個參數以前的預設：不記，免得同一個試驗被算成兩個
                                                 + (("sizing",) if args.sizing == "equal" else ())),
                          argv=sys.argv[1:],
                          snapshot=snap.describe(), outputs=[out_path])


if __name__ == "__main__":
    main()
