"""
連續評分模型研究 —— 把資券、量能、本益比與技術線合成「一個沒有平手的分數」，
回到舊時點依該分數選股，再用之後 1／2／3 個月的實際結果驗收。

為什麼要重做：
  現行長線分是 50 加減幾個**離散跳點**（±14/±12/±8/+10），全市場只有 40 種
  可能值，滿分 94 有 277 檔並列（49%）——分數在頂端幾乎沒有鑑別力，
  真正在排序的是後來加的平手鍵。這不是「分數有效」，是「平手鍵有效」。

做法：**橫斷面百分位**（cross-sectional percentile rank）
  每個因子在「當天所有股票」之中排名，換算成 0~100 的百分位，再加權相加。
  · 天生連續，不會有一堆並列
  · 天生同日可比，不受大盤漲跌影響（每天重新排名）
  · 缺資料的因子給中性 50，不會因為上櫃股沒有融資就被判死刑

Point-in-time 紀律（避免前視偏誤）：
  · 技術／量能：由「截至當日」的價量切片計算
  · 資券：向證交所要當日快照（services/histdata，落地快取）
  · 本益比：當日股價 ÷ **當日之前**最近一次已知 EPS

驗收：+20／+40／+60 交易日（約 1／2／3 個月）的超額報酬
      （超額 = 個股報酬 − 當日全市場等權平均；多頭時人人都漲，絕對報酬會騙人）

資料、換股日與持有期報酬走共用引擎（services/backtest_engine）。第 5 步起預設是新設定：
股票池 pit（當日未還原成交金額前 --stocks 檔、排除停牌與已下市）、次日開盤成交、大盤日曆持有期，
快照預設用最新的證交所官方快照（本益比用證交所每日本益比）。重現第 5 步以前的結果：
    python3 factor_model_research.py --snapshot 20261022-1737 --universe legacy --execution close --forward legacy \
        --eps-timeline legacy
（--eps-timeline legacy 是第 7 步加的：Yahoo 快照的本益比走 EPS 時間軸，舊結果用的是修正前的那一版。）
舊的股票池（--universe legacy）是每個換股日納入**所有**「還原收盤 × 20 日均量」≥ --min-turnover 的股票
（--stocks 在舊設定下沒有作用）。
"""

import argparse
import sys
import json
from collections import defaultdict

import numpy as np
import pandas as pd

from services import trial_ledger as ledger
from services.price_snapshot import (
    open_snapshot, add_cli_arg as add_snapshot_arg, frozen_inputs_note,
    INPUT_MIN_COVERAGE,
)
from services.backtest_stats import t_stat, t_newey_west, nonoverlap, significance
from services.technical import analyze_volume_price
from services.histdata import margin_snapshot, cache_stats, cached_dates
from services.backtest_engine import (
    ResearchData, MIN_HISTORY, min_len_for, add_research_args, check_research_args, engine_note, official_guard,
    add_eps_arg, eps_note, ledger_drop,
)

FWD = [20, 40, 60]              # 約 1／2／3 個月
ROUND_TRIP_COST = 0.585         # 手續費 0.1425%×2 + 證交稅 0.3%


# ── 因子 ────────────────────────────────────────────────────────────────────
# 每個因子回傳一個「越大越好」的原始值（方向已統一），或 None 表示無資料。
# 之後會轉成當日百分位，所以尺度不用管。

def _pct(c, n):
    if len(c) <= n:
        return None
    p = float(c.iloc[-n - 1])
    return ((float(c.iloc[-1]) / p - 1) * 100) if p else None


def _safe(x):
    try:
        v = float(x)
        return v if v == v else None
    except Exception:
        return None


def raw_factors(sl, mgn, pe):
    """由當日切片算出所有因子的原始值。sl = 截至當日的 K 線（含指標）。"""
    c = sl["Close"]
    close = float(c.iloc[-1])
    f = {}

    # ── 趨勢結構 ──
    ma120 = _safe(sl["MA120"].iloc[-1])
    ma60 = _safe(sl["MA60"].iloc[-1])
    ma20 = _safe(sl["MA20"].iloc[-1])
    f["dist_ma120"] = (close / ma120 - 1) * 100 if ma120 else None
    f["dist_ma60"] = (close / ma60 - 1) * 100 if ma60 else None
    f["ma60_vs_ma120"] = (ma60 / ma120 - 1) * 100 if (ma60 and ma120) else None
    prev120 = _safe(sl["MA120"].iloc[-21]) if len(sl) > 21 else None
    f["ma120_slope"] = (ma120 / prev120 - 1) * 100 if (ma120 and prev120) else None
    prev60 = _safe(sl["MA60"].iloc[-21]) if len(sl) > 21 else None
    f["ma60_slope"] = (ma60 / prev60 - 1) * 100 if (ma60 and prev60) else None
    f["ma20_vs_ma60"] = (ma20 / ma60 - 1) * 100 if (ma20 and ma60) else None

    # ── 動能 ──
    f["r20"], f["r60"] = _pct(c, 20), _pct(c, 60)
    f["r120"], f["r250"] = _pct(c, 120), _pct(c, 250)
    # 12-1 動能（學術標準：跳過最近一個月避開短期反轉）
    f["mom_12_1"] = (f["r250"] - f["r20"]) if (f["r250"] is not None
                                               and f["r20"] is not None) else None

    # ── 量能 ──
    v5 = _safe(sl["Vol_MA5"].iloc[-1]) if "Vol_MA5" in sl else None
    v20 = _safe(sl["Vol_MA20"].iloc[-1]) if "Vol_MA20" in sl else None
    v60 = _safe(sl["Vol_MA60"].iloc[-1]) if "Vol_MA60" in sl else None
    f["vol_burst"] = (v5 / v60 - 1) * 100 if (v5 and v60) else None      # 短期爆量
    f["vol_trend"] = (v20 / v60 - 1) * 100 if (v20 and v60) else None    # 中期量增
    f["turnover"] = float(close * (v20 or 0))                            # 流動性
    try:
        f["vol_price"] = float(analyze_volume_price(sl).get("score_adj", 0))
    except Exception:
        f["vol_price"] = None

    # ── 資券 ──
    if mgn:
        f["margin_usage"] = (-mgn["usage_pct"]
                             if mgn.get("usage_pct") is not None else None)
        f["margin_change"] = (-mgn["change_pct"]
                              if mgn.get("change_pct") is not None else None)
        f["short_ratio"] = mgn.get("short_ratio")
    else:
        f["margin_usage"] = f["margin_change"] = f["short_ratio"] = None

    # ── 估值 ──
    f["pe_inv"] = (1.0 / pe) if (pe and pe > 0) else None    # 越便宜越大
    f["pe_raw"] = pe

    # ── 波動（風險）──
    try:
        ret = c.pct_change().tail(60)
        f["low_vol"] = -float(ret.std() * 100)
    except Exception:
        f["low_vol"] = None
    return f


def pct_rank(values):
    """
    當日橫斷面百分位（0~100）。None 一律給中性 50，不參與排名。

    用「排名」而非「z 分數」是因為台股因子分布厚尾嚴重（漲停股、雞蛋水餃股），
    z 分數會被極端值主宰；排名對離群值免疫。
    """
    idx = [i for i, v in enumerate(values) if v is not None]
    out = [50.0] * len(values)
    if len(idx) < 5:
        return out
    vals = np.array([values[i] for i in idx], dtype=float)
    order = vals.argsort().argsort()          # 0 = 最小
    scaled = order / max(len(vals) - 1, 1) * 100
    for k, i in enumerate(idx):
        out[i] = float(scaled[k])
    return out


# ── 候選模型：因子權重表（權重會自動正規化）──────────────────────────────
MODELS = {
    # 對照組：只用趨勢，等同現行邏輯的連續版
    "T1 趨勢(連續)": {"dist_ma120": 1, "ma60_vs_ma120": 1, "ma120_slope": 1},
    "T2 趨勢+動能": {"dist_ma120": 1, "ma60_vs_ma120": 1, "ma120_slope": 1,
                     "r120": 1, "r60": 1},
    "T3 純動能": {"r60": 1, "r120": 1, "r250": 1},
    "T4 12-1動能": {"mom_12_1": 1},

    # 加量能
    "V1 趨勢+量能": {"dist_ma120": 1, "ma60_vs_ma120": 1, "ma120_slope": 1,
                     "vol_trend": 1, "vol_price": 1},
    "V2 趨勢+動能+量能": {"dist_ma120": 1, "ma60_vs_ma120": 1, "ma120_slope": 1,
                          "r120": 1, "r60": 1, "vol_trend": 1, "vol_price": 1},

    # 加資券
    "M1 趨勢+資券": {"dist_ma120": 1, "ma60_vs_ma120": 1, "ma120_slope": 1,
                     "margin_usage": 1, "margin_change": 1},
    "M2 趨勢+動能+資券": {"dist_ma120": 1, "ma60_vs_ma120": 1, "ma120_slope": 1,
                          "r120": 1, "r60": 1, "margin_usage": 1, "margin_change": 1},

    # 加估值
    "P1 純低本益比": {"pe_inv": 1},
    "P2 趨勢+估值": {"dist_ma120": 1, "ma60_vs_ma120": 1, "ma120_slope": 1,
                     "pe_inv": 1},
    "P3 動能+估值(便宜的強勢股)": {"r120": 1, "r60": 1, "dist_ma120": 1,
                                   "pe_inv": 1.5},

    # 全因子
    "A1 全因子等權": {"dist_ma120": 1, "ma60_vs_ma120": 1, "ma120_slope": 1,
                      "r120": 1, "r60": 1, "vol_trend": 1, "vol_price": 1,
                      "margin_usage": 1, "margin_change": 1, "pe_inv": 1},
    "A2 全因子(趨勢加重)": {"dist_ma120": 2, "ma60_vs_ma120": 2, "ma120_slope": 2,
                            "r120": 1.5, "r60": 1.5, "vol_trend": 1, "vol_price": 1,
                            "margin_usage": 0.5, "margin_change": 0.5, "pe_inv": 1},
    "A3 全因子(估值加重)": {"dist_ma120": 1, "ma60_vs_ma120": 1, "ma120_slope": 1,
                            "r120": 1, "r60": 1, "vol_trend": 0.5, "vol_price": 0.5,
                            "margin_usage": 0.5, "margin_change": 0.5, "pe_inv": 3},

    # 第一輪發現：純低本益比是災難（近期 -17.8%），但估值當「傾斜」很有用
    # （P3 動能+估值在 +20/+40 日是全期最佳）。這裡把這個方向做細。
    "P4 12-1動能+估值": {"mom_12_1": 2, "pe_inv": 1},
    "P5 趨勢+動能+估值(輕)": {"dist_ma120": 1, "ma60_vs_ma120": 1, "ma120_slope": 1,
                              "r120": 1, "r60": 1, "pe_inv": 0.5},
    # 資券單獨看有沒有訊息
    "S1 純券資比": {"short_ratio": 1},
    "S2 純融資減少": {"margin_change": 1},
    "M3 趨勢+資券完整": {"dist_ma120": 1, "ma60_vs_ma120": 1, "ma120_slope": 1,
                          "margin_usage": 1, "margin_change": 1, "short_ratio": 1},
    # 綜合候選：走查勝出的趨勢 + 近期最強的 12-1 + 有效的估值傾斜 + 量能
    "B1 趨勢+12-1+估值+量能": {"dist_ma120": 1.5, "ma60_vs_ma120": 1, "ma120_slope": 1,
                                "mom_12_1": 1.5, "pe_inv": 1, "vol_trend": 0.5,
                                "vol_price": 0.5},
    "B2 趨勢+12-1+估值": {"dist_ma120": 1.5, "ma60_vs_ma120": 1, "ma120_slope": 1,
                           "mom_12_1": 1.5, "pe_inv": 1},
}


# 用到這些因子的模型需要資券資料（命中率不足時整組不跑）
MARGIN_FACTORS = {"margin_usage", "margin_change", "short_ratio"}


def score_models(ranks, n):
    """ranks: {factor: [百分位…]} → {model: [分數…]}"""
    out = {}
    for name, w in MODELS.items():
        tot = sum(w.values())
        s = np.zeros(n)
        for f, wt in w.items():
            s += np.array(ranks.get(f, [50.0] * n)) * wt
        out[name] = s / tot
    return out


# 統計工具走 services/backtest_stats（唯一實作）。
# `_t` 仍指向未修正的版本，只用在 t_raw；對外報告一律 `_tnw`。
_t = t_stat


def _tnw(xs, every, h):
    """Newey-West —— 重疊視窗的修正。lag = 持有天數/換股間隔 − 1。"""
    return t_newey_west(xs, h / every - 1)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--pool", type=int, default=0)      # 0 ＝全部上市
    ap.add_argument("--stocks", type=int, default=400,
                    help="--universe pit 時每期取當日成交金額前 N 檔（舊設定其實不設上限）")
    ap.add_argument("--every", type=int, default=5)
    ap.add_argument("--years", type=float, default=3.0)
    ap.add_argument("--topn", type=int, default=10)
    ap.add_argument("--min-turnover", type=float, default=1e7)
    add_research_args(ap)
    add_eps_arg(ap)
    add_snapshot_arg(ap)
    args = ap.parse_args()
    check_research_args(ap, args)

    print(f"設定: 前{args.stocks}檔 / 每{args.every}交易日換股 / 近{args.years}年 / "
          f"選前{args.topn}名")

    # 價格、上市清單、產業分類一律來自凍結的價格快照（services/price_snapshot），
    # 不再即時下載 —— 同一份快照重跑，結果逐位元相同。
    snap = open_snapshot(args.snapshot)
    bad = official_guard(snap, forward=args.forward)
    if bad:
        sys.exit("❌ " + bad)
    print(f"價格快照 {snap.id}（資料截止 {snap.asof.date()}）")
    print(f"快取（快照裡凍結的副本）: {cache_stats()}\n")
    codes = snap.pool(args.pool)
    data = ResearchData.load(snap, period="max" if args.start else "5y", pool=args.pool,
                             min_len=min_len_for(args.universe, MIN_HISTORY + max(FWD)),
                             eps_mode=args.eps_timeline)
    enriched, common = data.enriched, data.common
    official_pe = data.official_pe() if data.pe_source == "twse_daily" else None
    print(f"可用 {len(enriched)} 檔")

    # 估值時間軸（用價格快照裡凍結的每月快照；沒有的日期會被跳過而非硬抓）
    val_dates = cached_dates("val")
    print(f"估值快照 {len(val_dates)} 個日期"
          f"（{val_dates[0] if val_dates else '無'} ~ {val_dates[-1] if val_dates else '無'}）")

    # EPS 時間軸與它的本益比一律走引擎（`ResearchData.timeline_pe`，與 strategy_comparison 同一套）
    if official_pe is None:
        print(f"EPS 時間軸涵蓋 {data.eps_codes()} 檔（{data.eps_mode}）\n")
    else:
        print("本益比：證交所每日本益比（官方快照）\n")

    rebal = data.grid(args.years, args.every, fwd_max=max(FWD), phase=args.phase, start=args.start)
    if not rebal:
        sys.exit("沒有任何換股日（資料太短，或 --start 太晚）")
    print(f"換股日 {len(rebal)} 個（{common[rebal[0]].date()} ~ "
          f"{common[len(common) - max(FWD) - 1].date()}）\n")

    # 資券命中率：快照裡凍結的資券日期對不上換股日時，資券類模型等於沒有資料
    # （pct_rank 把缺值全部給 50，純資券模型會在同分裡任意挑）→ 不足門檻就整組不跑。
    # 只能整組排除、不能逐日跳過：各模型的結果靠「位置」對齊，走查是用位置切的。
    _mgn_have = set(cached_dates("mgn"))
    _grid = [common[i].strftime("%Y%m%d") for i in rebal]
    mgn_grid_cov = (sum(1 for d in _grid if d in _mgn_have) / len(_grid)) if _grid else 0.0
    insufficient = {}
    if mgn_grid_cov < INPUT_MIN_COVERAGE:
        _mgn_models = [m for m, w in MODELS.items() if set(w) & MARGIN_FACTORS]
        for m in _mgn_models:
            MODELS.pop(m)
        insufficient["mgn"] = {"coverage": round(mgn_grid_cov, 3), "models": _mgn_models}
        print(f"⚠️ 資券資料只涵蓋 {mgn_grid_cov:.0%} 的換股日（門檻 {INPUT_MIN_COVERAGE:.0%}），"
              f"以下 {len(_mgn_models)} 個模型不跑：{'、'.join(_mgn_models)}\n"
              "   要補齊：用 python3 build_price_snapshot.py --with-margin 5 重建快照\n")
    # 本益比也一樣（非官方快照的 EPS 時間軸、第 7 步的新做法）：過了財報公告期限、下一份估值快照以前沒有本益比，
    # 那幾天 pct_rank 把缺值全部給 50，純本益比模型會在同分裡任意挑 → 涵蓋率不足門檻就整組不跑。
    # legacy 不擋：舊做法沒有期限，而且要逐位元重現舊結果。官方快照每天都有本益比。
    pe_grid_cov = None
    if official_pe is None and data.eps_mode == "fixed":
        pe_grid_cov = (sum(1 for d in _grid if data.timeline_covers(d)) / len(_grid)) if _grid else 0.0
        if pe_grid_cov < INPUT_MIN_COVERAGE:
            _pe_models = [m for m, w in MODELS.items() if "pe_inv" in w]
            for m in _pe_models:
                MODELS.pop(m)
            insufficient["pe"] = {"coverage": round(pe_grid_cov, 3), "models": _pe_models}
            print(f"⚠️ 本益比（EPS 時間軸）只涵蓋 {pe_grid_cov:.0%} 的換股日（門檻 {INPUT_MIN_COVERAGE:.0%}），"
                  f"以下 {len(_pe_models)} 個模型不跑：{'、'.join(_pe_models)}\n"
                  "   （估值快照在月初，過了財報公告期限到下一份快照之間沒有本益比；官方快照沒有這個問題）\n")

    # 結果容器
    res = {m: {h: [] for h in FWD} for m in MODELS}
    absr = {m: {h: [] for h in FWD} for m in MODELS}   # 絕對報酬（給 UI 顯示）
    benchr = {h: [] for h in FWD}                      # 當日等權基準
    dates_used = []
    disc = defaultdict(list)          # 鑑別力：最大並列數
    mgn_cov, pe_cov = [], []

    for k, di in enumerate(rebal):
        date = common[di]
        ds = date.strftime("%Y%m%d")
        if k % 20 == 0:
            print(f"  {k}/{len(rebal)}  {date.date()}", flush=True)

        mgn_tbl = margin_snapshot(ds)          # 讀快照裡凍結的副本，不連網；缺的日期記下來

        day = []
        if args.universe == "pit":
            members = [(code, pos) for _to, code, pos in
                       data.universe(date, args.stocks, args.min_turnover, mode="pit")]
        else:
            members = [(code, None) for code in enriched]
        for code, pos in members:
            d = enriched[code]
            if pos is None:
                # 舊做法：所有「還原收盤 × 20 日均量」達門檻的股票，不設檔數上限（已經下市的不算）
                if data.gone_on(code, date):
                    continue
                pos = d.index.searchsorted(date, side="right") - 1
                if pos < MIN_HISTORY or pos >= len(d):
                    continue
                if abs((d.index[pos] - date).days) > 7:
                    continue
                v20 = _safe(d["Vol_MA20"].iloc[pos]) if "Vol_MA20" in d else None
                if not v20 or float(d["Close"].iloc[pos]) * v20 < args.min_turnover:
                    continue
            sl = d.iloc[:pos + 1]
            close = float(sl["Close"].iloc[-1])
            if not close:
                continue
            # 舊做法（--forward legacy）：該股自己的第 h 列，未來不足 h 列就剔除（用到未來資訊）
            fwd = data.forward_returns({"stock_id": code, "_pos": pos, "_close": close}, di, FWD,
                                       execution=args.execution,
                                       calendar="own" if args.forward == "legacy" else "market")
            if fwd is None:
                continue
            if official_pe is not None:
                v = float(official_pe[code].iloc[pos])
                pe = v if v == v else None
            else:
                pe = data.timeline_pe(code, pos, ds)
            try:
                f = raw_factors(sl, mgn_tbl.get(code), pe)
            except Exception:
                continue
            day.append({"code": code, "f": f, "fwd": fwd})

        if len(day) < 50:
            continue
        dates_used.append(date)
        mgn_cov.append(100 * sum(1 for x in day
                                 if x["f"]["margin_usage"] is not None) / len(day))
        pe_cov.append(100 * sum(1 for x in day
                                if x["f"]["pe_inv"] is not None) / len(day))

        names = sorted({kk for x in day for kk in x["f"]})
        ranks = {f: pct_rank([x["f"].get(f) for x in day]) for f in names}
        scores = score_models(ranks, len(day))
        bench = {h: float(np.mean([x["fwd"][h] for x in day])) for h in FWD}

        for h in FWD:
            benchr[h].append(bench[h])
        for m, sc in scores.items():
            order = np.argsort(-sc)[:args.topn]
            picks = [day[i] for i in order]
            for h in FWD:
                r = float(np.mean([p["fwd"][h] for p in picks]))
                res[m][h].append(r - bench[h])
                absr[m][h].append(r)
            # 鑑別力：分數最高者有幾檔同分
            top = sc.max()
            disc[m].append(int((np.abs(sc - top) < 1e-9).sum()))

    if not dates_used:
        print("沒有可用的換股日。")
        return

    print(f"\n資料涵蓋率：資券 {np.mean(mgn_cov):.0f}%　本益比 {np.mean(pe_cov):.0f}%")
    print(f"有效換股日 {len(dates_used)} 個\n")

    # ── 全期結果 ──
    print("=" * 96)
    print(f"全期表現 —— 選前 {args.topn} 名，超額報酬 vs 當日全市場等權平均")
    print("=" * 96)
    print(f"{'模型':<26} " + "".join(
        f"{'+' + str(h) + '日超額':>11}{'t':>7}{'勝率':>7}" for h in FWD)
        + f"{'最大並列':>8}")
    ranking = []
    for m in MODELS:
        line = f"{m:<26} "
        for h in FWD:
            xs = res[m][h]
            win = 100 * sum(1 for x in xs if x > 0) / len(xs) if xs else 0
            line += (f"{np.mean(xs):>+10.2f}%"
                     f"{_tnw(xs, args.every, h):>7.2f}{win:>6.0f}%")
        line += f"{np.mean(disc[m]):>8.1f}"
        print(line)
        ranking.append((float(np.mean(res[m][60])),
                        _tnw(res[m][60], args.every, 60), m))

    # ── 走查：前半段挑模型，後半段驗證 ──
    print("\n" + "=" * 96)
    print("走查驗證：用**前半段**挑出最佳模型，看它在**後半段**（完全沒看過的資料）表現")
    print("=" * 96)
    # 滾動多折：每一折都「只用之前的資料挑模型」，再看下一段的實際表現。
    # 單一 50/50 切分只有一次抽樣，很容易挑到運氣好的那個；多折才看得出穩定性。
    FOLDS = 4
    n = len(dates_used)
    step = n // FOLDS
    extra_cells = []                    # 試驗紀錄簿：只印在畫面上的檢定（走查合計、近期 1/3）
    for h in FWD:
        print(f"\n── +{h}日 ─────────────────────────────────────────────")
        picked, tests = [], []
        for f in range(1, FOLDS):
            tr_end, te_end = step * f, min(step * (f + 1), n)
            train = sorted(((float(np.mean(res[m][h][:tr_end])), m)
                            for m in MODELS), reverse=True)
            best = train[0][1]
            te = res[best][h][tr_end:te_end]
            if not te:
                continue
            picked.append(best)
            tests.extend(te)
            truth = sorted(((float(np.mean(res[m][h][tr_end:te_end])), m)
                            for m in MODELS), reverse=True)[0]
            print(f"  第{f}折 訓練{tr_end}期→挑「{best}」，"
                  f"測試{len(te)}期實際 {np.mean(te):+.2f}%"
                  f"（該段真正最佳「{truth[1]}」{truth[0]:+.2f}%）")
        if tests:
            extra_cells.append(ledger.cell("walk_forward", "train_pick", h, _tnw(tests, args.every, h),
                                           len(tests), args.every, float(np.mean(tests))))
            print(f"  ▶ 走查合計：{np.mean(tests):+.2f}%  "
                  f"t={_tnw(tests, args.every, h):+.2f}  "
                  f"勝率 {100*sum(1 for x in tests if x>0)/len(tests):.0f}%"
                  f"（{len(tests)} 期，全部是沒看過的資料）")
            from collections import Counter
            print(f"    被挑中的模型：{dict(Counter(picked))}")
            # 對照：如果從頭到尾固定用某個模型（同樣只算測試段期間）
            fixed = sorted(((float(np.mean(res[m][h][step:step*FOLDS])), m)
                            for m in MODELS), reverse=True)[:3]
            print(f"    同期間固定單押的前三名："
                  + "、".join(f"{m} {v:+.2f}%" for v, m in fixed))

    # ── 近期環境（最後 1/3 期）──
    print("\n" + "=" * 96)
    print("目前大環境（最近 1/3 期）—— 現在該用哪個模型")
    print("=" * 96)
    cut = int(len(dates_used) * 2 / 3)
    print(f"期間 {dates_used[cut].date()} ~ {dates_used[-1].date()}"
          f"（{len(dates_used)-cut} 期）\n")
    print(f"{'模型':<26} " + "".join(
        f"{'+' + str(h) + '日':>10}{'t':>7}" for h in FWD))
    recent = []
    for m in MODELS:
        line = f"{m:<26} "
        for h in FWD:
            xs = res[m][h][cut:]
            line += f"{np.mean(xs):>+9.2f}%{_tnw(xs, args.every, h):>7.2f}"
            extra_cells.append(ledger.cell("recent_third", m, h, _tnw(xs, args.every, h), len(xs),
                                           args.every, float(np.mean(xs))))
        print(line)
        recent.append((float(np.mean(res[m][60][cut:])),
                       _tnw(res[m][60][cut:], args.every, 60), m))
    recent.sort(reverse=True)
    print(f"\n  近期 +60日最佳：「{recent[0][2]}」 {recent[0][0]:+.2f}% (t={recent[0][1]:+.2f})")

    # ── 扣掉交易成本 ──
    print("\n" + "=" * 96)
    print(f"扣除來回交易成本 {ROUND_TRIP_COST}% 後的淨超額（每次換股都付一次）")
    print("=" * 96)
    for m in [r[2] for r in sorted(ranking, reverse=True)[:5]]:
        line = f"{m:<26} "
        for h in FWD:
            line += f"+{h}日 {np.mean(res[m][h]) - ROUND_TRIP_COST:>+6.2f}%   "
        print(line)

    def _sig(xs, h):
        """校準過的門檻與 p 值（依期數、持有天數、換股間隔模擬），不是 1.96。"""
        s_ = significance(_tnw(xs, args.every, h), len(xs), h, args.every)
        return {"t_crit": s_["t_crit"], "p_value": s_["p_value"],
                "significant": s_["significant"]}

    out = {
        "data_snapshot": snap.describe(),
        "engine": engine_note(args),
        "start": args.start,
        "pe_source": data.pe_source,
        **eps_note(data),
        "every": args.every,
        "frozen_inputs_missing": frozen_inputs_note(),
        "inputs_coverage": {"mgn_dates": round(mgn_grid_cov, 3),
                            **({"pe_dates": round(pe_grid_cov, 3)} if pe_grid_cov is not None else {})},
        "insufficient_inputs": insufficient,
        "eps_timeline_last": val_dates[-1] if val_dates else None,
        "generated_periods": len(dates_used),
        "date_range": [str(dates_used[0].date()), str(dates_used[-1].date())],
        "benchmark": {f"h{h}": float(np.mean(benchr[h])) for h in FWD},
        "coverage": {"margin_pct": float(np.mean(mgn_cov)),
                     "pe_pct": float(np.mean(pe_cov))},
        "topn": args.topn,
        "models": {
            m: {
                "weights": MODELS[m],
                "max_tie": float(np.mean(disc[m])),
                **{f"h{h}": {"excess": float(np.mean(res[m][h])),
                         "portfolio_return": float(np.mean(absr[m][h])),
                         "stock_win_rate": 100 * sum(
                             1 for x in absr[m][h] if x > 0) / len(absr[m][h]),
                             "t": _tnw(res[m][h], args.every, h),
                             "t_raw": round(_t(res[m][h]), 2),
                             "nonoverlap": nonoverlap(res[m][h], h / args.every),
                             **_sig(res[m][h], h),
                             "win_rate": 100 * sum(1 for x in res[m][h] if x > 0)
                             / len(res[m][h]),
                             "recent_excess": float(np.mean(res[m][h][cut:]))}
                   for h in FWD},
            } for m in MODELS
        },
    }
    if val_dates and dates_used and (dates_used[-1] - pd.Timestamp(val_dates[-1])).days > 45:
        print(f"⚠️ 估值快照只到 {val_dates[-1]}，換股日延伸到 {dates_used[-1].date()} —— "
              "之後的本益比用的是較舊的 EPS（建快照前先跑 prefetch_histdata.py 補估值）")
    _miss = frozen_inputs_note()
    if _miss:
        print("⚠️ 價格快照裡凍結的估值／資券快照缺日期（相關模型用到的資料較少）："
              + "、".join(f"{k} {v['n']} 天" for k, v in _miss.items()))
    with open("factor_model_results.json", "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=2)
    print("\n已存出 factor_model_results.json")
    ledger.record_quietly("factor_model_research.py",
                          ledger.cells_factor_models(out, every=args.every) + extra_cells,
                          config=ledger.config_of(args, drop=ledger_drop(data)), argv=sys.argv[1:],
                          snapshot=snap.describe(), outputs=["factor_model_results.json"])


if __name__ == "__main__":
    main()
