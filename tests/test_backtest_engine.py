"""
共用回測引擎（services/backtest_engine.py）的測試。不用 pytest，直接執行：

    python3 -B tests/test_backtest_engine.py              # 合成資料，幾秒，不連網
    python3 -B tests/test_backtest_engine.py --snapshot   # 再用最新的價格快照做一次前視檢查

每一項都是「壞掉會讓回測結論錯掉」的性質：
  1. 訊號不看未來：把某天之後的價格與成交量整段打亂，當天的股票池、訊號、選股完全不變
  2. 舊做法 require_future 確實會看未來（留著只為了重現舊結果）
  3. 股票池（pit）不受之後才發的股利影響、不收當天停牌的股票；舊做法（還原收盤）兩者都會
  4. 缺價：missing=drop 丟掉跌出股票池那段的報酬，own 不會
  5. 成交價：收盤／次日開盤／次日收盤、停牌、零成交、開盤缺值、資料結束
  6. 持有期報酬：自己的第 h 列（舊）與大盤日曆第 h 天（新）
  7. 舊設定與 portfolio_sim 原本的 _simulate 逐位元相同（下方凍結了一份參考實作）
  8. 權重漂移的成本：開倉只付買進成本、換股依權重調整量收費
  9. 逐日淨值的持有區間跟著成交時點走
 10. 停牌：換股日隔天停牌的持股賣不掉（續抱、復牌那天才反映漲跌）、要買的這次不買；
     大批股票同一天零成交是資料缺口，不算停牌。另有一份逐股記股數的參考實作，
     在隨機停牌、缺列的資料上與引擎的持倉模擬、基準逐筆比對
 11. 結果與輸入順序無關、重跑相同
 12. 不合法的組合直接報錯；載入門檻（舊 320 列、新 261 列）
 13. beta／alpha 拆解在已知答案的資料上算對（含無風險利率）
"""

import math
import os
import random
import sys
import traceback

import numpy as np
import pandas as pd

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from services import backtest_engine as be                        # noqa: E402
from services.backtest_engine import (                             # noqa: E402
    ResearchData, score_grid, simulate, benchmark, perf_summary, max_drawdown,
    LEGACY, SELL_COST, BUY_COST, MIN_HISTORY, min_len_for, GAP_DAY_SHARE, GAP_DAY_MIN, official_guard,
    survivorship_free, survivorship_note, grid_prices, size_weights, VOL_LOOKBACK, VOL_MIN_OBS,
)
from services.sector import freeze_industry_map                    # noqa: E402
from services.strategies import STRATEGIES                         # noqa: E402

TREND = next(s for s in STRATEGIES if s["key"] == "trend")
CTX = {"buy_bar": 58, "horizon_key": None, "trend_bar": 50}


# ════════════════════════════════════════════════════════════════════════
# 工具
# ════════════════════════════════════════════════════════════════════════

def same(a, b, path="", tol=0.0):
    """遞迴比較（NaN 視為相等）。不同時拋 AssertionError 並指出位置。"""
    if isinstance(a, dict):
        assert isinstance(b, dict), f"{path}: 型別不同"
        assert set(a) == set(b), f"{path}: 鍵不同 {sorted(set(a) ^ set(b))[:5]}"
        for k in a:
            same(a[k], b[k], f"{path}/{k}", tol)
    elif isinstance(a, (list, tuple)):
        assert isinstance(b, (list, tuple)) and len(a) == len(b), f"{path}: 長度不同"
        for i, (x, y) in enumerate(zip(a, b)):
            same(x, y, f"{path}[{i}]", tol)
    elif isinstance(a, float) or isinstance(b, float):
        if a is None or b is None:
            assert a is b, f"{path}: {a!r} != {b!r}"
            return
        fa, fb = float(a), float(b)
        if math.isnan(fa) and math.isnan(fb):
            return
        assert abs(fa - fb) <= tol, f"{path}: {a!r} != {b!r}"
    else:
        assert a == b, f"{path}: {a!r} != {b!r}"


def close_to(a, b, eps=1e-12, what=""):
    assert abs(a - b) <= eps, f"{what}: {a!r} vs {b!r}"


def synth_frames(n_stocks=70, n_days=420, seed=7):
    """隨機漫步的 OHLCV，成交量各檔不同（股票池才有排序）。"""
    rng = np.random.default_rng(seed)
    idx = pd.bdate_range("2020-01-01", periods=n_days)
    frames = {}
    for i in range(n_stocks):
        r = rng.normal(rng.normal(0.0003, 0.0006), rng.uniform(0.01, 0.03), n_days)
        close = 50 * np.exp(np.cumsum(r))
        openp = close * np.exp(rng.normal(0, 0.005, n_days))
        high = np.maximum(openp, close) * (1 + rng.uniform(0, 0.01, n_days))
        low = np.minimum(openp, close) * (1 - rng.uniform(0, 0.01, n_days))
        vol = rng.lognormal(13, 0.5, n_days) * (1 + i / n_stocks)
        frames[str(1000 + i)] = pd.DataFrame(
            {"Open": openp, "High": high, "Low": low, "Close": close, "Volume": vol}, index=idx)
    return frames


def perturb_after(frames, date, seed=99):
    """date 之後（不含）每一列的價格乘上隨機漫步、成交量乘上 0.1~10 倍。date 以前一個位元都不動。"""
    rng = np.random.default_rng(seed)
    out = {}
    for c, f in frames.items():
        g = f.copy()
        after = g.index > date
        k = int(after.sum())
        if k:
            mult = np.exp(np.cumsum(rng.normal(0, 0.05, k)))
            for col in ("Open", "High", "Low", "Close"):
                g.loc[after, col] = g.loc[after, col].to_numpy() * mult
            g.loc[after, "Volume"] = g.loc[after, "Volume"].to_numpy() * rng.uniform(0.1, 10, k)
        out[c] = g
    return out


def assert_has_picks(book, min_points=8, what="book"):
    """score_grid 在股票池少於 50 檔時記 None —— 股票池設太小，後面的比較就是空跑。"""
    n = sum(1 for b in book if b and b["picks"])
    assert n >= min_points, f"{what}：只有 {n} 個網格點選得到股票，測試沒有意義"


def freeze_synthetic_industries(codes):
    # 族群排名（prepare_ctx）要產業分類；合成資料給一份假的，也避免測試去連網
    freeze_industry_map({c: {"name": f"產業{int(c) % 6}"} for c in codes})


def tiny_data(closes, opens=None, start="2024-01-01"):
    """直接給收盤（與開盤）序列，不算指標 —— 給價格與模擬的單元測試用。"""
    n = len(next(iter(closes.values())))
    idx = pd.bdate_range(start, periods=n)
    enriched = {}
    for c, xs in closes.items():
        o = (opens or {}).get(c, xs)
        enriched[c] = pd.DataFrame({"Open": np.asarray(o, float), "Close": np.asarray(xs, float)},
                                   index=idx)
    return ResearchData(enriched)


def entry(codes, closes, picks=None):
    """手工的網格點紀錄（與 score_grid 的格式相同）。"""
    picks = list(codes) if picks is None else picks
    return {"date": None, "di": None, "picks": picks, "universe": list(codes),
            "close": {c: closes[c] for c in codes},
            "rank": {c: i for i, c in enumerate(codes)},
            "score": {c: 90 - 10 * i for i, c in enumerate(codes)}}


# ════════════════════════════════════════════════════════════════════════
# 1～2　前視
# ════════════════════════════════════════════════════════════════════════

def test_signals_ignore_future():
    frames = synth_frames()
    freeze_synthetic_industries(frames)
    d1 = ResearchData.from_frames(frames)
    cut = 330
    date = d1.common[cut]
    d2 = ResearchData.from_frames(perturb_after(frames, date))
    assert len(d1.common) == len(d2.common)
    for back in (0, 1, 7, 40):
        dd = d1.common[cut - back]
        u1, u2 = d1.universe(dd, 60, 1.0), d2.universe(dd, 60, 1.0)
        same(u1, u2, f"universe@{dd.date()}")
        r1 = d1.rows(dd, u1, potential=True, limitup=True)
        r2 = d2.rows(dd, u2, potential=True, limitup=True)
        assert len(r1) == 60
        same(r1, r2, f"rows@{dd.date()}")
    grid = [i for i in d1.grid(1.0, 5) if i <= cut]
    b1 = score_grid(d1, grid, TREND, CTX, topn=10, stocks=60, min_turnover=1.0)
    b2 = score_grid(d2, grid, TREND, CTX, topn=10, stocks=60, min_turnover=1.0)
    assert_has_picks(b1, 10)
    same(b1, b2, "book")


def test_require_future_is_lookahead():
    frames = synth_frames()
    freeze_synthetic_industries(frames)
    full = ResearchData.from_frames(frames)
    cut = 330
    date = full.common[cut]
    u = full.universe(date, 60, 1.0)
    victim = u[0][1]                      # 當天成交金額第一名，30 天後停止交易
    trunc = dict(frames)
    trunc[victim] = frames[victim].iloc[:cut + 30]
    cutd = ResearchData.from_frames(trunc)
    same(u, cutd.universe(date, 60, 1.0), "股票池本身只看過去")
    # 舊做法：要求未來 60 列存在 → 之後才停牌的股票被事先剔除，別人的百分位也跟著變
    old_full = full.rows(date, u, require_future=60)
    old_cut = cutd.rows(date, u, require_future=60)
    ids_full = [r["stock_id"] for r in old_full]
    ids_cut = [r["stock_id"] for r in old_cut]
    assert victim in ids_full and victim not in ids_cut, "require_future 應該會用到未來"
    moved = sum(1 for r in old_cut
                if r["trend_score"] != next(x for x in old_full if x["stock_id"] == r["stock_id"])["trend_score"])
    assert moved > 0, "剔除一檔之後，其他股票的百分位應該會變"
    # 新做法：不看未來，兩份資料在當天完全相同
    same(full.rows(date, u), cutd.rows(date, u), "require_future=0")


def test_pit_universe_ignores_future_dividends():
    """
    還原價的過去值會被「之後才發的股利」往下調。模擬某檔在測試日之後除息 40%：
    還原後，它在測試日以前的價格全部乘 0.6，成交金額跟著變小。
    pit（用未還原收盤）當天的股票池不能變；legacy（用還原收盤）會變 —— 那就是前視。
    """
    frames = synth_frames()
    freeze_synthetic_industries(frames)
    base = ResearchData.from_frames(frames)
    cut = 330
    date = base.common[cut]
    ex_date = base.common[cut + 20]                       # 測試日之後才除息
    pit0 = base.universe(date, 60, 1.0, mode="pit")
    victim = pit0[0][1]                                    # 當天成交金額第一名
    adj = dict(frames)
    g = frames[victim].copy()
    before = g.index < ex_date
    for col in ("Open", "High", "Low", "Close"):
        g.loc[before, col] = g.loc[before, col].to_numpy() * 0.6
    adj[victim] = g
    raw = {c: f["Close"] for c, f in frames.items()}      # 未還原收盤不受除息影響
    after = ResearchData.from_frames(adj, raw_close=raw)
    same(after.universe(date, 60, 1.0, mode="pit"), pit0, "pit 股票池")
    leg0 = base.universe(date, 60, 1.0, mode="legacy")
    leg1 = after.universe(date, 60, 1.0, mode="legacy")
    assert leg0 == pit0, "沒有除息的資料，兩種股票池應該一樣"
    assert [x[1] for x in leg1] != [x[1] for x in leg0], "legacy 的名次應該被之後的股利改變"
    # 訊號是價格的比值，整段乘同一個係數不影響（趨勢分、選股都一樣）
    r0 = base.rows(date, pit0)
    r1 = after.rows(date, pit0)
    for a, b in zip(r0, r1):
        same(a["trend_score"], b["trend_score"], f"trend_score {a['stock_id']}", tol=1e-9)


def test_pit_universe_skips_halted():
    """當天停牌（Yahoo 補的量為 0 平盤 K 棒）的股票：pit 股票池不算，legacy 照算。"""
    frames = synth_frames()
    freeze_synthetic_industries(frames)
    base = ResearchData.from_frames(frames)
    date = base.common[330]
    top = base.universe(date, 60, 1.0, mode="pit")[0][1]
    halted = dict(frames)
    g = frames[top].copy()
    g.loc[date, "Volume"] = 0.0                                   # 只有當天沒成交
    halted[top] = g
    hd = ResearchData.from_frames(halted)
    assert top not in [x[1] for x in hd.universe(date, 60, 1.0, mode="pit")], "停牌當天不該在股票池"
    assert top in [x[1] for x in hd.universe(date, 60, 1.0, mode="legacy")], "舊做法照算（重現舊結果）"
    assert top in [x[1] for x in hd.universe(hd.common[331], 60, 1.0, mode="pit")], "復牌後回到股票池"


# ════════════════════════════════════════════════════════════════════════
# 4　缺價
# ════════════════════════════════════════════════════════════════════════

def _three_stocks():
    closes = {"A": [100] * 10 + [110] * 10 + [121],
              "B": [100] * 21,
              "C": [100] * 10 + [50] * 11}
    data = tiny_data(closes)
    grid = [0, 10, 20]
    px = {c: {k: closes[c][g] for k, g in enumerate(grid)} for c in closes}
    book = [entry(["A", "B", "C"], {c: px[c][0] for c in "ABC"}),
            entry(["A", "B"], {c: px[c][1] for c in "AB"}),       # C 跌出股票池
            entry(["A", "B"], {c: px[c][2] for c in "AB"})]
    return data, grid, book


def test_missing_drop_vs_own():
    data, grid, book = _three_stocks()
    b_drop = benchmark(data, grid, book, execution="close", missing="drop", mark="grid")
    b_own = benchmark(data, grid, book, execution="close", missing="own", mark="grid")
    # drop：C 在第二個網格點不在股票池 → 它 −50% 的那段報酬被丟掉
    close_to(b_drop["rets"][0], (0.10 + 0.0) / 2, what="drop 第一段")
    close_to(b_own["rets"][0], (0.10 + 0.0 - 0.50) / 3, what="own 第一段")
    close_to(b_drop["eq"], 1.05 * 1.05, what="drop 淨值")
    close_to(b_own["eq"], (1 - 0.4 / 3) * 1.05, what="own 淨值")

    kw = dict(topn=3, step=1, exit_mode="rank", grid_days=10)
    s_drop = simulate(data, grid, book, **kw, **{k: LEGACY[k] for k in ("execution", "missing", "reweight", "mark")})
    s_own = simulate(data, grid, book, **kw, execution="close", missing="own", reweight="free", mark="grid")
    buy, sell_half = BUY_COST / 100, 0.5 * SELL_COST / 100
    close_to(s_drop["eq"], (1 - buy) * 1.05 * (1 - sell_half) * 1.05, what="舊設定模擬")
    close_to(s_own["eq"], (1 - buy) * (1 - 0.4 / 3) * (1 - sell_half) * 1.05, what="own 模擬")
    assert s_own["eq"] < s_drop["eq"]


# ════════════════════════════════════════════════════════════════════════
# 4～5　成交價與持有期報酬
# ════════════════════════════════════════════════════════════════════════

def test_exec_price():
    idx = pd.bdate_range("2024-01-01", periods=6)          # d0..d5
    d = list(idx)
    x = pd.DataFrame({"Open": [10.0, 11.0, 0.0, 14.0], "Close": [10.5, 11.5, 13.5, 14.5]},
                     index=[d[0], d[1], d[3], d[4]])         # d2 停牌、d5 起沒有資料
    y = pd.DataFrame({"Open": np.arange(6, dtype=float) + 1, "Close": np.arange(6, dtype=float) + 1.5},
                     index=idx)
    data = ResearchData({"X": x, "Y": y})
    ep = data.exec_price
    assert ep("X", d[1], "close") == 11.5
    assert ep("X", d[2], "close") == 11.5, "停牌日沿用最後收盤"
    assert ep("X", d[0], "next_open") == 11.0
    assert ep("X", d[1], "next_open") == 13.5, "次一交易日開盤是 0 → 改用那天收盤"
    assert ep("X", d[2], "next_open") == 13.5, "停牌日的『次日』是復牌那天"
    assert ep("X", d[1], "next_close") == 13.5
    assert ep("X", d[4], "next_open") == 14.5, "之後沒有交易日 → 沿用最後收盤"
    assert ep("X", d[5], "close") == 14.5
    assert ep("X", d[0] - pd.Timedelta(days=3), "close") is None, "上市前沒有價格"
    # 持倉模擬用的記值價：大盤日曆第 j 天有成交才算能交易
    assert data.mark_at("X", 3, "next_open") == (13.5, True), "開盤是 0 → 用那天的收盤"
    assert data.mark_at("X", 1, "next_close") == (11.5, True)
    assert data.mark_at("X", 2, "next_open") == (11.5, False), "那天沒有 K 棒：記最後收盤、不能交易"
    assert data.mark_at("X", 5, "next_open") == (14.5, False), "資料結束之後：記最後收盤、不能交易"
    assert data.mark_at("X", 2, "close") == (11.5, True), "收盤成交是舊做法，一律當作能交易"
    try:
        ep("X", d[1], "vwap")
        raise AssertionError("不合法的 execution 應該報錯")
    except ValueError:
        pass
    # Yahoo 把停牌日補成量為 0 的平盤 K 棒：次日成交要順延到有成交量的那天
    h = pd.DataFrame({"Open": [10.0, 10.0, 10.0, 10.0, 13.0, 14.0],
                      "Close": [10.0, 10.0, 10.0, 10.0, 13.5, 14.5],
                      "Volume": [500.0, 0.0, 0.0, 0.0, 800.0, 900.0]}, index=idx)
    hd = ResearchData({"H": h, "Y": y})
    assert hd.exec_price("H", d[0], "next_open") == 13.0, "零成交量的 K 棒買賣不到"
    assert hd.exec_price("H", d[0], "next_close") == 13.5
    assert hd.exec_fill("H", d[0], "next_open") == (13.0, d[4]), "要回報實際成交日"
    assert hd.exec_price("H", d[2], "close") == 10.0, "close 仍是舊做法：停牌中用最後收盤"
    assert hd.exec_price("H", d[4], "next_open") == 14.0


def test_forward_returns_calendars():
    idx = pd.bdate_range("2024-01-01", periods=8)
    d = list(idx)
    x = pd.DataFrame({"Open": [10.0, 11, 12, 13, 14, 15], "Close": [10.0, 11, 12, 13, 14, 15]},
                     index=[d[0], d[1], d[4], d[5], d[6], d[7]])   # d2、d3 停牌
    y = pd.DataFrame({"Open": 100.0 + np.arange(8) * 2 - 1, "Close": 100.0 + np.arange(8) * 2},
                     index=idx)                                    # 每天都有交易：抓差一天的錯
    data = ResearchData({"X": x, "Y": y})
    ry = {"stock_id": "Y", "_pos": 0, "_close": 100.0}
    for h in (1, 3, 6):
        close_to(data.forward_returns(ry, 0, [h], execution="close", calendar="market")[h],
                 ((100 + 2 * h) / 100 - 1) * 100, what=f"Y market close h={h}")
        close_to(data.forward_returns(ry, 0, [h], execution="close", calendar="own")[h],
                 ((100 + 2 * h) / 100 - 1) * 100, what=f"Y own h={h}")
        close_to(data.forward_returns(ry, 0, [h], execution="next_open", calendar="market")[h],
                 ((100 + 2 * (h + 1) - 1) / (100 + 2 - 1) - 1) * 100, what=f"Y next_open h={h}")
        close_to(data.forward_returns(ry, 0, [h], execution="next_close", calendar="market")[h],
                 ((100 + 2 * (h + 1)) / (100 + 2) - 1) * 100, what=f"Y next_close h={h}")
    assert data.forward_returns(ry, 0, [7], execution="close", calendar="market") is not None, "最後一天還在日曆內"
    row = {"stock_id": "X", "_pos": 0, "_close": 10.0}
    own = data.forward_returns(row, 0, [2], execution="close", calendar="own")
    close_to(own[2], (12 / 10 - 1) * 100, what="own：自己的第 2 列＝停牌後的 d4")
    mkt = data.forward_returns(row, 0, [2], execution="close", calendar="market")
    close_to(mkt[2], (11 / 10 - 1) * 100, what="market：大盤第 2 天＝d2，停牌沿用 d1 收盤")
    nxt = data.forward_returns(row, 0, [2], execution="next_open", calendar="market")
    close_to(nxt[2], (12 / 11 - 1) * 100, what="next_open：d1 開盤買、d3 之後第一個開盤（d4）賣")
    assert data.forward_returns(row, 0, [7], execution="close", calendar="own") is None, "未來不足 h 列"
    assert data.forward_returns(row, 0, [8], execution="close", calendar="market") is None, "超出日曆"


# ════════════════════════════════════════════════════════════════════════
# 6　舊設定 = portfolio_sim 原本的 _simulate（凍結的參考實作，取自 commit d721c75）
# ════════════════════════════════════════════════════════════════════════

def _reference_portfolio_sim(grid, picks_at, universe_at, close_at, rank_at, score_at,
                             topn, grid_days, buy_bar):
    """portfolio_sim.py@d721c75 的 _ret／基準／_simulate，只把閉包變數改成參數。不要改它。"""
    def _ret(codes, a, b):
        rs = []
        for code in codes:
            p0 = (close_at[a] or {}).get(code)
            p1 = (close_at[b] or {}).get(code)
            if p0 and p1:
                rs.append(p1 / p0 - 1)
        return float(np.mean(rs)) if rs else 0.0

    bench_eq, bcurve = 1.0, [1.0]
    for k in range(len(grid) - 1):
        if picks_at[k] is None or close_at[k] is None or close_at[k + 1] is None:
            continue
        bench_eq *= (1 + _ret(universe_at[k] or [], k, k + 1))
        bcurve.append(bench_eq)

    def _simulate(step, offset=0, exit_mode="rank", hold_days=None, buf_mult=2):
        held, eq, cost_sum = [], 1.0, 0.0
        sold_f, bought_f = [], []
        entered, curve, lives = {}, [1.0], []
        for k in range(len(grid) - 1):
            if picks_at[k] is None or close_at[k] is None or close_at[k + 1] is None:
                continue
            if k >= offset and (k - offset) % step == 0 and picks_at[k]:
                top = picks_at[k]
                expired = set()
                if exit_mode == "rank":
                    keep = [c for c in held if c in top]
                elif exit_mode == "buffer":
                    lim = topn * buf_mult
                    keep = [c for c in held if (rank_at[k] or {}).get(c, 10**9) < lim]
                elif exit_mode == "bar":
                    keep = [c for c in held if (score_at[k] or {}).get(c, 0) >= buy_bar]
                elif exit_mode == "time":
                    keep, expired = [], set()
                    for c in held:
                        if (k - entered.get(c, k)) * grid_days >= hold_days:
                            expired.add(c)
                        else:
                            keep.append(c)
                else:
                    keep = []
                fill = [c for c in top if c not in keep and c not in expired]
                new_set = (keep + fill)[:topn]
                sold = [c for c in held if c not in new_set]
                bought = [c for c in new_set if c not in held]
                n = max(len(new_set), 1)
                sf, bf = len(sold) / n, len(bought) / n
                sold_f.append(sf); bought_f.append(bf)
                cost = (sf * SELL_COST + bf * BUY_COST) / 100
                eq *= (1 - cost); cost_sum += cost
                for c in sold:
                    lives.append((k - entered.pop(c, k)) * grid_days)
                for c in new_set:
                    entered.setdefault(c, k)
                held = new_set
            if held:
                eq *= (1 + _ret(held, k, k + 1))
            curve.append(eq)
        return {"eq": eq, "cost": cost_sum, "curve": curve, "lives": lives,
                "turnover": float(np.mean([(s + b) / 2 for s, b in
                                           zip(sold_f, bought_f)])) if sold_f else 0.0,
                "rebalances": len(sold_f), "open_at_end": len(entered)}
    return bench_eq, bcurve, _simulate


def test_legacy_matches_reference():
    frames = synth_frames(n_stocks=80, n_days=520, seed=11)
    freeze_synthetic_industries(frames)
    data = ResearchData.from_frames(frames)
    grid = data.grid(1.0, 5)
    book = score_grid(data, grid, TREND, CTX, topn=10, stocks=60, min_turnover=1.0)
    assert_has_picks(book, 30)
    # 讓中間有一個網格點不足 50 檔（舊程式的 None 分支也要一起比）
    book[7] = None
    lists = dict(picks_at=[b["picks"] if b else None for b in book],
                 universe_at=[b["universe"] if b else None for b in book],
                 close_at=[b["close"] if b else None for b in book],
                 rank_at=[b["rank"] if b else None for b in book],
                 score_at=[b["score"] if b else None for b in book])
    bench_eq, bcurve, ref = _reference_portfolio_sim(grid, topn=10, grid_days=5, buy_bar=be.BUY_BAR, **lists)
    legacy = {k: LEGACY[k] for k in ("execution", "missing", "mark")}
    bm = benchmark(data, grid, book, **legacy)
    assert bm["eq"] == bench_eq and bm["curve"] == bcurve and bm["curve_daily"] == bcurve
    n, eqs = 0, set()
    for step in (1, 2, 4):
        for off in range(step):
            for mode, hd in (("rank", None), ("buffer", None), ("bar", None), ("time", 20), ("time", 60)):
                want = ref(step, off, exit_mode=mode, hold_days=hd)
                got = simulate(data, grid, book, step=step, offset=off, exit_mode=mode, hold_days=hd,
                               topn=10, grid_days=5, **legacy, reweight="free")
                for key in want:
                    assert got[key] == want[key], f"step={step} off={off} {mode}{hd or ''} {key}"
                assert got["curve_daily"] == got["curve"]
                assert got["rebalances"] > 0
                eqs.add(round(got["eq"], 12))
                n += 1
    assert n == 35 and len(eqs) >= 20, f"各組合的淨值應該大多不同（{len(eqs)} 種）"


# ════════════════════════════════════════════════════════════════════════
# 7　權重漂移的成本
# ════════════════════════════════════════════════════════════════════════

def test_drift_costs():
    data, grid, book = _three_stocks()
    s = simulate(data, grid, book, topn=3, step=1, exit_mode="rank", grid_days=10,
                 execution="close", missing="own", reweight="drift", mark="grid")
    buy = BUY_COST / 100
    r0 = (0.10 + 0.0 - 0.50) / 3
    w = {"A": (1 / 3) * 1.10 / (1 + r0), "B": (1 / 3) * 1.00 / (1 + r0), "C": (1 / 3) * 0.50 / (1 + r0)}
    sf = w["C"]                                         # 賣掉 C 的權重
    bf = (0.5 - w["A"]) + (0.5 - w["B"])                # A、B 補到各 50%
    close_to(sf, bf, eps=1e-12, what="賣多少就買多少")
    c1 = (sf * SELL_COST + bf * BUY_COST) / 100
    close_to(s["cost"], buy + c1, what="總成本：開倉只付買進＋第二期依權重調整量")
    close_to(s["eq"], (1 - buy) * (1 + r0) * (1 - c1) * 1.05, what="淨值")
    close_to(s["rets"][0], (1 - buy) * (1 + r0) - 1, what="第一段淨報酬含開倉成本")
    close_to(s["turnover"], ((0 + 1) / 2 + (sf + bf) / 2) / 2, what="換手")
    # 名單沒變、只因漲跌偏離等權：drift 要付再平衡的錢，free（舊做法）一毛不付
    closes = {"A": [100] * 5 + [110] * 5 + [110], "B": [100] * 11}
    d2 = tiny_data(closes)
    g2 = [0, 5, 10]
    bk = [entry(["A", "B"], {"A": 100, "B": 100}), entry(["A", "B"], {"A": 110, "B": 100}),
          entry(["A", "B"], {"A": 110, "B": 100})]
    drift = simulate(d2, g2, bk, topn=2, step=1, grid_days=5, execution="close", missing="own",
                     reweight="drift", mark="grid")
    free = simulate(d2, g2, bk, topn=2, step=1, grid_days=5, execution="close", missing="own",
                    reweight="free", mark="grid")
    wa = 0.5 * 1.1 / 1.05
    close_to(drift["cost"] - buy, (wa - 0.5) * (SELL_COST + BUY_COST) / 100, what="再平衡成本")
    close_to(free["cost"], buy, what="free 只付開倉")


def _vol_world(n=120, seed=3):
    """A 波動小、B 波動大、C 上市晚（前段沒有價格）。"""
    rng = np.random.default_rng(seed)
    a = 100 * np.cumprod(1 + rng.normal(0, 0.01, n))
    b = 100 * np.cumprod(1 + rng.normal(0, 0.03, n))
    data = tiny_data({"A": a, "B": b})
    late = pd.DataFrame({"Open": a[-10:], "Close": a[-10:]}, index=data.common[-10:])
    data = ResearchData({"A": data.enriched["A"], "B": data.enriched["B"], "C": late})
    return data, a, b


def test_invvol_weights():
    data, a, b = _vol_world()
    di = 100
    ra = pd.Series(a[:di + 1]).pct_change().iloc[-VOL_LOOKBACK:].std(ddof=1)
    rb = pd.Series(b[:di + 1]).pct_change().iloc[-VOL_LOOKBACK:].std(ddof=1)
    close_to(data.trailing_vol("A", di), ra, eps=1e-12, what="A 的波動：訊號日（含）以前 60 個報酬")
    close_to(data.trailing_vol("B", di), rb, eps=1e-12, what="B 的波動")
    w = size_weights(data, di, ["A", "B"], 0.8, "invvol")
    close_to(sum(w.values()), 0.8, what="權重加總＝可動的部分")
    close_to(w["A"] / w["B"], rb / ra, eps=1e-9, what="權重與波動成反比")
    assert w["A"] > w["B"]
    eq = size_weights(data, di, ["A", "B"], 1.0, "equal")
    assert eq == {"A": 0.5, "B": 0.5}
    # 算不出波動（上市不到 VOL_MIN_OBS 天）：給其他股票倒數的中位數，不丟掉
    assert data.trailing_vol("C", len(data.common) - 1) is None
    w3 = size_weights(data, len(data.common) - 1, ["A", "C"], 1.0, "invvol")
    close_to(w3["A"], 0.5, what="只有一檔算得出時，缺的那檔給同樣的倒數")
    assert data.trailing_vol("A", VOL_MIN_OBS - 1) is None, "報酬不到 VOL_MIN_OBS 個"


def test_invvol_ignores_future():
    data, a, b = _vol_world()
    di = 80
    w0 = size_weights(data, di, ["A", "B"], 1.0, "invvol")
    a2, b2 = a.copy(), b.copy()
    rng = np.random.default_rng(11)
    a2[di + 1:] *= rng.uniform(0.5, 1.5, len(a2) - di - 1)
    b2[di + 1:] *= rng.uniform(0.9, 1.1, len(b2) - di - 1)
    d2 = tiny_data({"A": a2, "B": b2})
    w1 = size_weights(d2, di, ["A", "B"], 1.0, "invvol")
    same(w0, w1, "invvol 權重不能看訊號日之後的價格")


def test_invvol_equals_equal_when_vols_match():
    # 兩檔報酬序列相同（波動相同）→ invvol 與等權的模擬逐位元相近
    rng = np.random.default_rng(5)
    r = rng.normal(0, 0.02, 100)
    x = 100 * np.cumprod(1 + r)
    data = tiny_data({"A": x, "B": x * 2})
    g = [30, 50, 70, 99]
    bk = [entry(["A", "B"], {"A": x[i], "B": 2 * x[i]}) for i in g]
    kw = dict(topn=2, step=1, grid_days=20, execution="close", missing="own", reweight="drift", mark="daily")
    e = simulate(data, g, bk, sizing="equal", **kw)
    v = simulate(data, g, bk, sizing="invvol", **kw)
    close_to(e["eq"], v["eq"], eps=1e-12, what="波動相同時兩種權重一樣")
    close_to(e["cost"], v["cost"], eps=1e-12, what="成本一樣")
    # 波動不同時，invvol 第一期就給低波動的比較多
    data2, a, b = _vol_world()
    g2 = [70, 90, 110]
    bk2 = [entry(["A", "B"], {"A": a[i], "B": b[i]}) for i in g2]
    v2 = simulate(data2, g2, bk2, sizing="invvol", **dict(kw, mark="grid"))
    w = size_weights(data2, 70, ["A", "B"], 1.0, "invvol")
    r0 = w["A"] * (a[90] / a[70] - 1) + w["B"] * (b[90] / b[70] - 1)
    close_to(v2["rets"][0], (1 - BUY_COST / 100) * (1 + r0) - 1, eps=1e-12, what="第一段依波動倒數加權")


def test_app_vol_matches_engine():
    # App（technical.trailing_vol，只拿到截至今天的日線）與引擎（訊號日 di）必須是同一個數字，
    # 選股頁的「建議比例」才是回測量過的那個做法
    from services.technical import trailing_vol, inv_vol_weights
    data, a, b = _vol_world()
    for di in (VOL_MIN_OBS, 60, 100, len(data.common) - 1):
        for code, x in (("A", a), ("B", b)):
            close_to(trailing_vol(pd.Series(x[:di + 1])), data.trailing_vol(code, di),
                     eps=1e-12, what=f"{code}@{di} App 與引擎的波動")
        same(inv_vol_weights({c: data.trailing_vol(c, di) for c in ("A", "B")}),
             size_weights(data, di, ["A", "B"], 1.0, "invvol"), f"比例@{di}")
    assert trailing_vol(pd.Series(a[:VOL_MIN_OBS])) is None, "報酬不到 VOL_MIN_OBS 個"
    assert inv_vol_weights({"A": None, "B": None}) == {"A": 0.5, "B": 0.5}, "都算不出就平均分"


# ════════════════════════════════════════════════════════════════════════
# 8　逐日淨值
# ════════════════════════════════════════════════════════════════════════

def test_daily_window_follows_execution():
    closes = {"S": [10, 11, 12, 13, 14, 15, 16, 17, 18, 19, 20, 21]}
    opens = {"S": [9.5, 10.5, 11.5, 12.5, 13.5, 14.5, 15.5, 16.5, 17.5, 18.5, 19.5, 20.5]}
    data = tiny_data(closes, opens)
    grid = [0, 5]
    bk = [entry(["S"], {"S": 10}), entry(["S"], {"S": 15})]
    want_mid = {"close": [11, 12, 13, 14],              # 第 0 天收盤買、第 5 天收盤賣
                "next_open": [11, 12, 13, 14, 15],      # 第 1 天開盤買、第 6 天開盤賣：第 5 天收盤還在手上
                "next_close": [12, 13, 14, 15]}         # 第 1 天收盤買、第 6 天收盤賣
    p0 = {"close": 10, "next_open": 10.5, "next_close": 11}
    p1 = {"close": 15, "next_open": 15.5, "next_close": 16}
    for ex in ("close", "next_open", "next_close"):
        s = simulate(data, grid, bk, topn=1, step=1, grid_days=5, execution=ex, missing="own",
                     reweight="drift", mark="daily")
        buy = 1 - BUY_COST / 100
        mid = [buy * c / p0[ex] for c in want_mid[ex]]
        same(s["curve_daily"], [1.0] + mid + [buy * p1[ex] / p0[ex]], f"curve_daily[{ex}]", tol=1e-12)
        same(s["curve"], [1.0, buy * p1[ex] / p0[ex]], f"curve[{ex}]", tol=1e-12)
        b = benchmark(data, grid, bk, execution=ex, missing="own", mark="daily")
        same(b["curve_daily"], [1.0] + [c / p0[ex] for c in want_mid[ex]] + [p1[ex] / p0[ex]],
             f"bench[{ex}]", tol=1e-12)
    # 逐日回檔一定不小於只看網格點的回檔
    frames = synth_frames(n_stocks=70, n_days=420, seed=3)
    freeze_synthetic_industries(frames)
    rd = ResearchData.from_frames(frames)
    grid = rd.grid(0.6, 5)
    book = score_grid(rd, grid, TREND, CTX, topn=10, stocks=60, min_turnover=1.0)
    assert_has_picks(book, 15)
    s = simulate(rd, grid, book, step=4, grid_days=5)
    assert len(s["curve_daily"]) > 3 * len(s["curve"])
    assert max_drawdown(s["curve_daily"]) <= max_drawdown(s["curve"]) + 1e-12
    assert all(v in s["curve_daily"] for v in s["curve"]), "網格點的淨值要在逐日曲線裡"


# ════════════════════════════════════════════════════════════════════════
# 10　停牌、資料缺口
# ════════════════════════════════════════════════════════════════════════

def _halt_data(halt_on=range(5, 10)):
    """
    S：d0~d4 在 100 有成交；halt_on 那幾天是量為 0 的平盤 K 棒（停牌）；d10 復牌開 50、收 45，之後 45。
    T：一直在 100。兩檔都每天有 K 棒（Yahoo 的停牌就是這樣補的）。
    """
    idx = pd.bdate_range("2024-01-01", periods=14)
    o = [100.0] * 10 + [50.0, 45.0, 45.0, 45.0]
    c = [100.0] * 10 + [45.0, 45.0, 45.0, 45.0]
    v = [0.0 if i in halt_on else 1000.0 for i in range(14)]
    s_ = pd.DataFrame({"Open": o, "Close": c, "Volume": v}, index=idx)
    t_ = pd.DataFrame({"Open": [100.0] * 14, "Close": [100.0] * 14, "Volume": [1000.0] * 14}, index=idx)
    return ResearchData({"S": s_, "T": t_})


def test_halt_across_grid_is_held_not_repriced():
    """
    停牌跨過換股日（d6 換股、隔天 d7 停牌）：S 賣不掉也調不了權重，只能續抱；
    停牌期間用最後收盤記值，**復牌那天（d10）才反映 −55%**。
    （審查抓到的反例：先前把復牌價提前記在 d6 的換股點上，停牌中的 d7~d9 也跟著反映。）
    """
    hd = _halt_data()
    gg = [2, 6, 12]
    bk = [entry(["S", "T"], {"S": 100.0, "T": 100.0}),
          entry(["S", "T"], {"S": 100.0, "T": 100.0}, picks=["T"]),     # 策略在 d6 想賣掉 S
          entry(["S", "T"], {"S": 45.0, "T": 100.0})]
    b = benchmark(hd, gg, bk, execution="next_open", missing="own", mark="daily")
    want = [1.0, 1.0, 1.0, 1.0, 1.0, 1.0,             # 起點、d3~d6、d6 換股點
            1.0, 1.0, 1.0, 0.725, 0.725, 0.725, 0.725]  # d7~d9 停牌不動；d10 復牌 S 掉到 45
    same(b["curve_daily"], want, "基準：停牌期間不動、復牌才反映", tol=1e-12)
    same(b["rets"], [0.0, -0.275], "基準逐期報酬", tol=1e-12)
    s = simulate(hd, gg, bk, topn=2, step=1, exit_mode="rank", grid_days=5,
                 execution="next_open", missing="own", reweight="drift", mark="daily")
    buy = 1 - BUY_COST / 100
    same(s["curve_daily"], [x * buy if i else 1.0 for i, x in enumerate(want)], "策略逐日淨值", tol=1e-12)
    assert s["lives"] == [] and s["open_at_end"] == 2, "S 在 d6 賣不掉，應該還在手上"
    close_to(s["cost"], BUY_COST / 100, what="d6 沒有成交，只付開倉成本")
    # 對照：S 在 d7 沒有停牌時，d6 就賣得掉，躲過之後的下跌
    ok = simulate(_halt_data(halt_on=()), gg, bk, topn=2, step=1, exit_mode="rank", grid_days=5,
                  execution="next_open", missing="own", reweight="drift", mark="daily")
    assert ok["lives"] == [5] and ok["eq"] > s["eq"]


def test_untradable_buy_is_skipped():
    """換股日隔天停牌的股票這次不買，那份錢給其他買得到的（只有 T 可買 → T 拿 100%）。"""
    hd = _halt_data(halt_on=(3,))                     # d2 換股、d3 停牌
    gg = [2, 6, 12]
    bk = [entry(["S", "T"], {"S": 100.0, "T": 100.0}),
          entry(["S", "T"], {"S": 100.0, "T": 100.0}),
          entry(["S", "T"], {"S": 45.0, "T": 100.0})]
    s = simulate(hd, gg, bk, topn=2, step=2, exit_mode="rank", grid_days=5,
                 execution="next_open", missing="own", reweight="drift", mark="grid")
    close_to(s["eq"], 1 - BUY_COST / 100, what="只買到 T（一直 100），S 的下跌與它無關")
    b = benchmark(hd, gg, bk, execution="next_open", missing="own", mark="grid")
    close_to(b["rets"][0], 0.0, what="基準第一期只買到 T")
    close_to(b["rets"][1], (45 / 100 - 1) / 2, what="第二期兩檔都買得到")
    # 都買不到就留現金
    cash = simulate(hd, gg, [entry(["S"], {"S": 100.0})] + bk[1:], topn=2, step=2, grid_days=5,
                    execution="next_open", missing="own", reweight="drift", mark="grid")
    close_to(cash["eq"], 1.0, what="唯一的標的買不到：整段都是現金、也沒有成本")


def test_gap_day_is_not_a_halt():
    """同一天有 ≥3%、而且 ≥20 檔零成交，是 Yahoo 的資料缺口：那天的零量不算停牌。"""
    frames = synth_frames(n_stocks=40, n_days=420, seed=17)
    freeze_synthetic_industries(frames)
    base = ResearchData.from_frames(frames)
    gap, lone = base.common[330], base.common[340]
    codes = sorted(frames)
    g = dict(frames)
    for c in codes[:25]:                                         # 25/40 檔同一天零量 → 資料缺口
        f = g[c].copy(); f.loc[gap, "Volume"] = 0.0; g[c] = f
    f = g[codes[30]].copy(); f.loc[lone, "Volume"] = 0.0; g[codes[30]] = f   # 只有一檔 → 停牌
    d = ResearchData.from_frames(g)
    assert gap in d.gap_days and lone not in d.gap_days
    c0, c30 = codes[0], codes[30]
    p0 = d.enriched[c0].index.get_loc(gap)
    p30 = d.enriched[c30].index.get_loc(lone)
    assert not d.halted(c0, p0) and d.halted(c30, p30)
    assert d.mark_at(c0, 330, "next_open")[1] is True, "資料缺口日照樣能成交"
    assert d.mark_at(c30, 340, "next_open")[1] is False, "真的停牌不能成交"
    assert d.exec_fill(c30, d.common[339], "next_open")[1] == d.common[341], "停牌就順延一天"
    assert d.exec_fill(c0, d.common[329], "next_open")[1] == gap, "資料缺口日不順延"
    assert c0 in [x[1] for x in d.universe(gap, 40, 1.0, mode="pit")], "資料缺口日不排除"
    assert c30 not in [x[1] for x in d.universe(lone, 40, 1.0, mode="pit")], "停牌當天排除"


class _OfficialSnap:
    """官方快照的最小替身：有下市日期、沒有資料缺口。"""
    official = True

    def __init__(self, delisted):
        self._dl = delisted

    def delisted(self, market="listed"):
        return dict(self._dl)


def _delist_data(delisted=True):
    """
    S：d0~d7 有成交（d6 收 80、d7 收 60 是最後一筆），d8（2024-01-11）終止上市，之後沒有 K 棒。
    T：d0~d11 在 100，d12、d13 漲到 110。delisted=False 時沒有下市資訊（Yahoo 快照的情況：序列只是結束了）。
    """
    idx = pd.bdate_range("2024-01-01", periods=14)
    sc = [100.0] * 6 + [80.0, 60.0]
    tc = [100.0] * 12 + [110.0, 110.0]
    s_ = pd.DataFrame({"Open": sc, "Close": sc, "Volume": [1000.0] * 8}, index=idx[:8])
    t_ = pd.DataFrame({"Open": tc, "Close": tc, "Volume": [1000.0] * 14}, index=idx)
    snap = _OfficialSnap({"S": "2024-01-11"}) if delisted else None
    return ResearchData({"S": s_, "T": t_}, snap=snap)


def test_delisted_holding_is_liquidated():
    """
    下市的持股在下一個換股點以最後收盤（60）出清，不管出場規則；沒有下市資訊時只能一直凍結著。
    換股網格 d2、d6、d10、d12，次日開盤成交 → d3、d7、d11。S 在 d7 還有成交，d11 已下市。
    """
    gg = [2, 6, 10, 12]
    closes = {"S": 100.0, "T": 100.0}
    bk = [entry(["S", "T"], closes), entry(["S", "T"], closes),
          entry(["T"], {"T": 100.0}), entry(["T"], {"T": 100.0})]
    for mode, kw in (("time", {"hold_days": 1000}), ("rank", {}), ("bar", {"buy_bar": 0})):
        d = _delist_data()
        assert d.liquidated("S", 11) and not d.liquidated("S", 7) and not d.liquidated("T", 11)
        assert d.mark_at("S", 11, "next_open") == (60.0, False), "下市後照樣不能買"
        s = simulate(d, gg, bk, topn=2, step=1, exit_mode=mode, grid_days=4,
                     execution="next_open", missing="own", reweight="drift", mark="daily", **kw)
        assert s["lives"] == [8] and s["open_at_end"] == 1, f"{mode}：S 在 d11 出清（持有 2 期）"
        # d7 兩檔重設成各半（S 在 60），d11 賣掉 S 那一半、全部換成 T，T 到 d13 漲 10%
        close_to(s["curve"][-1] / s["curve"][-2],
                 (1 - (0.5 * SELL_COST + 0.5 * BUY_COST) / 100) * 1.10,
                 what=f"{mode}：出清那一期付換股成本、全部吃到 T 的漲幅")
        assert s["eq"] < 0.9
        frozen = simulate(_delist_data(delisted=False), gg, bk, topn=2, step=1, exit_mode=mode,
                          grid_days=4, execution="next_open", missing="own", reweight="drift",
                          mark="daily", **kw)
        assert frozen["open_at_end"] == 2 and frozen["lives"] == [], "沒有下市資訊：只能凍結"
    b = benchmark(_delist_data(), gg, bk, execution="next_open", missing="own", mark="grid")
    nb = benchmark(_delist_data(delisted=False), gg, bk, execution="next_open", missing="own", mark="grid")
    close_to(b["rets"][0], (60 / 100 - 1) / 2, what="S 從 d3 的 100 跌到最後收盤 60")
    close_to(b["rets"][1], 0.0, what="d7 之後 S 不再有 K 棒，價格停在 60")
    close_to(b["rets"][2], 0.10, what="基準：S 出清後全部換成 T")
    close_to(nb["rets"][2], 0.05, what="沒有下市資訊：S 的一半權重一直凍結")
    # 下市的股票即使出現在選股名單裡也買不到
    bk2 = bk[:2] + [entry(["S", "T"], closes), entry(["T"], {"T": 100.0})]
    s2 = simulate(_delist_data(), gg, bk2, topn=2, step=1, exit_mode="rank", grid_days=4,
                  execution="next_open", missing="own", reweight="drift", mark="grid")
    assert s2["open_at_end"] == 1 and s2["lives"] == [8]


def test_delisted_not_in_universe_nor_bought_with_close_execution():
    """
    審查抓到的三個出口：
      · 股票池「最後一根在 7 天內」會讓剛下市的股票多留幾天 → 下市日（含）之後一律不收（舊股票池也一樣）；
      · 收盤成交時 mark_at 一律回「能交易」→ 已下市的股票會被買進、或持有中的被再買回 → 一律不買；
      · exec_fill 在序列還沒開始時，不能把進場與出場都順延到第一根（0050 假 0% 報酬）。
    """
    frames = synth_frames(n_stocks=60, n_days=420, seed=41)
    freeze_synthetic_industries(frames)
    cut = dict(frames)
    cut["1059"] = frames["1059"].iloc[:351]                       # 最後一根是第 350 天
    idx = frames["1000"].index
    class _Snap(_OfficialSnap):
        def raw_closes(self, codes, period="5y", market="listed"):
            return {c: cut[c]["Close"] for c in codes}
    snap = _Snap({"1059": idx[352].date().isoformat()})           # 第 352 天終止上市
    d = ResearchData.from_frames(cut, snap=snap)
    members = lambda day, mode: [x[1] for x in d.universe(idx[day], 60, 1.0, mode=mode)]
    assert "1059" in members(351, "pit"), "下市日以前（停止買賣前的最後幾天）照常"
    for mode in ("pit", "legacy"):
        assert "1059" not in members(352, mode) and "1059" not in members(355, mode), mode
    assert d.gone_on("1059", idx[352]) and not d.gone_on("1059", idx[351]) and not d.gone_on("1000", idx[400])

    late = ResearchData({"X": frames["1000"].iloc[10:]})
    assert late.exec_fill("X", idx[5], "next_open") == (None, None), "序列還沒開始：沒有價格可成交"
    assert late.exec_fill("X", idx[10], "next_open")[1] == idx[11]

    gg = [2, 6, 10, 12]
    closes = {"S": 100.0, "T": 100.0}
    bk = [entry(["T"], {"T": 100.0}), entry(["T"], {"T": 100.0}),
          entry(["S", "T"], closes), entry(["T"], {"T": 100.0})]          # d10 的名單裡誤收了已下市的 S
    s1 = simulate(_delist_data(), gg, bk, topn=2, step=1, exit_mode="rank", grid_days=4,
                  execution="close", missing="own", reweight="drift", mark="grid")
    assert s1["open_at_end"] == 1 and s1["lives"] == [], "收盤成交也不能買已下市的股票"
    bk2 = [entry(["S", "T"], closes), entry(["S", "T"], closes),
           entry(["S", "T"], closes), entry(["T"], {"T": 100.0})]
    s2 = simulate(_delist_data(), gg, bk2, topn=2, step=1, exit_mode="rank", grid_days=4,
                  execution="close", missing="own", reweight="drift", mark="grid")
    assert s2["lives"] == [8] and s2["open_at_end"] == 1, "持有中的已下市股出清後不能再買回"
    b = benchmark(_delist_data(), gg, bk, execution="close", missing="own", mark="grid")
    close_to(b["rets"][2], 0.10, what="基準（收盤成交）也不能買已下市的 S：d10 起只持有 T，吃到 T 全部的漲幅")
    # 出清日就是終止上市日那天的換股點，不能提早：下市日前一天還掛牌（最後一根在更早也一樣）
    idx = pd.bdate_range("2024-01-01", periods=14)
    sc = [100.0] * 6 + [80.0, 60.0]
    s_ = pd.DataFrame({"Open": sc, "Close": sc, "Volume": [1000.0] * 8}, index=idx[:8])
    t_ = pd.DataFrame({"Open": [100.0] * 14, "Close": [100.0] * 14, "Volume": [1000.0] * 14}, index=idx)
    late = ResearchData({"S": s_, "T": t_}, snap=_OfficialSnap({"S": idx[11].date().isoformat()}))   # 週二終止上市
    assert not late.liquidated("S", 10) and late.liquidated("S", 11), "前一天（週一）還不能出清"


def test_official_snapshot_has_no_gap_days():
    """官方資料的零量就是沒有成交：即使同一天很多檔零量，也照樣算停牌。"""
    frames = synth_frames(n_stocks=40, n_days=420, seed=17)
    freeze_synthetic_industries(frames)
    day = sorted(frames["1000"].index)[330]
    g = {}
    for i, (c, f) in enumerate(sorted(frames.items())):
        f = f.copy()
        if i < 25:
            f.loc[day, "Volume"] = 0.0
        g[c] = f
    yahoo = ResearchData.from_frames(g)
    official = ResearchData.from_frames(g, snap=_OfficialSnap({}))
    assert day in yahoo.gap_days and not official.gap_days
    c0 = sorted(g)[0]
    pos = official.enriched[c0].index.get_loc(day)
    assert official.halted(c0, pos) and not yahoo.halted(c0, pos)


def test_survivorship_free_counts_loaded_codes():
    """官方快照、而且實際載入了已下市的公司，才算沒有生存者偏誤（--pool 開小了一檔都載不到）。"""
    off = _OfficialSnap({"S": "2024-01-11", "Q": "2020-05-05"})
    assert survivorship_free(off, ["S", "T"]) and survivorship_free(off, {"Q": 1})
    assert not survivorship_free(off, ["T", "U"]) and not survivorship_free(off, [])

    class _Yahoo:
        official = False
    assert not survivorship_free(_Yahoo(), ["S"])
    note = survivorship_note(off, "yahoo text", loaded=["T"])
    assert "數字偏樂觀" in note and "沒有生存者偏誤" not in note
    assert "沒有生存者偏誤" in survivorship_note(off, "yahoo text", loaded=["S", "T"])
    assert survivorship_note(_Yahoo(), "yahoo text", loaded=["S"]) == "yahoo text"


def test_official_guard():
    """官方快照配上會丟掉下市股的舊做法（--forward legacy、--missing drop）要停下來。"""
    off = _OfficialSnap({})
    off.id = "20261106-0000-twse"
    assert official_guard(off, forward="legacy") and official_guard(off, missing="drop")
    assert official_guard(off, forward="market") is None and official_guard(off, missing="own") is None

    class _Yahoo:
        official, id = False, "20261022-1737"
    assert official_guard(_Yahoo(), forward="legacy") is None, "Yahoo 快照的舊設定照常可以重現舊結果"
    assert official_guard(_Yahoo(), missing="drop") is None


def test_rows_use_point_in_time_industries():
    """
    rows() 在 2007-07-02 拆分類以前要把當年的總類凍結成全域那份：策略的族群排名與同業本益比讀的是它。
    用現在的細分類會讓「其他電子」在 2005～2006 年有一半成員是之後下市的公司（用未來資訊分組）。
    """
    from services.sector import industry_map as frozen_now
    frames = synth_frames(n_stocks=12, n_days=300, seed=33)
    cur = {c: {"code": "24", "name": "半導體"} for c in frames}
    pre = {c: {"code": "13", "name": "電子工業"} for c in frames}

    class _Snap(_OfficialSnap):
        calls = []

        def industry_map(self, date=None):
            self.calls.append(date)
            return pre if (date is not None and date < pd.Timestamp("2007-07-02")) else cur

        def raw_closes(self, codes, period="5y", market="listed"):
            return {c: frames[c]["Close"] for c in codes}
    d = ResearchData.from_frames(frames, snap=_Snap({}))
    # 合成資料的日期在 2020 年：用細分類；把日期假裝成 2005 年：用總類
    date = d.common[280]
    cand = d.universe(date, 12, 1.0, mode="pit")
    d.rows(date, cand)
    assert frozen_now() == cur
    d.index_shift = None
    d._use_industries(pd.Timestamp("2005-06-01"))
    assert frozen_now() == pre, "拆分以前要凍結總類"
    d._use_industries(pd.Timestamp("2005-06-02"))
    assert frozen_now() == pre
    d._use_industries(date)
    assert frozen_now() == cur
    assert ResearchData.from_frames(frames).industry_map(pd.Timestamp("2005-06-01")) is not None, "沒有快照也要能呼叫"


def test_official_pe_replaces_eps_timeline():
    """官方快照：rows(pe=True) 的本益比就是證交所當天的本益比（虧損是空值），不碰 EPS 時間軸。"""
    frames = synth_frames(n_stocks=12, n_days=300, seed=31)
    imap = {c: {"code": "01", "name": "產業甲"} for c in frames}     # 同業要 ≥ PEER_MIN_N 檔才有中位數
    freeze_industry_map(imap)
    pes = {c: pd.Series(np.where((np.arange(len(f)) + int(c)) % 7 == 0, np.nan,
                                 10.0 + int(c) % 9 + np.arange(len(f)) / 1000), index=f.index)
           for c, f in frames.items()}

    class _Snap(_OfficialSnap):
        def official_pe(self, codes, period="5y", market="listed"):
            return {c: pes[c] for c in codes}

        def industry_map(self):
            return imap

        def raw_closes(self, codes, period="5y", market="listed"):
            return {c: frames[c]["Close"] for c in codes}

    d = ResearchData.from_frames(frames, snap=_Snap({}))
    assert d.pe_source == "twse_daily"
    date = d.common[280]
    cand = d.universe(date, 12, 1.0, mode="pit")
    rows = d.rows(date, cand, pe=True)
    assert rows and d._eps is None, "官方快照不該去建 EPS 時間軸"
    for r in rows:
        want = pes[r["stock_id"]].iloc[r["_pos"]]
        if want == want:
            close_to(r["pe_ratio"], want, what="證交所當天的本益比")
        else:
            assert r["pe_ratio"] is None, "虧損（空值）要是 None"
    assert any(r.get("pe_rel_pct") is not None for r in rows), "相對同業也要算得出來"
    assert ResearchData.from_frames(frames).pe_source == "eps_timeline"


def _ref_gap_days(frames):
    """參考實作：同一天有資料的股票裡，零成交 ≥ GAP_DAY_SHARE 且 ≥ GAP_DAY_MIN 檔。"""
    days = sorted(set().union(*[f.index for f in frames.values()]))
    out = set()
    for t in days:
        has = [f.loc[t, "Volume"] for f in frames.values() if t in f.index]
        zero = sum(1 for v in has if v == 0)
        if has and zero / len(has) >= GAP_DAY_SHARE and zero >= GAP_DAY_MIN:
            out.add(t)
    return out


def _ref_mark(frame, day, execution, gap):
    """參考實作：某檔在成交日 day 的 (價格, 能否交易)。不呼叫引擎。"""
    if day in frame.index:
        bar = frame.loc[day]
        if bar["Volume"] == 0 and day not in gap:
            return float(bar["Close"]), False                    # 停牌：記收盤、不能交易
        px = float(bar["Open"] if execution == "next_open" else bar["Close"])
        return (px if px > 0 else float(bar["Close"])), True
    before = frame[frame.index < day]
    return (float(before["Close"].iloc[-1]), False) if len(before) else (None, False)


def _ref_close(frame, day):
    before = frame[frame.index <= day]
    return float(before["Close"].iloc[-1]) if len(before) else None


def _ref_run(frames, grid, book, execution, bench=False, topn=3, step=1, offset=0,
             exit_mode="rank", hold_days=None, grid_days=5, buf_mult=2, buy_bar=50):
    """
    參考實作（股數記帳、逐日記值），照文件寫的規則、不呼叫引擎的模擬：
      · 第 k 個換股日的成交日是大盤日曆的下一天；那天停牌或沒有 K 棒就不能交易
      · 不能交易的持股不賣、股數不動；要買但不能交易的不買
      · 其餘的錢平分給能交易的目標，沒有就是現金
      · 成本（只有策略）：賣出 SELL_COST%、買進 BUY_COST%，以換股前總值計，按比例從總值扣除（與引擎同一個近似）
      · 逐日記值：股數 × 當天收盤（停牌沿用最後收盤）＋現金
    回傳 {eq, curve, curve_daily, rets, lives, open_at_end}
    """
    common = pd.DatetimeIndex(sorted(set().union(*[f.index for f in frames.values()])))
    gap = _ref_gap_days(frames)
    shares, cash, held, entered, lives = {}, 1.0, [], {}, []
    curve, curve_d, rets = [1.0], [1.0], []

    def marks(k, names):
        return {c: _ref_mark(frames[c], common[grid[k] + 1], execution, gap) for c in names}

    def value(px):
        return sum(shares[c] * px[c][0] for c in shares) + cash

    for k in range(len(grid) - 1):
        b = book[k]
        px = marks(k, set(shares) | set(b["universe"]) | set(b["picks"]))
        v0 = value(px)
        rebalance = bench or (k >= offset and (k - offset) % step == 0 and b["picks"])
        if rebalance:
            val = {c: shares[c] * px[c][0] for c in shares}
            frozen = [c for c in held if not px[c][1]]
            if bench:
                new_set = frozen + [c for c in b["universe"] if c not in frozen and px[c][1]]
            else:
                top, expired = b["picks"], set()
                if exit_mode == "rank":
                    keep = [c for c in held if c in top]
                elif exit_mode == "buffer":
                    keep = [c for c in held if b["rank"].get(c, 10**9) < topn * buf_mult]
                elif exit_mode == "bar":
                    keep = [c for c in held if b["score"].get(c, 0) >= buy_bar]
                else:
                    expired = {c for c in held if (k - entered[c]) * grid_days >= hold_days}
                    keep = [c for c in held if c not in expired]
                keep += [c for c in frozen if c not in keep]
                fill = [c for c in top if c not in keep and c not in expired and px[c][1]]
                new_set = keep + fill[:max(0, topn - len(keep))]
            movable = [c for c in new_set if c not in frozen]
            target = {c: val[c] for c in frozen}
            rest = v0 - sum(target.values())
            if movable:
                target.update({c: rest / len(movable) for c in movable})
                new_cash = 0.0
            else:
                new_cash = rest
            scale = 1.0
            if not bench:
                names = set(val) | set(target)
                sells = sum(max(val.get(c, 0.0) - target.get(c, 0.0), 0.0) for c in names) / v0
                buys = sum(max(target.get(c, 0.0) - val.get(c, 0.0), 0.0) for c in names) / v0
                scale = 1 - (sells * SELL_COST + buys * BUY_COST) / 100
                for c in held:
                    if c not in new_set:
                        lives.append((k - entered.pop(c)) * grid_days)
                for c in new_set:
                    entered.setdefault(c, k)
            shares = {c: target[c] * scale / px[c][0] for c in target}
            cash = new_cash * scale
            held = new_set
        # 換股日之間逐日記值：成交時點決定持有哪幾個收盤
        di0, di1 = grid[k], grid[k + 1]
        lo, hi = {"next_open": (di0 + 1, di1 + 1), "next_close": (di0 + 2, di1 + 1)}[execution]
        if shares:
            for t in common[lo:min(hi, len(common))]:
                curve_d.append(sum(n * _ref_close(frames[c], t) for c, n in shares.items()) + cash)
        v1 = value(marks(k + 1, set(shares)))
        curve.append(v1)
        curve_d.append(v1)
        rets.append(v1 / v0 - 1)
    return {"eq": curve[-1], "curve": curve, "curve_daily": curve_d, "rets": rets,
            "lives": lives, "open_at_end": len(entered)}


def _random_halt_world(seed, n=8, days=70):
    """隨機漫步＋隨機停牌（量 0 的平盤 K 棒，復牌跳空）＋偶爾整段缺列、開盤 0、全市場同一天停牌。"""
    rng = np.random.default_rng(seed)
    idx = pd.bdate_range("2024-01-01", periods=days)
    mass = int(rng.integers(10, days - 10)) if rng.random() < 0.5 else None
    frames = {}
    for i in range(n):
        close = 100 * np.exp(np.cumsum(rng.normal(0, 0.03, days)))
        openp = close * np.exp(rng.normal(0, 0.01, days))
        vol = rng.uniform(500, 1500, days)
        halts = [(int(rng.integers(3, days - 5)), int(rng.integers(1, 9))) for _ in range(rng.integers(1, 4))]
        if mass is not None:
            halts.append((mass, 1))                       # 8 檔同一天停牌：不到 20 檔，不算資料缺口
        for a, L in halts:
            for t in range(a, min(a + L, days)):
                close[t] = close[t - 1]
                openp[t] = close[t - 1]
                vol[t] = 0.0
        if rng.random() < 0.3:
            openp[int(rng.integers(1, days))] = 0.0
        keep = np.ones(days, bool)
        if rng.random() < 0.3:
            a = int(rng.integers(5, days - 10))
            keep[a:a + int(rng.integers(1, 5))] = False
        frames[f"H{i}"] = pd.DataFrame({"Open": openp, "Close": close, "Volume": vol}, index=idx)[keep]
    grid = list(range(3, days - 2, 5))
    book = []
    for _ in grid:
        uni = sorted(rng.choice(list(frames), size=int(rng.integers(4, n + 1)), replace=False))
        picks = list(rng.permutation(uni)[:int(rng.integers(1, 5))])
        book.append({"date": None, "di": None, "picks": picks, "universe": list(uni),
                     "close": {c: 100.0 for c in uni},
                     "rank": {c: int(r) for r, c in enumerate(rng.permutation(uni))},
                     "score": {c: float(rng.uniform(20, 90)) for c in uni}})
    return frames, grid, book


def _cash_world():
    """
    固定情境：k=1 時 S 停牌（賣不掉）、想買的 U 也停牌、T 被賣掉 → 剩 S＋現金；
    k=2 沒有換股，現金要跟著總值換算。每天都有價格變動，現金算錯就看得出來。
    """
    idx = pd.bdate_range("2024-01-01", periods=20)
    t = np.arange(20)
    s_close = 100 + 2.0 * t
    s_vol = np.full(20, 1000.0)
    s_vol[7:10] = 0.0                                      # d7~d9 停牌（平盤）
    s_close[7:10] = s_close[6]
    u_close = 50 + 1.5 * t
    u_vol = np.full(20, 1000.0)
    u_vol[7] = 0.0
    u_close[7] = u_close[6]
    frames = {
        "S": pd.DataFrame({"Open": s_close, "Close": s_close, "Volume": s_vol}, index=idx),
        "T": pd.DataFrame({"Open": 80 - 0.5 * t, "Close": 80 - 0.5 * t, "Volume": 1000.0}, index=idx),
        "U": pd.DataFrame({"Open": u_close, "Close": u_close, "Volume": u_vol}, index=idx),
    }
    grid = [2, 6, 11, 16]
    def b(uni, picks):
        return {"date": None, "di": None, "picks": picks, "universe": uni, "close": {c: 1.0 for c in uni},
                "rank": {c: i for i, c in enumerate(uni)}, "score": {c: 60.0 for c in uni}}
    book = [b(["S", "T"], ["S", "T"]), b(["U"], ["U"]), b(["S", "T", "U"], []), b(["S", "T", "U"], [])]
    return frames, grid, book


def test_engine_matches_reference_with_halts():
    """
    持倉模擬與基準（次日成交、權重漂移、逐日記值）對照上面那份參考實作：
    隨機停牌、缺列、開盤 0、全市場同日停牌，各種出場規則與換股頻率，結果逐筆相同。
    """
    worlds = [_cash_world()] + [_random_halt_world(seed) for seed in range(40)]
    cases = 0
    for w, (frames, grid, book) in enumerate(worlds):
        data = ResearchData(dict(frames))
        for ex in ("next_open", "next_close"):
            ref = _ref_run(frames, grid, book, ex, bench=True)
            got = benchmark(data, grid, book, execution=ex, missing="own", mark="daily")
            for key in ("eq", "curve", "curve_daily", "rets"):
                same(got[key], ref[key], f"world {w} {ex} bench {key}", tol=1e-9)
            for mode, kw in (("rank", {}), ("buffer", {}), ("bar", {}), ("time", {"hold_days": 10})):
                for step in (1, 2):
                    ref = _ref_run(frames, grid, book, ex, topn=3, step=step, exit_mode=mode, **kw)
                    got = simulate(data, grid, book, topn=3, step=step, exit_mode=mode, grid_days=5,
                                   buy_bar=50, execution=ex, missing="own", reweight="drift",
                                   mark="daily", **kw)
                    for key in ("eq", "curve", "curve_daily", "rets", "lives", "open_at_end"):
                        same(got[key], ref[key], f"world {w} {ex} {mode} step{step} {key}", tol=1e-9)
                    cases += 1
    assert cases == len(worlds) * 2 * 4 * 2
    # 固定情境再手算幾個關鍵數字，避免參考實作與引擎錯在同一個地方
    frames, grid, book = _cash_world()
    data = ResearchData(dict(frames))
    b = benchmark(data, grid, book, execution="next_open", missing="own", mark="daily")
    s0, t0 = 106.0, 78.5                                   # d3 開盤（第 0 個換股日的成交日）
    s1, t1 = 112.0, 76.5                                   # d7：S 停牌記最後收盤（d6）、T 照常
    v1 = 0.5 * s1 / s0 + 0.5 * t1 / t0                     # 第 1 個換股日的總值
    w_s = 0.5 * s1 / s0 / v1                               # S 凍結的權重；T 賣掉、U 買不到 → 其餘是現金
    close_to(b["curve"][1], v1, eps=1e-12, what="第 1 個換股點的基準淨值")
    s10 = 120.0                                            # d10 復牌收盤
    close_to(b["curve_daily"][9], v1 * (w_s * s10 / s1 + (1 - w_s)), eps=1e-12,
             what="d10：S 復牌、現金不動")


def test_gap_day_thresholds():
    """資料缺口日的兩個門檻（比例、檔數）與分母（當天有資料的股票，不是全部欄位）。"""
    d = pd.bdate_range("2024-01-01", periods=4)
    frames = {}
    for i in range(700):
        rows = [0, 1, 2, 3]
        if i >= 600:
            rows.remove(0)                                 # d0：只有 600 檔有資料
        if i >= 300:
            rows.remove(3)                                 # d3：只有 300 檔有資料
        vol = []
        for r in rows:
            zero = (r == 0 and i < 20) or (r == 1 and i < 21) or (r == 2 and i < 20) or (r == 3 and i < 19)
            vol.append(0.0 if zero else 1000.0)
        frames[f"G{i:03d}"] = pd.DataFrame({"Open": 10.0, "Close": 10.0, "Volume": vol},
                                           index=d[rows])
    data = ResearchData(frames)
    # d0：20/600＝3.3%、20 檔 → 缺口；d1：21/700＝3.0%、21 檔 → 缺口；
    # d2：20/700＝2.9% → 不是；d3：19/300＝6.3% 但只有 19 檔 → 不是
    assert set(data.gap_days) == {d[0], d[1]}, sorted(data.gap_days)
    assert set(data.gap_days) == _ref_gap_days(frames)


def test_halted_mark_is_that_days_close():
    """停牌那天的記值價＝那根 K 棒的收盤（與逐日記值用的收盤表一致），不是前一天的。"""
    idx = pd.bdate_range("2024-01-01", periods=4)
    f = pd.DataFrame({"Open": [10.0, 10.0, 9.9, 9.9], "Close": [10.0, 10.0, 9.9, 9.9],
                      "Volume": [100.0, 100.0, 0.0, 100.0]}, index=idx)
    data = ResearchData({"A": f})
    assert data.mark_at("A", 2, "next_open") == (9.9, False)
    assert data.mark_at("A", 2, "next_close") == (9.9, False)
    assert data.close_wide()["A"].iloc[2] == 9.9


# ════════════════════════════════════════════════════════════════════════
# 11～12　決定性與防呆
# ════════════════════════════════════════════════════════════════════════

def test_deterministic_and_order_free():
    frames = synth_frames(n_stocks=70, n_days=420, seed=5)
    freeze_synthetic_industries(frames)
    keys = list(frames)
    random.Random(1).shuffle(keys)
    d1 = ResearchData.from_frames(frames)
    d2 = ResearchData.from_frames({k: frames[k] for k in keys})
    grid = d1.grid(0.8, 5)
    b1 = score_grid(d1, grid, TREND, CTX, topn=10, stocks=60, min_turnover=1.0)
    b2 = score_grid(d2, grid, TREND, CTX, topn=10, stocks=60, min_turnover=1.0)
    assert_has_picks(b1, 20)
    same(b1, b2, "book 與輸入順序無關")
    for preset in (LEGACY, be.REALISTIC):
        kw = {k: preset[k] for k in ("execution", "missing", "reweight", "mark")}
        x = simulate(d1, grid, b1, step=2, grid_days=5, **kw)
        y = simulate(d2, grid, b2, step=2, grid_days=5, **kw)
        assert x["rebalances"] > 5
        same(x, y, f"simulate {kw}")


def test_invalid_combinations_raise():
    data, grid, book = _three_stocks()
    bad = [lambda: simulate(data, grid, book, execution="next_open", missing="drop"),
           lambda: simulate(data, grid, book, reweight="monthly"),
           lambda: benchmark(data, grid, book, execution="next_close", missing="drop"),
           lambda: data.forward_returns({"stock_id": "A", "_pos": 0, "_close": 100.0}, 0, [5],
                                        execution="next_open", calendar="own"),
           lambda: data.forward_returns({"stock_id": "A", "_pos": 0, "_close": 100.0}, 0, [5],
                                        execution="close", calendar="exchange"),
           # 舊做法的缺價規則只能配舊做法的其他設定（drift 會把缺價記成 0%、daily 會混用兩批股票）
           lambda: simulate(data, grid, book, execution="close", missing="drop", reweight="drift",
                            mark="grid"),
           lambda: simulate(data, grid, book, execution="close", missing="drop", reweight="free",
                            mark="daily"),
           lambda: benchmark(data, grid, book, execution="close", missing="drop", mark="daily"),
           lambda: simulate(data, grid, book, exit_mode="trailing"),
           lambda: simulate(data, grid, book, exit_mode="time"),           # 沒給 hold_days
           lambda: simulate(data, grid, book, mark="weekly"),
           lambda: data.grid(1.0, 5, phase=5),
           lambda: data.grid(1.0, 5, phase=-1),
           lambda: data.universe(data.common[5], 3, 0.0, mode="today"),
           # reweight=None 曾經被當成 drift，繞過 missing='drop' 的防呆
           lambda: simulate(data, grid, book, execution="close", missing="drop", reweight=None,
                            mark="grid"),
           lambda: min_len_for("today", 320),
           lambda: simulate(data, grid, book, sizing="kelly"),
           # free 每個網格點都免費重設成等權，invvol 在那裡沒有意義
           lambda: simulate(data, grid, book, execution="close", missing="own", reweight="free",
                            mark="grid", sizing="invvol")]
    for i, f in enumerate(bad):
        try:
            f()
        except ValueError:
            continue
        raise AssertionError(f"第 {i} 個不合法組合沒有報錯")


# ════════════════════════════════════════════════════════════════════════
# 11　beta／alpha
# ════════════════════════════════════════════════════════════════════════

def test_load_threshold():
    """
    載入門檻：舊做法每檔要 320 列（＝上市滿 260 列之後還要再交易 60 列，用到未來）；
    新設定（也是 from_frames／load 的預設）只要 261 列，當天滿 260 列就可能進股票池。
    """
    assert min_len_for("legacy", 320) == 320 and min_len_for("pit", 320) == MIN_HISTORY + 1
    frames = synth_frames(n_stocks=60, n_days=420, seed=23)
    young = frames["1000"].iloc[-(MIN_HISTORY + 1):].copy()      # 最近才上市：剛好 261 列
    young["Volume"] = young["Volume"] * 50                        # 成交金額第一名
    frames = {**frames, "9999": young}
    freeze_synthetic_industries(frames)
    new = ResearchData.from_frames(frames)                        # 預設＝新設定
    old = ResearchData.from_frames(frames, min_len=min_len_for("legacy", MIN_HISTORY + 60))
    last = new.common[-1]
    assert "9999" in new.enriched and "9999" not in old.enriched
    assert new.universe(last, 60, 1.0, mode="pit")[0][1] == "9999", "滿 260 列那天就該排第一"
    assert "9999" not in [x[1] for x in new.universe(new.common[-2], 60, 1.0, mode="pit")], \
        "前一天還只有 260 列，不能進"

    class _Snap:                                                  # load() 只用到這幾個方法
        def pool(self, n):
            return list(frames)

        def history(self, codes, period="5y"):
            return {c: frames[c] for c in codes}

        def raw_closes(self, codes, period="5y", market="listed"):
            return {c: frames[c]["Close"] for c in codes}
    loaded = ResearchData.load(_Snap())                           # 預設門檻也要是新的
    assert "9999" in loaded.enriched
    assert loaded.universe(last, 60, 1.0, mode="pit")[0][1] == "9999"


def _compound(rets, start, n, k):
    """每天評分的逐日報酬，第 k 段（從 start 起每 n 個一段）複利成一段。"""
    return float(np.prod([1 + r for r in rets[start + n * k:start + n * (k + 1)]]) - 1)


def test_daily_grid_subsets_equal_coarse_grid_phases():
    """
    每天評分（grid=1）再每 5 個網格點換股、從第 o 個開始，必須等於「每 5 天評分、相位 o」的模擬：
    同一批換股日、同樣的名單，逐日報酬複利成 5 日一段後與 5 日網格的逐段報酬相同、成本與持有天數相同。
    portfolio_sim 預設 --grid 1 就是靠這點把所有相位一起算（也省下重算 5 次評分）。
    基準也一樣：每天評分、step=5／offset=o 的基準（只在換股日重設等權、期間漂移）等於 5 日網格、
    每個網格點重設等權的基準 —— portfolio_sim 的 --bench path 就是這個。
    """
    frames = synth_frames(n_stocks=60, n_days=420, seed=29)
    freeze_synthetic_industries(frames)
    data = ResearchData.from_frames(frames)
    sdef = next(x for x in STRATEGIES if x["key"] == "trend")
    ctx = {"buy_bar": 58, "horizon_key": None, "trend_bar": 50}
    g1_all = data.grid(99, 1, fwd_max=0)
    book1_all = score_grid(data, g1_all, sdef, ctx, topn=5, stocks=50, min_turnover=1.0)
    assert all(book1_all), "合成資料每個網格點都要有名單，逐日報酬才對得上網格點"
    kw = dict(execution="next_open", missing="own")
    for phase in (0, 3):
        g5 = data.grid(99, 5, fwd_max=0, phase=phase)
        book5 = score_grid(data, g5, sdef, ctx, topn=5, stocks=50, min_turnover=1.0)
        n5 = len(g5) - 1
        # 每天的網格截到 5 日網格的最後一點：再往後的幾天會多一次換股，兩邊就不是同一組換股日了
        cut = phase + 5 * n5 + 1
        g1, book1 = g1_all[:cut], book1_all[:cut]
        assert g1[phase::5] == g5
        px1 = grid_prices(data, g1, book1, "next_open", "own")
        for mode, ekw in (("rank", {}), ("bar", {}), ("time", {"hold_days": 20})):
            a = simulate(data, g1, book1, step=5, offset=phase, exit_mode=mode, topn=5, grid_days=1,
                         reweight="drift", mark="daily", prices=px1, **kw, **ekw)
            b = simulate(data, g5, book5, step=1, offset=0, exit_mode=mode, topn=5, grid_days=5,
                         reweight="drift", mark="daily", **kw, **ekw)
            assert len(a["rets"]) == phase + 5 * n5 and all(r == 0 for r in a["rets"][:phase]), \
                "第一次換股前是現金"
            same([_compound(a["rets"], phase, 5, k) for k in range(n5)], b["rets"],
                 f"phase {phase} {mode} rets", tol=1e-10)
            close_to(a["eq"], b["eq"], eps=1e-10, what=f"phase {phase} {mode} eq")
            close_to(a["cost"], b["cost"], eps=1e-12, what=f"phase {phase} {mode} cost")
            close_to(a["turnover"], b["turnover"], eps=1e-12, what=f"phase {phase} {mode} turnover")
            assert (a["lives"], a["rebalances"], a["open_at_end"]) == \
                (b["lives"], b["rebalances"], b["open_at_end"]), (phase, mode)
        ba = benchmark(data, g1, book1, mark="daily", step=5, offset=phase, prices=px1, **kw)
        bb = benchmark(data, g5, book5, mark="daily", **kw)
        assert all(r == 0 for r in ba["rets"][:phase]), "基準第一次換股前也是現金"
        same([_compound(ba["rets"], phase, 5, k) for k in range(n5)], bb["rets"],
             f"phase {phase} benchmark rets", tol=1e-10)
        # 每天重設等權的基準（step=1）是另一個東西：不能拿來跟每 5 天換股的策略比
        bd = benchmark(data, g1, book1, mark="daily", prices=px1, **kw)
        assert max(abs(_compound(bd["rets"], phase, 5, k) - r) for k, r in enumerate(bb["rets"])) > 1e-6
        # 收盤成交也一樣（step>1 要走權重漂移那條路，不能每個網格點都重設）
        ca = benchmark(data, g1, book1, execution="close", missing="own", mark="grid", step=5, offset=phase)
        cb = benchmark(data, g5, book5, execution="close", missing="own", mark="grid")
        same([_compound(ca["rets"], phase, 5, k) for k in range(n5)], cb["rets"],
             f"phase {phase} close benchmark rets", tol=1e-10)


def test_benchmark_step_rules():
    """基準的 step／offset 與共用價格快取：不合法的組合報錯，共用快取結果不變。"""
    frames = synth_frames(n_stocks=60, n_days=400, seed=37)
    freeze_synthetic_industries(frames)
    data = ResearchData.from_frames(frames)
    g = data.grid(99, 5, fwd_max=0)
    book = score_grid(data, g, TREND, {"buy_bar": 58, "horizon_key": None, "trend_bar": 50},
                      topn=5, stocks=50, min_turnover=1.0)
    for bad in ({"step": 0}, {"offset": -1}):
        try:
            benchmark(data, g, book, **bad)
        except ValueError:
            pass
        else:
            raise AssertionError(f"{bad} 應該報錯")
    try:
        benchmark(data, g, book, execution="close", missing="drop", mark="grid", step=2)
    except ValueError:
        pass
    else:
        raise AssertionError("missing='drop' 不支援 step>1")
    # step=1 就是原本每個網格點重設等權的基準，offset 0 與共用快取都不改變結果
    px = grid_prices(data, g, book, "next_open", "own")
    a = benchmark(data, g, book)
    b = benchmark(data, g, book, step=1, offset=0, prices=px)
    same(a, b, "step=1 with shared prices")
    # 收盤成交也能 step>1（權重漂移，每個換股日重設等權）；換股日之間沒有重設
    c = benchmark(data, g, book, execution="close", missing="own", mark="grid", step=3, offset=1)
    assert c["rets"][0] == 0 and len(c["rets"]) == len(g) - 1
    # offset>0 不論成交時點、不論 step，第 offset 個網格點以前都是現金
    for ex in ("close", "next_open"):
        d = benchmark(data, g, book, execution=ex, missing="own", mark="grid", step=1, offset=2)
        assert d["rets"][:2] == [0.0, 0.0] and d["rets"][2] != 0, ex
    try:
        benchmark(data, g, book, execution="close", missing="drop", mark="grid", offset=1)
    except ValueError:
        pass
    else:
        raise AssertionError("missing='drop' 不支援 offset>0")
    # 共用快取：網格、名單或成交設定不同就拒絕
    for kw in ({"execution": "next_close"}, {"execution": "close"}):
        try:
            benchmark(data, g, book, prices=px, **kw)
        except ValueError:
            pass
        else:
            raise AssertionError(f"prices 與 {kw} 不同組，應該報錯")
    try:
        simulate(data, list(g), book, prices=px)
    except ValueError:
        pass
    else:
        raise AssertionError("prices 是別的網格，應該報錯")
    s1 = simulate(data, g, book, step=2, offset=1, topn=5, prices=px)
    s2 = simulate(data, g, book, step=2, offset=1, topn=5)
    same(s1, s2, "simulate with shared prices")


def test_grid_start_date():
    """grid(start=日期)：第一個換股日是那一天或之後第一個交易日，而且仍要滿足最少歷史。"""
    frames = synth_frames(n_stocks=5, n_days=420, seed=31)
    data = ResearchData(frames)
    c = data.common
    g = data.grid(99, 5, fwd_max=60, start=c[300])
    assert g[0] == 300 and g[1] == 305 and g[-1] < len(c) - 61
    mon = next(i for i in range(300, 320) if c[i].weekday() == 0)
    g2 = data.grid(99, 5, fwd_max=60, start=c[mon] - pd.Timedelta(days=2), phase=2)   # 前一個星期六
    assert g2[0] == mon + 2, "落在非交易日就從下一個交易日起算"
    g3 = data.grid(99, 5, fwd_max=0, start=c[10])
    assert g3[0] == MIN_HISTORY, "起始日太早時仍要有 260 列歷史"
    g4 = data.grid(None, 1, fwd_max=60)
    assert g4[0] == MIN_HISTORY and g4[-1] == len(c) - 62 and g4 == list(range(MIN_HISTORY, len(c) - 61)), \
        "years=None：全部歷史，每天都是進場點"
    long_ = ResearchData(synth_frames(n_stocks=3, n_days=1600, seed=32))     # 超過 5 年：不能偷偷只取最近 5 年
    g5 = long_.grid(None, 1, fwd_max=60)
    assert g5[0] == MIN_HISTORY and len(g5) == 1600 - 61 - MIN_HISTORY
    assert long_.grid(5, 1, fwd_max=60)[0] == 1600 - 5 * 252, "years=5 才是最近 5 年"


def test_regress_nonoverlap():
    """
    重疊序列的 beta／alpha：每 stride 期取一個再迴歸、所有起始位移都做。
    已知答案：y = a + b·x（沒有雜訊）時每個子樣本都精確還原 a、b；有雜訊時 b 仍估得準。
    """
    from services.backtest_stats import regress_nonoverlap
    rng = np.random.default_rng(7)
    xd = rng.normal(0.05, 1.0, 2060)
    x = np.array([xd[i:i + 60].sum() for i in range(2000)])          # 持有 60 天、每天進場
    g = regress_nonoverlap(0.4 + 1.3 * x, x, 60)
    assert g["subsamples"] == 60 and g["n"] in (33, 34)
    for k in ("alpha", "alpha_min", "alpha_max"):
        close_to(g[k], 0.4, eps=1e-9, what=k)
    for k in ("beta", "beta_min", "beta_max"):
        close_to(g[k], 1.3, eps=1e-9, what=k)
    # 無風險利率：兩邊都先扣掉，y = rf + 1.3(x − rf) 的 alpha 是 0
    g2 = regress_nonoverlap(0.5 + 1.3 * (x - 0.5), x, 60, rf=0.5)
    close_to(g2["alpha"], 0.0, eps=1e-9, what="扣掉無風險利率後沒有 alpha")
    ed = rng.normal(0, 0.5, 2060)
    noisy = 1.3 * x + np.array([ed[i:i + 60].sum() for i in range(2000)])
    g3 = regress_nonoverlap(noisy, x, 60)
    assert abs(g3["beta"] - 1.3) < 0.1 and g3["beta_min"] <= g3["beta"] <= g3["beta_max"]
    assert regress_nonoverlap(x[:5], x[:5], 60) is None, "每組不到 3 期就不做"


def test_perf_summary_beta_alpha():
    rng = np.random.default_rng(0)
    rb = rng.normal(0.002, 0.03, 600)
    years, rf_annual = 600 / 50, 0.016
    rf = (1 + rf_annual) ** (1 / 50) - 1                  # 每期無風險利率
    # 純槓桿 1.5 倍（沒有雜訊）：對「超額」報酬迴歸，rs−rf = α + 1.5(rb−rf)
    #   → α = 0.5·rf（每期）。漏扣無風險利率的實作會算出 α = 0，這裡就會失敗。
    p = perf_summary(1.5 * rb, rb, years=years, rf_annual=rf_annual, hac_lag=0)
    close_to(p["beta"], 1.5, eps=1e-9, what="beta")
    close_to(p["alpha_annual"], 0.5 * rf * 50, eps=1e-9, what="alpha（槓桿的無風險利率部分）")
    close_to(p["r2"], 1.0, eps=1e-9, what="r2")
    # 每期固定多 0.1%：beta 1、alpha 年化 5%（beta=1 時無風險利率互相抵銷）
    p2 = perf_summary(rb + 0.001, rb, years=years, rf_annual=rf_annual, hac_lag=0)
    close_to(p2["beta"], 1.0, eps=1e-9, what="beta=1")
    close_to(p2["alpha_annual"], 0.05, eps=1e-9, what="alpha 5%")
    # 夏普：同一條報酬，扣掉無風險利率後的平均 ÷ 波動
    ex = rb - rf
    close_to(p["bench_sharpe"], float(ex.mean() * 50 / (rb.std(ddof=1) * math.sqrt(50))), eps=1e-12,
             what="bench_sharpe")
    # 有雜訊時 beta 仍估得準
    p3 = perf_summary(1.5 * rb + rng.normal(0, 0.002, 600), rb, years=years, hac_lag=4)
    assert abs(p3["beta"] - 1.5) < 0.02, p3["beta"]
    assert perf_summary(rb[:4], rb[:4], years=1) == {}, "期數太少不算"


# ════════════════════════════════════════════════════════════════════════
# 真實資料（--snapshot）
# ════════════════════════════════════════════════════════════════════════

def test_snapshot_signals_ignore_future():
    from services.price_snapshot import open_snapshot
    snap = open_snapshot()
    codes = snap.pool(160)
    frames = snap.history(codes, period="5y")
    d1 = ResearchData.from_frames(frames, snap=snap)
    cut = len(d1.common) - 300
    date = d1.common[cut]
    d2 = ResearchData.from_frames(perturb_after(frames, date), snap=snap)
    # 資料缺口日看全市場：只載入 160 檔也要抓到同一批日子（只看手上幾檔會因為檔數不夠而漏掉）
    counts = snap.zero_volume_counts(period="5y")
    share = counts["zero"] / counts["has"]
    want = set(counts.index[(share >= GAP_DAY_SHARE) & (counts["zero"] >= GAP_DAY_MIN)])
    assert want and set(d1.gap_days) == want, "缺口日要看全市場，與載入幾檔無關"
    raw = d1.raw_close()                                  # 會檢查與價格同一批列
    assert len(raw) == len(d1.enriched)
    ratio = [float(d["Close"].iloc[0]) / float(raw[c].iloc[0]) for c, d in d1.enriched.items()]
    assert max(ratio) <= 1.0 + 1e-9 and min(ratio) < 0.95, "期初的還原價應該低於未還原價（之後有配息）"
    diff_days = sum(1 for i in range(cut - 200, cut, 20)
                    if [x[1] for x in d1.universe(d1.common[i], 120, 1e7, mode="pit")]
                    != [x[1] for x in d1.universe(d1.common[i], 120, 1e7, mode="legacy")])
    assert diff_days > 0, "還原與未還原的成交金額排名應該有不同的日子"
    for back in (0, 5, 60):
        dd = d1.common[cut - back]
        u1, u2 = d1.universe(dd, 120, 1e7), d2.universe(dd, 120, 1e7)
        same(u1, u2, f"universe@{dd.date()}")
        r1 = d1.rows(dd, u1, potential=True, pe=True, limitup=True)
        r2 = d2.rows(dd, u2, potential=True, pe=True, limitup=True)
        assert sum(1 for r in r1 if r.get("pe_rel_pct") is not None) > 20, "相對同業本益比要算得出來"
        same(r1, r2, f"rows@{dd.date()}")
    grid = [i for i in d1.grid(2.5, 5) if i <= cut]          # 截止日以前約 60 個換股日
    b1 = score_grid(d1, grid, TREND, CTX, topn=10, stocks=120)
    assert_has_picks(b1, 30)
    same(b1, score_grid(d2, grid, TREND, CTX, topn=10, stocks=120), "book")


# ════════════════════════════════════════════════════════════════════════

def main():
    tests = [v for k, v in globals().items() if k.startswith("test_") and callable(v)]
    if "--snapshot" not in sys.argv:
        tests = [t for t in tests if t.__name__ != "test_snapshot_signals_ignore_future"]
    failed = 0
    for t in tests:
        try:
            t()
            print(f"  ✅ {t.__name__}")
        except Exception:
            failed += 1
            print(f"  ❌ {t.__name__}")
            traceback.print_exc()
    print(f"\n{len(tests) - failed}/{len(tests)} 通過")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
