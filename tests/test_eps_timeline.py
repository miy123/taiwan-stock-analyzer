"""
EPS 時間軸（services/histdata.build_eps_timeline／pe_from_timeline、ResearchData.timeline_pe）的測試。
不用 pytest、不連網，直接執行：

    python3 -B tests/test_eps_timeline.py

非官方快照（Yahoo）的本益比是用每月估值快照反推 EPS 再套用當天股價。第 7 步修了三個地方，
每一項都拿證交所每日本益比當真值量過（見 CLAUDE.md「🧾 EPS 時間軸修正」）：
  1. 快照裡本益比空白（虧損）就記「沒有 EPS」，不能沿用轉虧前的正 EPS
  2. EPS 只用到下一個財報法定公告期限（年報 3/31、Q1 5/15、Q2 8/14、Q3 11/14）
  3. 反推與套用都用未還原收盤（還原收盤會把之後才發的股利算進去）
另外：legacy 模式必須與第 7 步以前的實作逐位元相同（下面凍結了一份舊實作當參考），
官方快照完全不碰 EPS 時間軸，輸出也不多任何欄位。
"""

import json
import shutil
import sys
import tempfile
import traceback
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from services import histdata                                        # noqa: E402
from services.histdata import (                                     # noqa: E402
    build_eps_timeline, pe_from_timeline, eps_valid_through, freeze_cache,
)
from services.backtest_engine import ResearchData, eps_note, ledger_drop, EPS_MODES  # noqa: E402
from services.sector import freeze_industry_map                     # noqa: E402
from test_backtest_engine import synth_frames                        # noqa: E402

TMP = Path(tempfile.mkdtemp(prefix="eps_test_"))


def write_val_cache(snaps):
    """{日期: {代號: 本益比或 None}} → 暫存資料夾裡的 val_*.json，並凍結讀取位置到那裡。"""
    d = TMP / f"cache{len(list(TMP.iterdir()))}"
    d.mkdir()
    for ds, rows in snaps.items():
        (d / f"val_{ds}.json").write_text(json.dumps(
            {c: {"pe": pe, "dy": None, "pb": None} for c, pe in rows.items()}))
    freeze_cache(d)
    return d


# ── 第 7 步以前的實作，凍結在這裡當參考 ───────────────────────────────────────
def old_build(snapshot_dates, close_on):
    timeline = {}
    for d in sorted(snapshot_dates):
        snap = histdata.valuation_snapshot(d)
        if not snap:
            continue
        for code, v in snap.items():
            pe = v.get("pe")
            if not pe or pe <= 0:
                continue
            px = close_on(code, d)
            if not px:
                continue
            timeline.setdefault(code, []).append((d, px / pe))
    return timeline


def old_pe(timeline, code, date_str, price):
    hist = timeline.get(code)
    if not hist or not price:
        return None
    eps = None
    for d, e in hist:
        if d <= date_str:
            eps = e
        else:
            break
    if not eps or eps <= 0:
        return None
    return price / eps


# ── 測試 ─────────────────────────────────────────────────────────────────────
def test_valid_through_next_report_deadline():
    cases = {"20240103": "20240331", "20240331": "20240515", "20240401": "20240515",
             "20240514": "20240515", "20240515": "20240814", "20240903": "20241114",
             "20241114": "20250331", "20241203": "20250331", "20231231": "20240331"}
    for d, want in cases.items():
        assert eps_valid_through(d) == want, (d, eps_valid_through(d), want)


def test_loss_is_recorded_not_carried_over():
    write_val_cache({"20240103": {"A": 10.0, "B": 20.0}, "20240203": {"A": None, "B": 20.0},
                     "20240303": {"A": 8.0, "B": -5.0}})
    px = {"A": {"20240103": 100.0, "20240203": 90.0, "20240303": 80.0},
          "B": {"20240103": 50.0, "20240203": 50.0, "20240303": 50.0}}
    close_on = lambda c, d: px[c].get(d)
    dates = histdata.cached_dates("val")
    tl = build_eps_timeline(dates, close_on)
    assert tl["A"] == [("20240103", 10.0), ("20240203", None), ("20240303", 10.0)], tl["A"]
    assert tl["B"] == [("20240103", 2.5), ("20240203", 2.5), ("20240303", None)], tl["B"]
    # 轉虧那段沒有本益比；轉回獲利後又有
    assert pe_from_timeline(tl, "A", "20240115", 110.0) == 11.0
    assert pe_from_timeline(tl, "A", "20240215", 90.0) is None, "虧損期間不能沿用舊的正 EPS"
    assert pe_from_timeline(tl, "A", "20240310", 70.0) == 7.0
    assert pe_from_timeline(tl, "B", "20240310", 50.0) is None, "本益比為負也是虧損"
    assert pe_from_timeline(tl, "A", "20231231", 100.0) is None, "第一次快照以前沒有 EPS"
    # 舊做法：跳過虧損 → 沿用轉虧前的 EPS（這正是要修的錯）
    old = build_eps_timeline(dates, close_on, record_losses=False)
    assert pe_from_timeline(old, "A", "20240215", 90.0, expire=False) == 9.0


def test_eps_expires_after_the_next_deadline():
    write_val_cache({"20240103": {"A": 10.0}, "20240603": {"A": 12.0}})
    close_on = lambda c, d: {"20240103": 100.0, "20240603": 120.0}[d]
    tl = build_eps_timeline(histdata.cached_dates("val"), close_on)
    assert pe_from_timeline(tl, "A", "20240331", 100.0) == 10.0, "期限當天仍有效"
    assert pe_from_timeline(tl, "A", "20240401", 100.0) is None, "過了年報期限，那個 EPS 已經過期"
    assert pe_from_timeline(tl, "A", "20240520", 100.0) is None
    assert pe_from_timeline(tl, "A", "20240603", 120.0) == 12.0, "新的快照又有效"
    assert pe_from_timeline(tl, "A", "20240814", 120.0) == 12.0
    assert pe_from_timeline(tl, "A", "20240815", 120.0) is None
    assert pe_from_timeline(tl, "A", "20240520", 100.0, expire=False) == 10.0, "舊做法沒有期限"
    assert pe_from_timeline(tl, "A", "20240401", 0.0) is None, "沒有股價回 None"


def _dividend_data(eps_mode):
    """
    兩檔合成股票，除息兩次：第 150 列（約 2020-07-28）與第 250 列（約 2020-12-15）。
    未還原收盤＝還原收盤 ÷ 之後各次除息的係數（0.95、0.9），所以兩次除息之間兩種價格仍然不同。
    估值快照每月 3 日、本益比固定 15（X 在 2020-09-03 轉虧）。
    """
    frames = synth_frames(n_stocks=2, n_days=300, seed=41)
    raw = {}
    for c, f in frames.items():
        k = np.ones(len(f))
        k[:250] = 1 / 0.9
        k[:150] = 1 / (0.95 * 0.9)
        raw[c] = f["Close"] * k
    codes = sorted(frames)
    days = pd.bdate_range(frames[codes[0]].index[0], frames[codes[0]].index[-1])
    snaps = {}
    for t in pd.date_range(days[0], days[-1], freq="MS") + pd.Timedelta(days=2):
        ds = t.strftime("%Y%m%d")
        snaps[ds] = {codes[0]: 15.0, codes[1]: (None if ds >= "20200903" else 15.0)}
    write_val_cache(snaps)
    data = ResearchData.from_frames(frames, raw_close=raw, min_len=1, eps_mode=eps_mode)
    return data, codes, raw


def test_engine_backs_out_eps_from_raw_close():
    data, (a, x), raw = _dividend_data("fixed")
    assert data.pe_source == "eps_timeline"
    d = data.enriched[a]
    # 快照 2020-07-03 → 除息（第 150 列）→ 評估日 2020-07-31 → 下一份快照 2020-08-03：
    # 中間有除息，還原價與未還原價的漲跌才會不同
    t = pd.Timestamp("2020-07-31")
    pos = int(d.index.searchsorted(t))
    ds = d.index[pos].strftime("%Y%m%d")
    assert pd.Timestamp("2020-07-03") < d.index[150] <= d.index[pos] < pd.Timestamp("2020-08-03"), \
        (d.index[150], d.index[pos])
    # 期望值自己算（不靠被測的 raw_close_on）：2020-07-03 當天或之前最後一筆未還原收盤
    snap_px = float(raw[a].loc[:pd.Timestamp("2020-07-03")].iloc[-1])
    assert data.raw_close_on(a, "20200703") == snap_px, "反推用的價格要是快照那天（或之前最後一天）的未還原收盤"
    want = 15.0 * float(raw[a].iloc[pos]) / snap_px
    got = data.timeline_pe(a, pos, ds)
    assert abs(got - want) < 1e-9, (got, want)
    # 舊做法：還原價反推又套用 → 除息之後本益比被高估成 1/0.95 倍
    legacy, _, _ = _dividend_data("legacy")
    adj_px = float(d["Close"].loc[:pd.Timestamp("2020-07-03")].iloc[-1])
    assert legacy.close_on(a, "20200703") == adj_px
    old = 15.0 * float(d["Close"].iloc[pos]) / adj_px
    assert abs(legacy.timeline_pe(a, pos, ds) - old) < 1e-9
    assert abs(old / want - 1 / 0.95) < 1e-9, (old, want)
    assert abs(float(raw[a].iloc[pos]) / float(d["Close"].iloc[pos]) - 1 / 0.9) < 1e-9, \
        "評估日的未還原價與還原價要不同，才驗得到套用時用的是哪一種"
    # 過了財報期限：快照 2020-05-03 的 EPS 只用到 2020-05-15，下一份快照 06-03 以前沒有本益比
    pos3 = int(d.index.searchsorted(pd.Timestamp("2020-05-20")))
    ds3 = d.index[pos3].strftime("%Y%m%d")
    assert "20200515" < ds3 < "20200603", ds3
    assert data.timeline_pe(a, pos3, ds3) is None, "過期的 EPS 不能用"
    assert legacy.timeline_pe(a, pos3, ds3) is not None, "舊做法沒有期限"
    # 未還原收盤缺值：新做法回 None，不是 NaN
    raw_nan = {c: s.copy() for c, s in raw.items()}
    raw_nan[a].iloc[pos] = np.nan
    gap = ResearchData.from_frames(synth_frames(n_stocks=2, n_days=300, seed=41), raw_close=raw_nan,
                                   min_len=1, eps_mode="fixed")
    assert gap.timeline_pe(a, pos, ds) is None
    # 轉虧之後：新做法沒有本益比，舊做法沿用轉虧前的 EPS
    pos2 = int(d.index.searchsorted(pd.Timestamp("2020-09-15")))
    ds2 = d.index[pos2].strftime("%Y%m%d")
    assert data.timeline_pe(x, pos2, ds2) is None
    assert legacy.timeline_pe(x, pos2, ds2) is not None


def test_rows_use_the_timeline_pe():
    """rows(pe=True) 的本益比就是 timeline_pe：虧損股沒有本益比，也就沒有相對同業的折價。"""
    frames = synth_frames(n_stocks=24, n_days=320, seed=43)
    # 兩個產業各 12 檔（同業中位數要 ≥ PEER_MIN_N 檔才算得出來）
    freeze_industry_map({c: {"code": f"0{int(c) % 2 + 1}", "name": f"產業{int(c) % 2}"} for c in frames})
    codes = sorted(frames)
    loss = set(codes[::4])
    snaps = {}
    for t in pd.date_range("2020-06-01", "2021-03-01", freq="MS") + pd.Timedelta(days=2):
        ds = t.strftime("%Y%m%d")
        snaps[ds] = {c: (None if (c in loss and ds >= "20201103") else 10.0 + int(c) % 7) for c in codes}
    write_val_cache(snaps)
    for mode in EPS_MODES:
        data = ResearchData.from_frames(frames, min_len=1, eps_mode=mode)
        date = data.common[-20]
        ds = date.strftime("%Y%m%d")
        cand = data.universe(date, 24, 1.0, mode="pit")
        rows = data.rows(date, cand, pe=True)
        assert rows
        for r in rows:
            assert r["pe_ratio"] == data.timeline_pe(r["stock_id"], r["_pos"], ds)
            if mode == "fixed" and r["stock_id"] in loss:
                assert r["pe_ratio"] is None and r["pe_rel_pct"] is None, r["stock_id"]
        assert sum(1 for r in rows if r["pe_rel_pct"] is not None) >= 12, "同業中位數要算得出來，否則測試是空跑"
        n_loss_pe = sum(1 for r in rows if r["stock_id"] in loss and r["pe_ratio"] is not None)
        assert (n_loss_pe == 0) == (mode == "fixed"), (mode, n_loss_pe)


def test_legacy_mode_matches_the_old_implementation():
    """legacy 必須與第 7 步以前的實作逐位元相同（隨機的虧損、缺快照、缺價：快照裡有沒載入的代號、比資料還早的快照）。"""
    frames = synth_frames(n_stocks=30, n_days=360, seed=47)
    rng = np.random.default_rng(5)
    codes = sorted(frames)
    snaps = {}
    for t in pd.date_range("2019-10-01", "2021-05-01", freq="MS") + pd.Timedelta(days=2):
        if rng.uniform() < 0.25:
            continue                                      # 缺幾個月的快照
        ds = t.strftime("%Y%m%d")
        snaps[ds] = {c: (None if rng.uniform() < 0.2 else float(rng.uniform(-5, 40)))
                     for c in codes + ["9998", "9999"] if rng.uniform() < 0.9}   # 9998/9999 沒有價格
    assert min(snaps) < "20200101", "要有比資料還早的快照（反推時查不到價格）"
    write_val_cache(snaps)
    data = ResearchData.from_frames(frames, min_len=1, eps_mode="legacy")
    ref = old_build(histdata.cached_dates("val"), data.close_on)
    assert data.eps_timeline == ref, "legacy 的時間軸要與舊實作相同"
    n = 0
    for c in codes:
        d = data.enriched[c]
        for pos in range(0, len(d), 7):
            ds = d.index[pos].strftime("%Y%m%d")
            want = old_pe(ref, c, ds, float(d["Close"].iloc[pos]))
            got = data.timeline_pe(c, pos, ds)
            assert got == want, (c, ds, got, want)
            n += want is not None
    assert n > 100, "要有足夠的非空值才算比到"
    # 新做法在同一份資料上確實不同（虧損、期限）
    fixed = ResearchData.from_frames(frames, min_len=1, eps_mode="fixed")
    diff = sum(1 for c in codes for pos in range(0, len(frames[c]), 7)
               if fixed.timeline_pe(c, pos, frames[c].index[pos].strftime("%Y%m%d"))
               != data.timeline_pe(c, pos, frames[c].index[pos].strftime("%Y%m%d")))
    assert diff > 50, diff


def test_load_passes_the_mode_and_coverage_by_date():
    """ResearchData.load 要把 eps_mode 傳下去（研究腳本都走 load）；timeline_covers 照財報期限判斷日期。"""
    frames = synth_frames(n_stocks=3, n_days=300, seed=53)
    codes = sorted(frames)

    class _Snap:
        def pool(self, n=0):
            return codes

        def history(self, cs, period="5y"):
            return {c: frames[c] for c in cs}

    for mode in EPS_MODES:
        assert ResearchData.load(_Snap(), min_len=1, eps_mode=mode).eps_mode == mode
    write_val_cache({"20200103": {codes[0]: 10.0, "9999": None}, "20200603": {codes[0]: 10.0}})
    fixed = ResearchData.from_frames(frames, min_len=1)
    legacy = ResearchData.from_frames(frames, min_len=1, eps_mode="legacy")
    for ds, want_fixed, want_legacy in (("20200102", False, False), ("20200103", True, True),
                                        ("20200331", True, True), ("20200401", False, True),
                                        ("20200602", False, True), ("20200603", True, True),
                                        ("20200814", True, True), ("20200815", False, True)):
        assert fixed.timeline_covers(ds) == want_fixed, ("fixed", ds)
        assert legacy.timeline_covers(ds) == want_legacy, ("legacy", ds)
    assert fixed.eps_codes() == 1, "只記了虧損（沒載入）的代號不算有 EPS"
    assert len(fixed.eps_timeline) == 2


def test_ledger_drops_the_flag_when_it_does_nothing():
    frames = synth_frames(n_stocks=2, n_days=280, seed=3)
    yahoo = ResearchData.from_frames(frames)

    class _Official:
        official = True

        def delisted(self, market="listed"):
            return {}
    official = ResearchData.from_frames(frames, snap=_Official())
    assert ledger_drop(yahoo) == ("snapshot",)
    assert ledger_drop(yahoo, uses_pe=False) == ("snapshot", "eps_timeline")
    assert ledger_drop(official) == ("snapshot", "eps_timeline")


def test_prefetch_rolls_forward_to_a_trading_day():
    """
    prefetch_histdata 原本只抓每月 3 號；那天不是交易日就整個月沒有估值快照（49 個月缺了 17 個）。
    現在往後找第一個抓得到的交易日：跳過週末、不跨月、快取裡有就不連網。
    """
    import prefetch_histdata as ph
    calls, ok_days = [], set()

    def fake(ds):
        calls.append(ds)
        return {"1101": {"pe": 10.0, "dy": None, "pb": None}} if ds in ok_days else None

    ok_days.add("20240805")                                   # 2024-08-03 是週六
    assert ph.fetch_month_valuation("20240803", fetch=fake, have=set())[0] == "20240805"
    assert calls == ["20240805"], "週末不打 API"
    calls.clear(); ok_days.clear(); ok_days.add("20241004")   # 2024-10-03 颱風停市
    assert ph.fetch_month_valuation("20241003", fetch=fake, have=set())[0] == "20241004"
    assert calls == ["20241003", "20241004"]
    calls.clear(); ok_days.clear(); ok_days.add("20241007")   # 快取裡已經有一份
    assert ph.fetch_month_valuation("20241003", fetch=fake, have={"20241007"})[0] == "20241007"
    assert calls == ["20241007"], "快取有就不再往前試"
    calls.clear(); ok_days.clear()                             # 整段都抓不到：不跨到下個月
    assert ph.fetch_month_valuation("20240927", fetch=fake, have=set()) == (None, None)
    assert calls == ["20240927", "20240930"], calls


def test_mode_validation_and_output_note():
    frames = synth_frames(n_stocks=2, n_days=280, seed=3)
    try:
        ResearchData.from_frames(frames, eps_mode="new")
    except ValueError:
        pass
    else:
        raise AssertionError("eps_mode 只能是 fixed／legacy")
    assert eps_note(ResearchData.from_frames(frames)) == {"eps_timeline": "fixed"}
    assert eps_note(ResearchData.from_frames(frames, eps_mode="legacy")) == {"eps_timeline": "legacy"}

    class _Official:
        official = True

        def delisted(self, market="listed"):
            return {}
    assert eps_note(ResearchData.from_frames(frames, snap=_Official())) == {}, \
        "官方快照不用 EPS 時間軸，輸出不多欄位"


def main():
    tests = [v for k, v in globals().items() if k.startswith("test_") and callable(v)]
    failed = 0
    try:
        for t in tests:
            try:
                t()
                print(f"  ✅ {t.__name__}")
            except Exception:
                failed += 1
                print(f"  ❌ {t.__name__}")
                traceback.print_exc()
    finally:
        freeze_cache(None)
        shutil.rmtree(TMP, ignore_errors=True)
    print(f"\n{len(tests) - failed}/{len(tests)} 通過")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
