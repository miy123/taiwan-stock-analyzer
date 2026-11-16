"""
證交所官方行情（services/twse_history.py）的測試。不用 pytest、不連網：

    python3 -B tests/test_twse_history.py

每一項都是「壞掉就會讓還原價或生存者樣本出錯」的性質：
  1. 解析：千分位、'--'、漲跌欄的 HTML；成交量大於 0 但沒有收盤價（只有零股）當作沒成交
  2. 公司行動：參考價 ÷ 前收盤；除權息用減除股利參考價（現金增資不還原）；同一天同一張表兩筆不同數字報錯
  3. 還原：除息前的價格乘上因子、最後一天＝原始價；停牌補平盤（還原價持平、量 0）；
     事件日當天沒成交時原始價顯示參考價；沒有紀錄的跳動（超過漲跌幅）要估出來
  4. 漲跌幅 2015-06-01 起 7% → 10%；新上市前 5 天不找跳動
  5. 交易日曆、民國日期、斷點續抓用的路徑與原子寫入
  6. 建官方快照（price_snapshot.build_official）：格式與 Yahoo 快照相同、下市日、官方本益比、
     指數、產業別（查不到的用代號前兩碼；2007-07-02 以前用當年的總類）、期間視窗錨在截止日、
     預設快照依截止日、月份檔只可信到一半或減資表有佔位列就不建、檔案雜湊；研究引擎讀得進去
"""

import datetime as dt
import json
import math
import shutil
import sys
import tempfile
import traceback
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from services import twse_history as th  # noqa: E402

TMP = Path(tempfile.mkdtemp(prefix="twse_test_"))
FIELDS = ["證券代號", "證券名稱", "成交股數", "成交筆數", "成交金額", "開盤價", "最高價", "最低價",
          "收盤價", "漲跌(+/-)", "漲跌價差", "最後揭示買價", "最後揭示買量", "最後揭示賣價",
          "最後揭示賣量", "本益比"]


X, UP, DN = "<p>X</p>", "<p style= color:red>+</p>", "<p style= color:green>-</p>"


def _row(code, o, h, l, c, vol=1000, pe="10.00", sign=X, change=0.0, bid=None, ask=None):
    f = (lambda x: "--" if x is None else f"{x:,.2f}")
    return [code, "名稱" + code, f"{vol:,}", "3", f"{(vol * (c or 0)):,.0f}", f(o), f(h), f(l), f(c),
            sign, f"{change:.2f}", f(bid), "", f(ask), "", pe]


def _quotes(table):
    """
    {date: [(code, o, h, l, c, vol[, sign, change[, bid, ask]])]} → load_quotes 的長表格式。
    漲跌欄照證交所的語意自動給：前一個交易日有成交、今天也有成交 → +／−／平盤，漲跌價差＝收盤 − 昨收
    （代表「參考價就是昨收、沒有事件」）；前一天停止買賣或沒成交 → X。事件日要自己標 X。
    """
    rows, last = [], {}
    dates = sorted(table)
    for d in pd.bdate_range(dates[0], dates[-1]):          # 測試的日曆都是 bdate_range
        if d not in table:
            for code in list(last):
                last[code] = None                          # 整天不在表上＝停止買賣：下次成交就是 X
            continue
        data = []
        for it in table[d]:
            code, o, h, l, c, vol = it[:6]
            kw = {}
            if len(it) > 6:
                kw.update(sign=it[6], change=it[7])
            if len(it) > 8:
                kw.update(bid=it[8], ask=it[9])
            if "sign" not in kw:
                prev = last.get(code)
                if c is None:
                    kw.update(sign="", change=0.0)
                elif prev is None:
                    kw.update(sign=X, change=0.0)
                else:
                    kw.update(sign=UP if c > prev else DN if c < prev else "", change=abs(c - prev))
            data.append(_row(code, o, h, l, c, vol, **kw))
        seen = set()
        for it in table[d]:
            seen.add(it[0])
            last[it[0]] = it[4] if it[4] is not None else None
        for code in list(last):
            if code not in seen:
                last[code] = None                 # 停止買賣：下次成交就是 X
        rec = {"date": d, "fields": FIELDS, "data": data}
        for r in th.parse_day(rec):
            r["date"] = pd.Timestamp(d)
            rows.append(r)
    df = pd.DataFrame(rows)
    for k in ("volume", "value", "trades"):
        df[k] = df[k].fillna(0.0)
    return df


def _actions(rows):
    """[(kind, code, date, pre, ref)] → load_actions 的格式。"""
    df = pd.DataFrame([{"code": c, "date": pd.Timestamp(d), "kind": k, "pre_close": p, "ref": r,
                        "note": ""} for k, c, d, p, r in rows],
                      columns=["code", "date", "kind", "pre_close", "ref", "note"])
    df["factor"] = df["ref"] / df["pre_close"]
    return df


def _cal(n, start="2010-01-04"):
    return list(pd.bdate_range(start, periods=n))


# ════════════════════════════════════════════════════════════════════════
# 1. 解析
# ════════════════════════════════════════════════════════════════════════

def test_parse_day():
    rec = {"date": "2005-12-01", "fields": FIELDS, "data": [
        ["2330", "台積電", "35,000,123", "9,876", "1,950,000,000", "55.50", "56.00", "55.00", "55.80",
         "<p style= color:green>-</p>", "0.20", "", "", "", "", "12.34"],
        ["1475", "業旺", "1", "1", "18", "--", "--", "--", "--", "<p> </p>", "0.00", "", "", "", "", "0.00"],
        ["0050", "元大台灣50", "1,000", "1", "50,000", "50.00", "50.00", "50.00", "50.00", "<p>X</p>",
         "0.00", "", "", "", "", "0.00"],
        ["2891A", "中信特", "1,000", "1", "43,500", "43.50", "43.50", "43.50", "43.50", "<p>X</p>",
         "0.00", "", "", "", "", "0.00"],
    ]}
    rows = th.parse_day(rec)
    assert [r["code"] for r in rows] == ["2330", "1475"], "只收 4 位數、不以 0 開頭的代號"
    a, b = rows
    assert a["volume"] == 35000123 and a["value"] == 1950000000 and a["close"] == 55.8
    assert a["sign"] == "-" and a["pe"] == 12.34
    assert math.isnan(b["close"]) and b["volume"] == 1, "只有零股的那天：有量、沒有收盤價"
    etf = th.parse_day(rec, code_re=None)
    assert [r["code"] for r in etf] == ["2330", "1475", "0050", "2891A"]
    assert etf[2]["sign"] == "X"
    bad = {"date": "x", "fields": FIELDS[:5], "data": []}
    try:
        th.parse_day(bad)
        raise AssertionError("欄位不齊要報錯，不能默默少欄")
    except ValueError:
        pass


def test_roc_dates_and_months():
    assert th.roc_date(" 93/02/02") == dt.date(2004, 2, 2)
    assert th.roc_date("093年01月13日") == dt.date(2004, 1, 13)
    assert th.roc_date("115/10/21") == dt.date(2026, 10, 21)
    assert th.months(dt.date(2004, 11, 30), dt.date(2005, 1, 1)) == ["200411", "200412", "200501"]


# ════════════════════════════════════════════════════════════════════════
# 2~4. 公司行動與還原
# ════════════════════════════════════════════════════════════════════════

def test_ex_dividend_adjusts_history_only():
    cal = _cal(6)
    q = _quotes({cal[0]: [("1101", 100, 101, 99, 100, 1000)],
                 cal[1]: [("1101", 100, 101, 99, 100, 1000)],
                 cal[2]: [("1101", 95, 97, 94, 96, 1000, X, 0.0)],   # 除息日：參考價 95
                 cal[3]: [("1101", 96, 97, 95, 96, 1000)],
                 cal[4]: [("1101", 96, 97, 95, 97, 1000)],
                 cal[5]: [("1101", 97, 98, 96, 98, 1000)]})
    a = _actions([("twt49u", "1101", cal[2], 100.0, 95.0)])
    long, applied, jumps = th.adjust(q, a, cal)
    adj = long.set_index("date")["adj_close"]
    assert abs(adj[cal[1]] - 95.0) < 1e-9 and abs(adj[cal[0]] - 95.0) < 1e-9
    assert abs(adj[cal[5]] - 98.0) < 1e-12, "最後一天的還原價＝原始價"
    assert abs(adj[cal[2]] / adj[cal[1]] - 96 / 95) < 1e-12, "除息日報酬＝收盤 ÷ 參考價"
    assert list(long["close"]) == [100, 100, 96, 96, 97, 98], "原始價不動"
    assert jumps.empty and len(applied) == 1


def test_halt_flat_bars_and_ex_date_without_trade():
    cal = _cal(7)
    q = _quotes({cal[0]: [("2002", 50, 51, 49, 50, 1000)],
                 cal[1]: [("2002", 50, 51, 49, 50, 1000)],
                 cal[2]: [("2002", None, None, None, None, 0)],   # 有列、沒成交
                 # cal[3]：整天沒有這檔（停止買賣），而且是除權日
                 cal[4]: [("2002", 45.5, 46, 45, 45.5, 1000)],
                 cal[5]: [("2002", 45.5, 46, 45, 46, 1000)],
                 cal[6]: [("2002", 46, 46, 45, 46, 1000)]})
    a = _actions([("twt49u", "2002", cal[3], 50.0, 45.0)])
    long, _applied, jumps = th.adjust(q, a, cal)
    t = long.set_index("date")
    assert list(t.index) == cal, "從第一個到最後一個有成交的交易日，每天一列"
    assert t.loc[cal[2], "volume"] == 0 and t.loc[cal[3], "volume"] == 0
    assert abs(t.loc[cal[2], "adj_close"] - t.loc[cal[1], "adj_close"]) < 1e-12, "停牌日還原價持平"
    assert abs(t.loc[cal[3], "adj_close"] - t.loc[cal[1], "adj_close"]) < 1e-12
    assert abs(t.loc[cal[2], "close"] - 50) < 1e-9, "除權前沒成交：原始價沿用前收盤"
    assert abs(t.loc[cal[3], "close"] - 45) < 1e-9, "除權日沒成交：原始價是參考價"
    for k in ("open", "high", "low"):
        assert t.loc[cal[3], k] == t.loc[cal[3], "close"], "停牌日補平盤"
    assert abs(t.loc[cal[4], "adj_close"] / t.loc[cal[1], "adj_close"] - 45.5 / 45) < 1e-12
    assert jumps.empty


def test_odd_lot_only_day_is_not_a_trade():
    cal = _cal(3)
    q = _quotes({cal[0]: [("1475", 10, 10, 10, 10, 1000)],
                 cal[1]: [("1475", None, None, None, None, 999)],    # 只有零股
                 cal[2]: [("1475", 10, 10.2, 10, 10.1, 1000)]})
    long, _a, _j = th.adjust(q, _actions([]), cal)
    t = long.set_index("date")
    assert t.loc[cal[1], "volume"] == 0, "只有零股成交的那天要算停牌（量 0），否則引擎會以為能交易"
    assert t.loc[cal[1], "close"] == 10


def test_unrecorded_reduction_is_estimated():
    cal = _cal(8, start="2009-03-02")
    q = _quotes({cal[0]: [("2348", 2.0, 2.1, 1.9, 2.0, 1000)],
                 cal[1]: [("2348", 2.0, 2.1, 1.9, 2.0, 1000)],
                 # cal[2..4] 停止買賣（減資 60%，2011 年以前沒有官方參考價表）
                 cal[5]: [("2348", 5.1, 5.3, 4.9, 5.2, 1000)],
                 cal[6]: [("2348", 5.2, 5.4, 5.1, 5.3, 1000)],
                 cal[7]: [("2348", 5.3, 5.4, 5.2, 5.4, 1000)]})
    long, applied, jumps = th.adjust(q, _actions([]), cal, first_day=cal[0])
    assert len(jumps) == 1, f"沒有紀錄的減資要被找到：{jumps}"
    j = jumps.iloc[0]
    assert j["date"] == cal[5] and abs(j["gap"] - 5.1 / 2.0) < 1e-12 and j["halt_days"] == 3
    adj = long.set_index("date")["adj_close"]
    assert abs(adj[cal[5]] / adj[cal[1]] - 5.2 / 5.1) < 1e-12, "估計的因子假設那一晚報酬為 0（以開盤價為參考價）"
    assert set(applied["kinds"]) == {"estimated"}


def test_exchange_reference_on_signed_days():
    """
    漲跌欄是 +／−／平盤的日子，證交所是拿當天參考價算漲跌：參考價＝收盤 − 漲跌價差，是精確的。
      · 雞蛋水餃股跳一檔（0.13 → 0.12 超過 7%）：參考價就是前收盤，不是事件；
      · 颱風停市那幾天的除權沒有進除權息表：參考價 74 ≠ 前收盤 103 → 因子 74/103（精確，不用開盤價估）；
      · 中間有「有列但沒成交」的日子，參考價本來就會漂移 → 不判斷。
    """
    up, dn = UP, DN
    cal = _cal(6, start="2004-08-16")
    q = _quotes({cal[0]: [("2525", .13, .13, .13, .13, 1000, dn, 0.0), ("2495", 103, 103, 103, 103, 1000, up, 0.0),
                          ("1308", 20.0, 20.1, 19.9, 20.0, 1000, up, 0.0)],
                 cal[1]: [("2525", .12, .12, .12, .12, 1000, dn, 0.01), ("2495", 78.5, 78.5, 78.5, 78.5, 1000, up, 4.5),
                          ("1308", 19.6, 19.7, 19.5, 19.7, 1000, up, 0.2)],      # 參考價 19.5：漏了 0.5 元的現金股利
                 cal[2]: [("2525", .12, .12, .12, .12, 1000, "", 0.0), ("2495", 79.0, 79.0, 79.0, 79.0, 1000, up, 0.5)],
                 cal[3]: [("2525", None, None, None, None, 0, "", 0.0), ("2495", 79.0, 79.0, 79.0, 79.0, 1000, "", 0.0)],
                 cal[4]: [("2525", .10, .10, .10, .10, 1000, dn, 0.01), ("2495", 79.0, 79.0, 79.0, 79.0, 1000, "", 0.0)],
                 cal[5]: [("2525", .10, .10, .10, .10, 1000, "", 0.0), ("2495", 79.0, 79.0, 79.0, 79.0, 1000, "", 0.0)]})
    long, applied, jumps = th.adjust(q, _actions([]), cal, first_day=cal[0])
    assert sorted(jumps["code"]) == ["1308", "2495"], jumps
    j = jumps[jumps.code == "2495"].iloc[0]
    assert j["method"] == "exchange_reference" and abs(j["gap"] - 74.0 / 103.0) < 1e-12
    j = jumps[jumps.code == "1308"].iloc[0]
    assert j["method"] == "exchange_reference" and abs(j["gap"] - 19.5 / 20.0) < 1e-12, \
        "差幾檔（0.5 元＝10 檔）的小事件也要抓到，容許誤差只有一檔"
    adj = long[long.code == "2495"].set_index("date")["adj_close"]
    assert abs(adj[cal[1]] / adj[cal[0]] - 78.5 / 74.0) < 1e-12, "那天的報酬＝收盤 ÷ 證交所參考價"


def test_rights_day_band_uses_theoretical_reference():
    """
    現金增資除權日：證交所不調開盤基準，跌停改用理論參考價 × 0.93（1805 在 2012-12-13 的實例）。
    開在 14.0（前收盤 15.3 的跌停 14.23 之下）是正常交易，不是漏記的事件；還原時不還原現金增資。
    """
    cal = _cal(3, start="2012-12-12")
    q = _quotes({cal[0]: [("1805", 15.25, 15.35, 15.2, 15.3, 1000)],
                 cal[1]: [("1805", 14.0, 14.45, 13.6, 14.45, 1000, X, 0.0)],
                 cal[2]: [("1805", 14.45, 14.45, 14.0, 14.05, 1000)]})
    for theory in (13.5, 8.0):            # 8.0：理論參考價差很多時，已知因子仍要用實際的（不是理論的）
        a = _actions([("twt49u", "1805", cal[1], 15.3, 15.3)]).assign(ref_theory=theory)
        a["factor_theory"] = a["ref_theory"] / a["pre_close"]
        long, _ap, jumps = th.adjust(q, a, cal, first_day=cal[0])
        assert jumps.empty, (theory, jumps)
        adj = long.set_index("date")["adj_close"]
        assert abs(adj[cal[1]] / adj[cal[0]] - 14.45 / 15.3) < 1e-12, "不參與現增：那天的跌幅是真的"
        assert abs(adj[cal[2]] / adj[cal[1]] - 14.05 / 14.45) < 1e-12, "隔天照常，不能再冒出一個事件"
    _l, _a, jumps = th.adjust(q, _actions([("twt49u", "1805", cal[1], 15.3, 15.3)]), cal, first_day=cal[0])
    assert len(jumps) == 1, "沒有理論參考價時，14.0 確實超出跌停"


def test_estimate_is_clamped_into_the_feasible_band():
    """
    沒有參考價的 X 日：參考價一定在〔最高 ÷ 1.07, 最低 ÷ 0.93〕裡面。開盤 5.0、之後鎖漲停到 5.35：
    參考價至少 5.35 ÷ 1.07 ＝ 5.0 → 估 5.0；若開盤 4.9（低於下界 5.0）就夾到 5.0。
    """
    cal = _cal(6, start="2009-03-02")
    for o_, want in ((5.0, 5.0), (4.9, 5.35 / 1.07)):
        q = _quotes({cal[0]: [("2348", 2.0, 2.0, 2.0, 2.0, 1000)],
                     cal[3]: [("2348", o_, 5.35, o_, 5.35, 1000)],
                     cal[4]: [("2348", 5.35, 5.4, 5.3, 5.35, 1000)],
                     cal[5]: [("2348", 5.35, 5.4, 5.3, 5.35, 1000)]})
        _l, _a, jumps = th.adjust(q, _actions([]), cal, first_day=cal[0])
        assert len(jumps) == 1 and jumps.iloc[0]["method"] == "open_clamped"
        assert abs(jumps.iloc[0]["gap"] - want / 2.0) < 1e-12, (o_, jumps.iloc[0]["gap"])


def test_locked_limit_days_use_the_limit_price():
    """
    一價到底、只剩單邊掛單＝鎖在漲停或跌停：參考價是漲停價 ÷ 1.07（只剩買單）或跌停價 ÷ 0.93（只剩賣單）。
    用開盤價會剛好差一個漲跌幅（華碩 2010-06-24 分割和碩後復牌，240.5 一價到底、只剩買單：參考價 225）。
    兩邊都有掛單（沒鎖住）就照開盤價夾。
    """
    cal = _cal(6, start="2010-06-18")
    base = [("2357", 50.4, 50.6, 50.2, 50.4, 1000)]
    for bid, ask, want, how in ((240.5, None, 240.5 / 1.07, "locked_limit_up"),
                                (None, 240.5, 240.5 / 0.93, "locked_limit_down"),
                                (240.0, 241.0, 240.5, "open_clamped")):
        q = _quotes({cal[0]: base, cal[1]: base,
                     cal[4]: [("2357", 240.5, 240.5, 240.5, 240.5, 1000, X, 0.0, bid, ask)],
                     cal[5]: [("2357", 241, 243, 240, 242, 1000)]})
        _l, _a, jumps = th.adjust(q, _actions([]), cal, first_day=cal[0])
        assert len(jumps) == 1 and jumps.iloc[0]["method"] == how, (how, jumps)
        assert abs(jumps.iloc[0]["gap"] - want / 50.4) < 1e-12, (how, jumps.iloc[0]["gap"], want / 50.4)


def test_drift_only_on_days_with_a_book():
    """
    沒成交但有掛單的日子，參考價會跟著最後揭示價再移一個漲跌幅；沒有任何掛單的日子不會。
    友訊 2008-02-14 的實例：停牌最後一天有列、沒成交、沒掛單，隔天開在 +14.75%，框不能放寬到 1.07²。
    """
    cal = _cal(5, start="2008-02-11")
    for bid, expect in ((None, 1), (39.0, 0)):
        q = _quotes({cal[0]: [("2332", 39.65, 39.8, 39.5, 39.65, 1000)],
                     cal[1]: [("2332", None, None, None, None, 0, "", 0.0, bid, None)],
                     cal[2]: [("2332", 45.5, 45.5, 45.5, 45.5, 1000, X, 0.0, 45.5, None)],
                     cal[3]: [("2332", 45.5, 46, 45, 45.5, 1000)]})
        _l, _a, jumps = th.adjust(q, _actions([]), cal, first_day=cal[0])
        assert len(jumps) == expect, (bid, jumps)


def test_x_after_normal_day_without_event_is_estimated():
    """前一天正常成交、今天標 X、中間沒有任何日子、表上沒事件：參考價不是昨收，一定漏了事件（颱風停市那幾天的除權）。"""
    cal = _cal(4, start="2004-08-23")
    q = _quotes({cal[0]: [("2884", 21.0, 21.2, 20.8, 21.0, 1000)],
                 cal[1]: [("2884", 20.4, 20.5, 19.8, 19.8, 1000, X, 0.0, 19.8, 19.9)],
                 cal[2]: [("2884", 19.8, 20, 19.6, 19.9, 1000)],
                 cal[3]: [("2884", 19.9, 20, 19.6, 19.9, 1000)]})
    _l, _a, jumps = th.adjust(q, _actions([]), cal, first_day=cal[0])
    assert len(jumps) == 1 and jumps.iloc[0]["date"] == cal[1] and jumps.iloc[0]["method"] == "open_clamped"
    # 同一天若表上有事件（哪怕因子是 1），就不是「沒解釋的 X」
    a = _actions([("twt49u", "2884", cal[1], 21.0, 21.0)])
    _l, _a2, jumps = th.adjust(q, a, cal, first_day=cal[0])
    assert jumps.empty


def test_pending_actions_are_skipped_not_factor_one():
    """減資表的佔位列（價格全是 '-'）不能變成因子 1.0 的官方事件。"""
    cache = TMP / "pending"
    th._write_atomic(th.action_path("twtauu", "2026", cache), {"fields": [
        "恢復買賣日期", "股票代號", "名稱", "停止買賣前收盤價格", "恢復買賣參考價", "漲停價格", "跌停價格",
        "開盤競價基準", "除權參考價", "減資原因"], "data": [
        ["115/11/23", "1808", "潤隆", "-", "-", "-", "-", "-", "--", "退還股款"],
        ["115/11/11", "3041", "揚智", "19.75", "32.91", "36.20", "29.65", "32.90", "--", "彌補虧損"]]})
    a = th.load_actions(cache)
    assert list(a.code) == ["3041"] and list(th.pending_actions(a).code) == ["1808"]
    bad = a.copy(); bad.loc[len(bad)] = {**bad.iloc[0].to_dict(), "code": "1808", "factor": float("nan")}
    try:
        th.combine_actions(bad)
        raise AssertionError("沒有因子的事件不能默默變成 1.0")
    except ValueError:
        pass


def test_stale_period_files_are_refetched():
    """
    月中抓的當月檔案（抓取日 − 1 還沒到期間最後一天）下次重跑要再抓；期間結束後抓的就不用。
    incomplete_for(asof) 要抓到「截止日以前有月份只可信到一半」。
    """
    cache = TMP / "stale"
    th._write_atomic(th.month_path("202610", cache), {"data": [[" 115/10/01", "1"]], "fetched_at": "2026-10-13T20:00:00"})
    th._write_atomic(th.month_path("202609", cache), {"data": [[" 115/09/30", "1"]], "fetched_at": "2026-10-13T20:00:00"})
    th._write_atomic(th.action_path("twt49u", "202610", cache), {"fields": [], "data": [], "fetched_at": "2026-10-13T20:00:00"})
    assert th.is_stale(th.month_path("202610", cache), "202610") and not th.is_stale(th.month_path("202609", cache), "202609")
    assert th.trusted_through(th.month_path("202610", cache)) == dt.date(2026, 10, 12)
    inc = th.incomplete_for(dt.date(2026, 10, 20), cache)
    assert ("month/202610", "2026-10-12") in inc and ("twt49u/202610", "2026-10-12") in inc
    assert not any(k == "month/202609" for k, _ in inc)
    keys = {k for k, _ in th.incomplete_for(dt.date(2026, 10, 12), cache)}
    assert "month/202610" not in keys and "twt49u/202610" not in keys, "可信到截止日就算完整"

    class _Fake:                                  # 不連網：記下抓了哪些 URL
        urls, n_requests = [], 0
        log = staticmethod(lambda *_: None)

        def get_json(self, url):
            self.urls.append(url)
            if "MI_INDEX" in url:                 # 逐日行情：回一張正常的個股表
                return {"stat": "OK", "tables": [{"fields": FIELDS, "data": [_row("2330", 1, 1, 1, 1)]}]}
            return {"stat": "OK", "fields": ["日期"], "data": [[" 115/10/01", "1"], [" 115/10/31", "1"]]}
    f = _Fake()
    assert th.fetch_month(f, "202610", cache) == "ok" and th.fetch_month(f, "202609", cache) == "cached"
    assert len(f.urls) == 1 and "20261001" in f.urls[0]
    assert th.fetch_action(f, "twt49u", "202610", dt.date(2026, 10, 1), dt.date(2026, 10, 31), cache) == "ok"
    today = dt.date.today()
    assert th.fetch_day(f, today, cache) == "nodata", "當天還沒收盤不能抓"
    assert not th.daily_path(today, cache).exists() and not any("MI_INDEX" in u for u in f.urls)
    assert th.fetch_day(f, today - dt.timedelta(days=1), cache) == "ok" and th.daily_path(today - dt.timedelta(days=1), cache).exists()


def test_limit_widening_and_new_listing():
    # 停牌一天後開在 +8%：2015-06-01 之前超過 7% 限制 → 漏掉的事件；之後在 10% 限制內 → 正常交易
    for start, expect in (("2015-05-15", 1), ("2015-06-08", 0)):
        cal = _cal(8, start=start)
        assert (cal[7] < pd.Timestamp(th.LIMIT_WIDEN_DATE)) == bool(expect)
        rows = {d: [("2330", 100, 100, 100, 100, 1000)] for d in cal[:6]}
        rows[cal[7]] = [("2330", 108, 108, 108, 108, 1000)]         # cal[6] 停止買賣 → cal[7] 自動是 X
        _l, _a, jumps = th.adjust(_quotes(rows), _actions([]), cal, first_day=cal[0])
        assert len(jumps) == expect, (start, jumps)
    # 新上市（第一次出現晚於資料起點）：前 5 天不設漲跌幅，不算跳動
    cal = _cal(8, start="2016-01-04")
    rows = {cal[0]: [("6666", 50, 50, 50, 50, 1000)], cal[1]: [("6666", 70, 70, 70, 70, 1000, X, 0.0)]}
    rows.update({d: [("6666", 70, 70, 70, 70, 1000)] for d in cal[2:]})
    _l, _a, jumps = th.adjust(_quotes(rows), _actions([]), cal, first_day=pd.Timestamp("2004-02-11"))
    assert jumps.empty
    # 資料起點就已上市的不算新上市
    _l, _a, jumps = th.adjust(_quotes(rows), _actions([]), cal, first_day=cal[0])
    assert len(jumps) == 1


def test_actions_use_trading_reference():
    """
    除權息用「減除股利參考價」：現金增資的認購權證交所不調開盤基準（市場照舊價交易），
    照理論參考價還原會憑空多一次大漲（6225 在 2026-08-18 的實例）。減資表的「除權參考價」同理不用。
    """
    cache = TMP / "acts"
    th._write_atomic(th.action_path("twt49u", "202608", cache), {"fields": [
        "資料日期", "股票代號", "股票名稱", "除權息前收盤價", "除權息參考價", "權值+息值", "權/息",
        "漲停價格", "跌停價格", "開盤競價基準", "減除股利參考價"], "data": [
        ["115年08月18日", "6225", "天瀚", "44.40", "30.04", "14.36", "權", "48.80", "40.00", "44.40", "44.40"],
        ["115年08月20日", "2396", "精碟", "19.70", "15.55", "4.15", "權息", "17.70", "14.50", "16.10", "16.06"],
        ["115年08月21日", "1101", "台泥", "40.00", "38.50", "1.50", "息", "42.35", "34.65", "38.50", "38.50"]]})
    th._write_atomic(th.action_path("twtauu", "2015", cache), {"fields": [
        "恢復買賣日期", "股票代號", "名稱", "停止買賣前收盤價格", "恢復買賣參考價", "漲停價格", "跌停價格",
        "開盤競價基準", "除權參考價", "減資原因"], "data": [
        ["104/03/20", "3536", "誠創", "6.58", "13.33", "14.25", "12.15", "13.35", "13.06", "彌補虧損"],
        ["104/03/20", "3536", "誠創", "6.58", "13.33", "14.25", "12.15", "13.35", "13.06", "彌補虧損"]]})
    a = th.load_actions(cache).set_index("code")
    assert a.loc["6225", "factor"] == 1.0, "現金增資：市場不調參考價，不還原"
    assert abs(a.loc["2396", "factor"] - 16.06 / 19.70) < 1e-12, "權息：只扣股利的部分"
    assert abs(a.loc["1101", "factor"] - 38.50 / 40.00) < 1e-12
    assert abs(a.loc["3536", "factor"] - 13.33 / 6.58) < 1e-12, "減資同時現增：用恢復買賣參考價"
    assert (a.index == "3536").sum() == 1, "同一筆重複列只留一筆"
    cal = _cal(4, start="2012-03-01")
    q = _quotes({cal[0]: [("3018", 17.5, 17.5, 17.5, 17.5, 1000)],
                 cal[2]: [("3018", 25.0, 25.2, 24.8, 25.1, 1000)],
                 cal[3]: [("3018", 25.1, 25.2, 25.0, 25.1, 1000)]})
    long, _ap, jumps = th.adjust(q, _actions([("twtauu", "3018", cal[2], 17.5, 25.0)]), cal)
    adj = long.set_index("date")["adj_close"]
    assert abs(adj[cal[2]] / adj[cal[0]] - 25.1 / 25.0) < 1e-12 and jumps.empty
    clash = _actions([("twt49u", "1101", cal[2], 40.0, 38.5), ("twt49u", "1101", cal[2], 40.0, 38.0)])
    try:
        th.combine_actions(clash)
        raise AssertionError("同一天同一張表兩筆不同數字要報錯，不能乘兩次")
    except ValueError:
        pass


def test_delisted_series_ends_at_last_trade():
    cal = _cal(6)
    q = _quotes({cal[0]: [("2311", 30, 30, 30, 30, 1000)], cal[1]: [("2311", 30, 30, 30, 31, 1000)],
                 cal[2]: [("2311", None, None, None, None, 0)]})
    long, _a, _j = th.adjust(q, _actions([]), cal)
    assert list(long["date"]) == cal[:2], "沒給 until：最後一個有成交的交易日之後不補列"
    # 終止上市日是 cal[5]：停止買賣的 cal[2]~cal[4] 補平盤、量 0；終止上市日當天起沒有 K 棒
    long, _a, _j = th.adjust(q, _actions([]), cal, until={"2311": cal[4]})
    t = long.set_index("date")
    assert list(t.index) == cal[:5]
    assert (t.loc[cal[2]:, "volume"] == 0).all() and (t.loc[cal[2]:, "close"] == 31).all()
    assert (t.loc[cal[2]:, "adj_close"] == t.loc[cal[1], "adj_close"]).all()


# ════════════════════════════════════════════════════════════════════════
# 5. 快取
# ════════════════════════════════════════════════════════════════════════

def test_calendar_and_atomic_cache():
    cache = TMP / "cache"
    th._write_atomic(th.month_path("201001", cache), {"data": [[" 99/01/04", "1"], [" 99/01/05", "1"]]})
    th._write_atomic(th.month_path("201002", cache), {"data": [[" 99/02/01", "1"]]})
    days, missing = th.trading_days(dt.date(2010, 1, 5), dt.date(2010, 3, 1), cache)
    assert days == [dt.date(2010, 1, 5), dt.date(2010, 2, 1)] and missing == ["201003"]
    p = th.daily_path(dt.date(2010, 1, 4), cache)
    th._write_atomic(p, {"date": "2010-01-04", "fields": FIELDS, "data": []}, compress=True)
    assert th.read_json(p)["date"] == "2010-01-04"
    assert not list(p.parent.glob(".*.tmp")), "暫存檔要改名掉"
    held = th.lock(cache)
    try:
        th.lock(cache)
        raise AssertionError("同一個快取不能同時跑兩個下載程式")
    except th.Busy:
        pass
    finally:
        held.close()


def test_industry_history_latest_and_subindustry():
    cache = TMP / "ind"
    th._write_atomic(th.industry_path(dt.date(2005, 7, 1), cache),
                     {"types": {"13": ["2311", "2408"], "01": ["1101"]}})
    th._write_atomic(th.industry_path(dt.date(2008, 7, 1), cache),
                     {"types": {"13": ["2311", "2330"], "24": ["2311", "2330"], "01": ["1101"]}})
    th._write_atomic(th.industry_path(dt.date(2009, 7, 1), cache),
                     {"types": {"07": ["1701", "1704"], "21": ["1704"], "22": ["1701"]}})
    h = th.industry_history(cache, names={"24": "半導體", "01": "水泥", "22": "生技醫療", "21": "化學工業"})
    assert h["2311"] == {"code": "24", "name": "半導體"}, "取最後一次出現、細分類優先於 13 總類"
    assert h["1701"]["code"] == "22" and h["1704"]["code"] == "21", "07 化學生技醫療總類也不能蓋過 21／22"
    assert h["2408"] == {"code": "13", "name": "電子工業"}, "2007 年拆分以前就下市的只有舊總類"
    assert h["1101"]["name"] == "水泥"
    days = th.industry_dates(dt.date(2010, 1, 4), dt.date(2011, 8, 1), cache=TMP / "cal")
    assert days == [], "沒有交易日曆就沒有抽樣日"
    th._write_atomic(th.month_path("201001", TMP / "cal"), {"data": [[" 99/01/04", "1"]]})
    th._write_atomic(th.month_path("201007", TMP / "cal"), {"data": [[" 99/07/01", "1"], [" 99/07/02", "1"]]})
    th._write_atomic(th.month_path("201107", TMP / "cal"), {"data": [[" 100/07/01", "1"]]})
    for ym in ("201002", "201003", "201004", "201005", "201006", "201008", "201009", "201010",
               "201011", "201012", "201101", "201102", "201103", "201104", "201105", "201106", "201108"):
        th._write_atomic(th.month_path(ym, TMP / "cal"), {"data": []})
    days = th.industry_dates(dt.date(2010, 1, 4), dt.date(2011, 8, 1), cache=TMP / "cal")
    assert days == [dt.date(2010, 1, 4), dt.date(2010, 7, 1), dt.date(2011, 7, 1)]


# ════════════════════════════════════════════════════════════════════════
# 6. 建官方快照
# ════════════════════════════════════════════════════════════════════════

def _roc(d):
    return f"{d.year - 1911}/{d.month:02d}/{d.day:02d}"


def _fake_world(root):
    """
    200 個交易日（2004-02-11 起的週一到週五）：
      1101 一直有成交，第 60 天除息（100 → 參考價 95）；
      2311 第 160 天最後一次成交，第 165 天終止上市（之間停止買賣）；
      9999 第 80~84 天停止買賣，第 85 天減資後以 2.5 倍開出（2011 年以前，表上沒有）；
      2432 第 0~40 天是舊公司（第 45 天終止上市），第 150 天起另一家公司用同一個代號掛牌；
      0050、006208 一直有成交。
    """
    cache = root / "cache"
    days = list(pd.bdate_range("2004-02-11", periods=200))
    by_month = {}
    for d in days:
        by_month.setdefault(f"{d:%Y%m}", []).append([" " + _roc(d), "1,000", "2,000", "10", "6,000.00", "0.00"])
    fetched = "2004-12-31T20:00:00"                # 所有期間都結束後才抓的
    for ym, rows in by_month.items():
        th._write_atomic(th.month_path(ym, cache), {"ym": ym, "stat": "OK", "data": rows, "fields": [
            "日期", "成交股數", "成交金額", "成交筆數", "發行量加權股價指數", "漲跌點數"], "fetched_at": fetched})
    for ym in by_month:
        th._write_atomic(th.action_path("twt49u", ym, cache), {"fields": [], "data": [], "fetched_at": fetched})
    prev = {}                                     # 代號 → 前一個交易日的收盤（停止買賣或沒成交就是 None）

    def row(code, px, vol, pe="10.00", event=False):
        """漲跌欄照證交所語意：前一天有成交 → +／−／平盤；停牌或沒成交之後、事件日 → X。"""
        last = prev.get(code)
        if px is None:
            kw = {"sign": "", "change": 0.0}
        elif event or last is None:
            kw = {"sign": X, "change": 0.0}
        else:
            kw = {"sign": UP if px > last else DN if px < last else "", "change": abs(px - last)}
        prev[code] = px
        return _row(code, px, px, px, px, vol, pe=pe, **kw)

    for i, d in enumerate(days):
        present = set()
        p1101 = 100.0 if i < 60 else 95.0 + 0.01 * (i - 60)
        rows = [row("1101", p1101, 5000, pe="12.00", event=(i == 60))]; present.add("1101")
        if i <= 160:
            rows.append(row("2311", 30, 4000, pe="0.00")); present.add("2311")
        elif i < 165:
            rows.append(row("2311", None, 0)); present.add("2311")
        if not 80 <= i <= 84:
            rows.append(row("9999", 2.0 if i < 80 else 5.0, 3000)); present.add("9999")
        if i <= 40:
            rows.append(row("2432", 50, 2000)); present.add("2432")
        elif i >= 150:
            rows.append(row("2432", 20, 2000)); present.add("2432")
        rows.append(row("0050", 50, 9000, pe="0.00")); present.add("0050")
        rows.append(row("006208", 20, 9000, pe="0.00")); present.add("006208")
        for code in list(prev):
            if code not in present:
                prev[code] = None
        th._write_atomic(th.daily_path(d.date(), cache),
                         {"date": d.date().isoformat(), "stat": "OK", "fields": FIELDS, "data": rows},
                         compress=True)
    th._write_atomic(th.action_path("twt49u", f"{days[60]:%Y%m}", cache), {"fields": [
        "資料日期", "股票代號", "股票名稱", "除權息前收盤價", "除權息參考價", "權值", "息值", "權值+息值", "權/息"],
        "data": [[f"{days[60].year - 1911}年{days[60].month:02d}月{days[60].day:02d}日", "1101", "台泥",
                  "100.00", "95.00", 0.0, 5.0, "5.000000", "息"]], "fetched_at": fetched})
    th._write_atomic(th.delisted_path(cache), {"rows": [
        {"date": days[165].date().isoformat(), "name": "日月光", "code": "2311"},
        {"date": days[45].date().isoformat(), "name": "舊2432", "code": "2432"},
        {"date": "2001-01-20", "name": "彥武企業", "code": "2011"}]})
    th._write_atomic(th.industry_path(days[0].date(), cache),
                     {"types": {"01": ["1101"], "13": ["2311", "9999"], "24": ["2432"]}})
    th._write_atomic(th.industry_path(days[160].date(), cache), {"types": {"28": ["2432"]}})
    snaps = root / "snaps"
    tpl = snaps / "20260101-0000"
    (tpl / "histcache").mkdir(parents=True)
    (tpl / "histcache" / "val_20040301.json").write_text("{}")
    (tpl / "industry.json").write_text(json.dumps({
        "1101": {"code": "01", "name": "水泥"}, "2330": {"code": "24", "name": "半導體"},
        "2454": {"code": "31", "name": "其他電子"}, "2432": {"code": "28", "name": "電子零組件"},
        "1707": {"code": "22", "name": "生技醫療"}, "9908": {"code": "23", "name": "油電燃氣"},
        "9910": {"code": "20", "name": "其他"}},
        ensure_ascii=False))
    (tpl / "manifest.json").write_text(json.dumps({
        "id": "20260101-0000", "built_date": "2026-01-01", "asof": "2025-12-31", "packages": {},
        "markets": {"listed": {"listing_date": {"1101": "1962-02-09"}}}}))
    return cache, snaps, days


def test_build_official_snapshot():
    from services import price_snapshot as ps
    from services.backtest_engine import ResearchData
    root = TMP / "official"
    cache, snaps, days = _fake_world(root)
    saved = ps.SNAP_ROOT
    ps.SNAP_ROOT = snaps
    try:
        snap = ps.build_official(asof=days[-1].date().isoformat(), cache=cache, skip_margin=True,
                                 histcache=snaps / "20260101-0000" / "histcache", log=lambda *_: None)
        assert snap.id.endswith("-twse") and snap.official
        assert ps.verify_files(snap) == [], "檔案雜湊要對得上"
        assert snap.manifest["built_date"] == (days[-1] + pd.Timedelta(days=1)).date().isoformat(), \
            "期間視窗錨在截止日的隔天，不是建立那天"
        assert snap.built_date == pd.Timestamp(days[-1]) + pd.Timedelta(days=1)
        pre = snap.industry_map(days[0])
        assert pre["2330"] == {"code": "13", "name": "電子工業"} and pre["1707"] == {"code": "07", "name": "化學生技醫療"}
        assert pre["9908"] == {"code": "20", "name": "其他"} and pre["1101"]["code"] == "01"
        assert snap.industry_map(pd.Timestamp("2007-07-02"))["2330"]["code"] == "24", "拆分當天起用細分類"
        assert snap.industry_map()["2330"]["code"] == "24"
        assert (snap.path / "histcache" / "val_20040301.json").exists(), "histcache 要複製進快照"
        assert snap.manifest["margin_prefetch"] == {"skipped": True}
        assert ps.latest_yahoo_snapshot() == "20260101-0000", "官方快照不能拿來當 template"
        (snaps / "29990101-0000").mkdir()                                   # 之後又建了一份 Yahoo 快照
        (snaps / "29990101-0000" / "manifest.json").write_text(
            (snaps / "20260101-0000" / "manifest.json").read_text())
        assert ps.default_snapshot_id() == snap.id, "有官方快照就預設用它，不因為 id 排序被 Yahoo 快照蓋過"
        (snaps / "29990102-0000-twse").mkdir()                              # 之後又建了一份截止日很早的官方快照
        (snaps / "29990102-0000-twse" / "manifest.json").write_text(json.dumps(
            {**json.loads((snap.path / "manifest.json").read_text(encoding="utf-8")), "asof": "2004-06-30"}))
        assert ps.default_snapshot_id() == snap.id, "預設是資料截止日最新的官方快照，不是最後建的"
        shutil.rmtree(snaps / "29990101-0000"); shutil.rmtree(snaps / "29990102-0000-twse")
        m = snap.manifest["markets"]["listed"]
        old2432 = f"2432-{days[45]:%Y%m%d}"
        assert snap.delisted() == {"2311": days[165].date().isoformat(), old2432: days[45].date().isoformat()}, \
            "資料起點以前下市的不算；代號重用時舊公司改名後記為下市"
        assert set(m["codes_ranked"][-2:]) == {"2311", old2432}, "已下市的排在仍掛牌的後面"
        assert m["code_split"]["renamed"] == {old2432: "2432"}
        h2 = snap.history(["2432", old2432], period="max", min_rows=1)
        assert h2[old2432].index[-1] == days[44] and (h2[old2432]["Close"] == 50).all()
        assert h2["2432"].index[0] == days[150] and (h2["2432"]["Close"] == 20).all(), \
            "新公司自己一條序列，不能接在舊公司後面補十幾年平盤"
        est = m["adjustments"]["estimated"]
        assert len(est) == 1 and est[0]["code"] == "9999" and abs(est[0]["gap"] - 2.5) < 1e-9
        assert est[0]["method"] == "open_clamped" and m["adjustments"]["estimated_by_method"] == {"open_clamped": 1}
        assert m["adjustments"]["by_kind"] == {"twt49u": 1, "estimated": 1}

        h = snap.history(["1101", "2311", "9999"], period="max")
        a = h["1101"]["Close"]
        assert abs(a.iloc[59] / a.iloc[60] - 100 * 0.95 / 95.0) < 1e-12
        assert abs(a.iloc[-1] - (95.0 + 0.01 * 139)) < 1e-9, "最後一天的還原價＝原始價"
        t = h["2311"]
        assert t.index[-1] == days[164], "下市前一天為止"
        assert (t["Volume"].iloc[161:] == 0).all() and t["Volume"].iloc[160] > 0, "停止買賣期間補平盤、量 0"
        q = h["9999"]
        assert (q["Volume"].loc[days[80]:days[84]] == 0).all()
        assert abs(q["Close"].loc[days[79]] - q["Close"].loc[days[85]]) < 1e-9, "估計的減資因子讓報酬連續"
        raw = snap.raw_closes(["9999"], period="max")["9999"]
        assert raw.loc[days[79]] == 2.0 and raw.loc[days[85]] == 5.0, "未還原收盤是證交所原始價"
        pe = snap.official_pe(["1101", "2311"], period="max")
        assert pe["1101"].index.equals(h["1101"].index) and float(pe["1101"].iloc[0]) == 12.0
        assert pe["2311"].isna().all(), "本益比 0（虧損）→ 空值"
        assert len(snap.index("0050", period="max")) == 200 and len(snap.index("006208.TW", period="max")) == 200
        tw = snap.index("^TWII", period="max")
        assert (tw["Close"] == 6000.0).all() and len(tw) == 200
        imap = snap.industry_map()
        assert imap["2311"] == {"code": "31", "name": "其他電子"}, "舊總類 13 歸進其他電子"
        assert snap.manifest["industry"]["old_category_remapped"] == {"2311": "13→31", "9999": "13→31"}
        assert imap[old2432] == {"code": "24", "name": "半導體"}, "舊公司用它下市以前的分類"
        assert snap.manifest["industry"]["by_code_prefix"] == {}, "抽樣查得到的不用代號前兩碼猜"
        assert imap["2432"]["name"] == "電子零組件", "新公司沿用 template 的分類"
        assert imap["1101"]["name"] == "水泥"
        assert snap.listing_dates()["1101"] == "1962-02-09"

        d = ResearchData.load(snap, period="max", min_len=100)
        assert set(d.enriched) == {"1101", "2311", "9999"}, "太短的（兩個 2432）載入時就不收"
        assert d.pe_source == "twse_daily" and not d.gap_days
        j = d.common.get_loc(days[170])
        assert d.liquidated("2311", j) and not d.liquidated("2311", d.common.get_loc(days[164]))
    finally:
        ps.SNAP_ROOT = saved


def test_delisted_industry_falls_back_to_code_prefix():
    """產業別抽樣查不到的已下市公司（早年下市、證交所用現行分類查不到）：用代號前兩碼對產業別。"""
    from services import price_snapshot as ps
    root = TMP / "official_prefix"
    cache, snaps, days = _fake_world(root)
    (cache / "industry" / f"{days[0]:%Y%m%d}.json").unlink()        # 抽樣裡完全沒有 2311、2432
    saved = ps.SNAP_ROOT
    ps.SNAP_ROOT = snaps
    try:
        snap = ps.build_official(asof=days[-1].date().isoformat(), cache=cache, skip_margin=True,
                                 histcache=snaps / "20260101-0000" / "histcache", log=lambda *_: None)
        imap = snap.industry_map()
        old2432 = f"2432-{days[45]:%Y%m%d}"
        assert imap["2311"] == {"code": "31", "name": "其他電子"}, "23xx 是電子 → 其他電子"
        assert imap[old2432] == {"code": "31", "name": "其他電子"}
        assert snap.manifest["industry"]["by_code_prefix"] == {"2311": "31", old2432: "31"}
        assert "9999" in snap.manifest["markets"]["listed"]["industry_missing"], "仍掛牌的不用代號猜（99xx 本來對得到「其他」）"
        assert "9999" not in snap.industry_map()
    finally:
        ps.SNAP_ROOT = saved


def test_build_official_default_asof_and_refusals():
    """asof 沒給就用最後一個有行情的日子；月份檔只可信到一半、減資表有截止日以前的佔位列都不建。"""
    from services import price_snapshot as ps
    root = TMP / "official_refuse"
    cache, snaps, days = _fake_world(root)
    saved = ps.SNAP_ROOT
    ps.SNAP_ROOT = snaps
    kw = dict(cache=cache, skip_margin=True, histcache=snaps / "20260101-0000" / "histcache", log=lambda *_: None)
    try:
        snap = ps.build_official(asof=None, **kw)
        assert snap.asof == pd.Timestamp(days[-1]), "預設截止日＝快取裡最後一個有行情的交易日（不管今天幾號）"
        shutil.rmtree(snap.path)                     # id 只到分鐘：先清掉，下面才測得到「拒絕建」
        early = ps.build_official(asof=days[150].date().isoformat(), **kw)
        assert early.asof == pd.Timestamp(days[150])
        assert "2311" not in early.delisted() and "2311" in early.manifest["markets"]["listed"]["codes_ranked"][:-1], \
            "截止日以後才下市的，在這份快照裡還是掛牌的公司"
        h = early.history(["2311"], period="max", min_rows=1)["2311"]
        assert h.index[-1] == days[150], "序列延伸到截止日"
        shutil.rmtree(early.path)
        last_ym = f"{days[-1]:%Y%m}"
        m = th.read_json(th.month_path(last_ym, cache))
        th._write_atomic(th.month_path(last_ym, cache), {**m, "fetched_at": f"{days[-1]:%Y-%m-%d}T20:00:00"})
        try:
            ps.build_official(asof=days[-1].date().isoformat(), **kw)
            raise AssertionError("月份檔抓取日 − 1 不到截止日：只可信到一半，不能建")
        except RuntimeError as e:
            assert "只可信到一半" in str(e)
        th._write_atomic(th.month_path(last_ym, cache), m)
        th._write_atomic(th.action_path("twtauu", "2011", cache), {"fields": [
            "恢復買賣日期", "股票代號", "名稱", "停止買賣前收盤價格", "恢復買賣參考價", "漲停價格", "跌停價格",
            "開盤競價基準", "除權參考價", "減資原因"], "data": [
            [f"{days[100].year - 1911}/{days[100].month:02d}/{days[100].day:02d}", "9999", "x", "-", "-", "-", "-", "-", "--", "退還股款"]],
            "fetched_at": "2004-12-31T20:00:00"})
        try:
            ps.build_official(asof=days[-1].date().isoformat(), **kw)
            raise AssertionError("減資表有截止日以前的佔位列，不能建")
        except RuntimeError as e:
            assert "佔位列" in str(e)
        (cache / "twtauu" / "2011.json").unlink()
        assert not [p for p in snaps.iterdir() if p.name.startswith(".")], "失敗時不能留下暫存資料夾"
    finally:
        ps.SNAP_ROOT = saved


def test_build_official_refuses_gaps():
    from services import price_snapshot as ps
    root = TMP / "official_gap"
    cache, snaps, days = _fake_world(root)
    th.daily_path(days[50].date(), cache).unlink()
    saved = ps.SNAP_ROOT
    ps.SNAP_ROOT = snaps
    try:
        ps.build_official(asof=days[-1].date().isoformat(), cache=cache, skip_margin=True,
                          histcache=snaps / "20260101-0000" / "histcache", log=lambda *_: None)
        raise AssertionError("截止日以前缺一天行情就不能建")
    except RuntimeError as e:
        assert "還沒抓到" in str(e)
    finally:
        ps.SNAP_ROOT = saved
    assert not [p for p in snaps.iterdir() if p.name.endswith("-twse")], "失敗時不能留下半套快照"


# ════════════════════════════════════════════════════════════════════════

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
    shutil.rmtree(TMP, ignore_errors=True)
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
