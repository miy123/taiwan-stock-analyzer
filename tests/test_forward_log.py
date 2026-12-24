"""
向前紀錄（services/forward_log）的測試。暫存檔、合成價格，不連網、不碰專案的 forward_log.jsonl。

    python3 -B tests/test_forward_log.py

每一項都是向前紀錄最容易出錯、而且出錯也看不出來的地方：
  1. 持有期報酬與回測同一個定義：隔天開盤買、第 h 天之後的開盤賣、停牌順延、沒到期不算
  2. 訊號日：週末掃描對到週五、盤中掃描對到當天（買進在隔天）
  3. 同一天掃好幾次只取最早一筆；別的協定版本不混進來；統計只用不重疊的期間
  4. 選股條件取協定的，不是使用者畫面上的；掃描太少檔不記
  5. 回測標準差的估法穩定（不會推出 268% 這種數字）；示警線照協定算
  6. 紀錄的雜湊鏈與試驗紀錄簿同一個實作，改一筆就抓得到
"""

import json
import math
import os
import sys
import tempfile
import traceback
from datetime import datetime, timezone, timedelta
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import services.forward_log as fl                                  # noqa: E402
import services.strategies as strategies                           # noqa: E402
from services import trial_ledger as tl                            # noqa: E402

TPE = timezone(timedelta(hours=8))


def frames(n=40, start="2027-01-04", halts=None, codes=("A", "B", "C", "P", "0050")):
    """每檔開盤＝100+i（i 是第幾天）、收盤＝開盤+0.5；halts={代號: [第幾天]} 那幾天量 0。"""
    idx = pd.bdate_range(start, periods=n)
    out = {}
    for k, c in enumerate(codes):
        o = np.arange(n, dtype=float) + 100 + 10 * k
        v = np.full(n, 1000.0)
        for i in (halts or {}).get(c, []):
            v[i] = 0
        out[c] = pd.DataFrame({"Open": o, "Close": o + 0.5, "Volume": v}, index=idx)
    return out


def entry(ts, picks=None, pool=("A", "B", "C", "P"), pid=None):
    return {"kind": "forward_picks", "ts": ts, "source": "test",
            "protocol": {"version": 1, "id": pid or fl.protocol_id()},
            "data_date": ts[:10], "pool": list(pool),
            "picks": picks or {k: [{"code": "A", "rank": 1}, {"code": "B", "rank": 2}]
                               for k in fl.PROTOCOL["strategies"]}}


def close(a, b, eps=1e-9, what=""):
    assert a is not None and b is not None and abs(a - b) <= eps, f"{what}: {a} vs {b}"


# ── 1 持有期報酬 ────────────────────────────────────────────────────────────

def test_holding_return_definition():
    d = fl.market_data(frames())
    # 第 2 天訊號 → 第 3 天開盤 103 買、第 2+5+1=8 天開盤 108 賣
    close(fl.holding_return(d, "A", 2, 5), (108 / 103 - 1) * 100, what="隔天開盤買、第 h 天之後開盤賣")
    # 與引擎逐位元相同
    close(fl.holding_return(d, "B", 2, 5),
          d.forward_returns({"stock_id": "B"}, 2, [5], execution="next_open", calendar="market")[5],
          eps=0, what="就是引擎的 forward_returns")


def test_halt_rolls_forward():
    d = fl.market_data(frames(halts={"A": [3, 8]}))
    # 進場日（第 3 天）停牌 → 第 4 天開盤 104；出場日（第 8 天）停牌 → 第 9 天開盤 109
    close(fl.holding_return(d, "A", 2, 5), (109 / 104 - 1) * 100, what="停牌順延")


def test_not_matured_is_none():
    d = fl.market_data(frames(n=40))
    assert fl.holding_return(d, "A", 30, 8) is not None      # 30+8+1=39 < 40
    assert fl.holding_return(d, "A", 31, 8) is None, "出場那天的開盤還沒有，不能拿最後收盤頂替"
    assert fl.holding_return(d, "ZZZ", 2, 5) is None, "沒有價格"


# ── 2 訊號日 ────────────────────────────────────────────────────────────────

def test_signal_index():
    d = fl.market_data(frames(start="2027-01-04"))           # 週一開始
    assert fl.signal_index(d, "2027-01-04") == 0, "盤中或收盤後掃描：當天就是訊號日"
    assert fl.signal_index(d, "2027-01-09") == 4, "週六掃描對到週五"
    assert fl.signal_index(d, "2027-01-03") == -1, "第一個交易日之前沒有訊號日"


# ── 3 去重、協定、不重疊 ───────────────────────────────────────────────────

def test_dedupe_keeps_earliest():
    es = [entry("2027-01-05T15:00:00+08:00"), entry("2027-01-05T10:00:00+08:00"),
          entry("2027-01-06T10:00:00+08:00")]
    got = fl.signal_dates(es)
    assert [d for d, _ in got] == ["2027-01-05", "2027-01-06"]
    assert got[0][1]["ts"].startswith("2027-01-05T10"), "同一天取最早一筆"


def test_nonoverlap_chain():
    assert fl.nonoverlap_chain([0, 2, 5, 6, 10, 11, 15], 5) == [0, 2, 4, 6]


def test_evaluate_end_to_end():
    d = fl.market_data(frames(n=120))
    es = [entry("2027-01-05T15:00:00+08:00"),                 # si=1
          entry("2027-01-05T09:00:00+08:00", pool=("A",)),    # 同一天較早 → 用這筆
          entry("2027-01-12T15:00:00+08:00"),                 # si=6，與上一筆相隔 5 日
          entry("2027-02-15T15:00:00+08:00"),                 # si=31
          entry("2027-01-07T15:00:00+08:00", pid="other")]    # 別的協定：不算
    res = fl.evaluate(es, d, bt=None)
    assert res["n_records"] == 4 and res["n_other_protocol"] == 1
    assert res["n_signal_dates"] == 3
    r0 = res["records"][0]
    assert r0["ts"].startswith("2027-01-05T09"), "同一天取最早一筆"
    h20 = r0["results"][20]
    close(h20["trend"]["ret"], np.mean([fl.holding_return(d, c, 1, 20) for c in ("A", "B")]))
    close(h20["pool"]["ret"], fl.holding_return(d, "A", 1, 20), what="這一筆的股票池只有 A")
    s = res["stats"]["trend|h20|pool"]
    # 訊號日位置 1、6、31：相隔 ≥20 的鏈是 1、31
    assert s["n"] == 2, s
    # 只有 61 天資料時，訊號日 1 的 60 日（要到第 62 天開盤）還沒到期
    short = fl.evaluate(es[:2], fl.market_data(frames(n=62)), bt=None)
    assert 60 not in short["records"][0]["results"] and 20 in short["records"][0]["results"]


# ── 4 選股條件 ──────────────────────────────────────────────────────────────

def _rows(n=600):
    rows = []
    for i in range(n):
        rows.append({"stock_id": f"{1000 + i}", "turnover": 1e8 if i % 3 else 1e7,
                     "exchange": "TPEX" if i % 5 == 0 else "TWSE", "trend_score": float(i % 100)})
    return rows


def test_picks_use_protocol_not_user():
    seen = {}
    old = strategies.select

    def fake(sdef, pool, ctx):
        seen.setdefault("pool", [r["stock_id"] for r in pool])
        seen.setdefault("ctx", ctx)
        return sorted(pool, key=lambda r: -r["trend_score"])

    strategies.select = fake
    try:
        pool, picks = fl.picks_from_rows(_rows())
    finally:
        strategies.select = old
    rows = {r["stock_id"]: r for r in _rows()}
    assert all(rows[c]["turnover"] >= fl.PROTOCOL["min_turnover"] for c in pool), "流動性門檻取協定的"
    assert all(rows[c]["exchange"] != "TPEX" for c in pool), "排除上櫃"
    assert seen["ctx"]["health_bar"] is None and seen["ctx"]["pe_bar"] is None, "不加體質／估值門檻"
    assert set(picks) == set(fl.PROTOCOL["strategies"])
    assert all(len(v) == fl.PROTOCOL["topn"] for v in picks.values())


def test_refuses_partial_scan():
    for rows, dd in ((_rows(100), "2027-01-05"), (_rows(), None)):
        try:
            fl.build_entry(rows, dd, "test")
        except ValueError:
            continue
        raise AssertionError("半套掃描或沒有資料日期不能記")


# ── 5 回測標準差與示警線 ───────────────────────────────────────────────────

def test_backtest_sigma_stable():
    bt = json.loads((ROOT / "strategy_comparison.json").read_text(encoding="utf-8"))
    for k in fl.PROTOCOL["strategies"]:
        for h in fl.PROTOCOL["horizons"]:
            s = fl.backtest_sigma(bt["strategies"][k][f"h{h}"], h)
            assert s is not None and 1 < s < 30, f"{k} h{h} 的標準差 {s} 不合理"
    cell = {"excess": 2.0, "t": 2.0, "t_crit": 2.45, "periods": 600}
    close(fl.backtest_sigma(cell, 60), 1.0 * (2.45 / 1.96) * math.sqrt(10),
          what="|平均|/|t|×(t_crit/1.96)×√(期數/h)：Newey-West 低估的標準誤要按校準門檻放大")
    assert fl.backtest_sigma({"excess": 1.0, "t": 0, "t_crit": 2, "periods": 10}, 5) is None


def test_alarm_rule():
    cell = {"excess": 3.0, "t": 2.0, "t_crit": 1.96, "periods": 400}   # σ = 1.5×√(400/20)=6.708
    sig = fl.backtest_sigma(cell, 20)
    bound4 = 3.0 - 1.645 * sig / 2
    r = fl.summarize([bound4 - 0.01] * 4, cell, 20)
    assert r["alarm"] is True and abs(r["alarm_bound"] - round(bound4, 2)) < 0.006, r
    assert fl.summarize([bound4 + 0.01] * 4, cell, 20)["alarm"] is False
    assert fl.summarize([-50.0], cell, 20)["alarm"] is None, "期數不足不判斷"
    assert fl.summarize([1, 2, 3], None, 20)["alarm"] is None, "沒有回測就不比"
    need = fl.summarize([], cell, 20)["periods_needed"]
    assert need == math.ceil(((1.645 + 0.842) * sig / 3.0) ** 2)
    assert fl.summarize([], dict(cell, excess=-3.0, t=-2.0), 20)["periods_needed"] is None


# ── 6 雜湊鏈 ────────────────────────────────────────────────────────────────

def test_chain_and_tamper():
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "fwd.jsonl"
        for ts in ("2027-01-05T15:00:00+08:00", "2027-01-06T15:00:00+08:00"):
            tl.append_entry(entry(ts), path)
        ok, probs = tl.verify(path)
        assert ok, probs
        assert [e["seq"] for e in fl.load(path)] == [0, 1]
        lines = path.read_text(encoding="utf-8").splitlines()
        lines[0] = lines[0].replace('"A"', '"Z"', 1)
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        ok, probs = tl.verify(path)
        assert not ok and any("被改過" in p for p in probs), probs


def test_protocol_id_changes_with_protocol():
    p2 = json.loads(json.dumps(fl.PROTOCOL))
    p2["topn"] = 20
    assert fl.protocol_id(p2) != fl.protocol_id()


def test_status():
    from datetime import date
    st = fl.status([], today=date(2027, 1, 10))
    assert st["n"] == 0 and st["days_since"] is None and not st["today_done"]
    es = [entry("2027-01-05T15:00:00+08:00"), entry("2027-01-05T09:00:00+08:00"),
          entry("2027-01-08T10:00:00+08:00")]
    st = fl.status(es, today=date(2027, 1, 10))
    assert (st["n"], st["signal_dates"], st["days_since"], st["today_done"]) == (3, 2, 2, False), st
    assert fl.status(es, today=date(2027, 1, 8))["today_done"], "今天記過就不再出現按鈕"


def main():
    tests = [v for k, v in globals().items() if k.startswith("test_") and callable(v)]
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
