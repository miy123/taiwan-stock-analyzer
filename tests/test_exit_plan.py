"""
出場建議（services/ui.exit_plan）的測試：文字必須忠於 portfolio_sim.json 的數字。
不用 pytest，直接執行：

    python3 -B tests/test_exit_plan.py

每一項都是本專案寫錯過的地方：
  1. 第 9 步的產品決定：建議「跌破買進線才賣」，掉出前 N 名與持滿 60 日列為參考
  2. 建議是產品選擇，不是實證結論：參考做法中位數較高要點名、範圍重疊說分不出高下、
     整段高於建議做法要警告；「換手最低」與「持滿 20 日全為負」都要數字成立才說
  3. 精簡版只主推一條，參考做法各附自己的中位持有天數
  4. 完整版最後一行寫數字來源（期間、年數、有沒有含已下市公司），全部讀實證檔
  5. 讀不到實證檔不出字；舊格式（沒有範圍欄位）不當掉
  6. 依波動調整（ui.sizing_note）：分不分得出高下看範圍是否重疊；兩份不可比就不比
"""

import sys
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import services.evidence as ev                                      # noqa: E402
import services.ui as ui                                            # noqa: E402
from services.scoring import BUY_BAR                                # noqa: E402


def rule(med, lo, hi, days, mdd=-50.0, turnover=0.2):
    return {"excess_annual_pct": med, "excess_annual_min_pct": lo, "excess_annual_max_pct": hi,
            "median_holding_days": days, "max_drawdown_pct": mdd, "avg_turnover": turnover}


def payload(bar, rank, t20, t60, bench_mdd=-35.0):
    return {"topn": 10, "benchmark": {"max_drawdown_pct": bench_mdd},
            "by_exit_rule": {"bar": bar, "rank": rank, "time20": t20, "time60": t60}}


def render(p, **kw):
    old = ev.load_portfolio_sim
    ev.load_portfolio_sim = lambda: p
    try:
        return ui.exit_plan(**kw)
    finally:
        ev.load_portfolio_sim = old


def test_bar_is_recommended_others_are_reference():
    p = payload(rule(5.7, 2.2, 9.0, 100, turnover=0.12), rule(3.4, 0.5, 6.0, 30, turnover=0.31),
                rule(-4.9, -8.9, -2.8, 20), rule(7.5, 0.4, 10.2, 60, turnover=0.2))
    t = render(p, trend_score=70, compact=False)
    assert t.startswith(f"**建議：趨勢結構分跌破買進線（{BUY_BAR:.0f} 分）才賣。**"), t
    assert t.index("跌破買進線才賣（建議）") < t.index("其他做法（參考）") < t.index("掉出前 10 名就換"), t
    assert "持滿 60 個交易日就賣** → 年化超額 +7.5%" in t, t
    assert "較優" not in t and "出場不看日期" not in t, "不再用舊的標法與開頭"


def test_higher_reference_is_named_not_hidden():
    # 第 6 步的實測：持滿 60 日中位 +7.5% 高於跌破買進線 +5.7%（範圍重疊）—— 要點名、說分不出高下
    p = payload(rule(5.7, 2.2, 9.0, 100), rule(3.4, 0.5, 6.0, 30), rule(-4.9, -8.9, -2.8, 20), rule(7.5, 0.4, 10.2, 60))
    t = render(p, trend_score=70, compact=False)
    assert "持滿 60 個交易日就賣的實測中位數比建議做法高" in t and "分不出高下" in t, t
    assert "這份實測不支持這個建議" not in t


def test_reference_beating_everywhere_warns():
    p = payload(rule(2, 1, 3, 100), rule(1, 0, 2, 30), rule(1, -0.5, 2, 20), rule(6, 4, 8, 60))
    t = render(p, trend_score=70, compact=False)
    assert "⚠️ 持滿 60 個交易日就賣在所有起始位移都高於建議做法" in t and "不支持這個建議" in t, t
    assert "的實測中位數比建議做法高" not in t, "整段高於時不再重複說「中位數較高」"


def test_bar_best_overlap_and_dominance():
    overlap = render(payload(rule(5, 3, 7, 100), rule(2, 0.6, 3.3, 30), rule(-1, -3, 0.5, 20),
                             rule(4.4, 1.2, 7.5, 60)), trend_score=70, compact=False)
    assert "建議做法的中位數最高，但和參考做法的範圍重疊" in overlap, overlap
    dom = render(payload(rule(9, 7, 11, 100), rule(2, 0.6, 3.3, 30), rule(-1, -3, 0.5, 20),
                         rule(4.4, 1.2, 6.5, 60)), trend_score=70, compact=False)
    assert "建議做法在所有起始位移都高於參考做法" in dom and "分不出高下" not in dom, dom


def test_turnover_reason_only_when_true():
    low = render(payload(rule(5, 3, 7, 100, turnover=0.1), rule(2, 0.6, 3.3, 30, turnover=0.3),
                         rule(-1, -3, 0.5, 20), rule(4, 1, 7, 60, turnover=0.2)), trend_score=70, compact=False)
    assert "換手最低" in low, low
    high = render(payload(rule(5, 3, 7, 100, turnover=0.25), rule(2, 0.6, 3.3, 30, turnover=0.3),
                          rule(-1, -3, 0.5, 20), rule(4, 1, 7, 60, turnover=0.2)), trend_score=70, compact=False)
    assert "換手最低" not in high and "不是目標持有期" in high, high


def test_short_hold_warning_follows_data():
    neg = render(payload(rule(5, 3, 7, 100), rule(2, 0.6, 3.3, 30), rule(-4.9, -8.9, -2.8, 20),
                         rule(4, 1, 7, 60)), trend_score=70, compact=False)
    assert "⚠️ 不要短抱：持滿 20 個交易日就賣的年化超額 -4.9%" in neg, neg
    mixed = render(payload(rule(5, 3, 7, 100), rule(2, 0.6, 3.3, 30), rule(-1, -3, 0.5, 20),
                           rule(4, 1, 7, 60)), trend_score=70, compact=False)
    assert "不要短抱" not in mixed, "範圍跨 0 時不警告"


def test_compact_recommends_one_lists_references():
    p = payload(rule(5, 3, 7, 100), rule(2, 0.6, 3.3, 30), rule(-5.8, -8.9, -2.8, 20), rule(4.4, 1.2, 7.5, 60))
    t = render(p, trend_score=BUY_BAR + 12, rank=4, compact=True)
    assert t.startswith("🚪 建議出場：跌破") and "**100 日**" in t and "擇一" not in t, t
    assert "參考做法：掉出前 10 名（目前第 4 名，中位持有 30 日）、持滿 60 日（中位持有 60 日）" in t, t
    below = render(p, trend_score=BUY_BAR - 3, compact=True)
    assert f"**已跌破 {BUY_BAR:.0f} 分**" in below and "目前第" not in below, below


def test_source_line_reads_the_file():
    p = payload(rule(5, 3, 7, 100), rule(2, 0.6, 3.3, 30), rule(-5.8, -8.9, -2.8, 20), rule(4.4, 1.2, 7.5, 60))
    p.update({"date_range": ["2005-02-24", "2026-10-20"], "years": 21.65, "exit_every": 10,
              "survivorship_free": True})
    t = render(p, trend_score=70, compact=False)
    assert t.rstrip().endswith("年化超額對同池等權。"), t
    assert "2005-02-24 ~ 2026-10-20（21.6 年）" in t and "含期間內已下市公司" in t and "每 10 個交易日" in t, t
    p["survivorship_free"] = False
    assert "只有存活公司的資料" in render(p, trend_score=70, compact=False)
    assert "數字來源" not in render(p, trend_score=70, compact=True), "精簡版不放來源"


def test_missing_or_old_payloads():
    assert render({}, trend_score=70, compact=False) == ""
    assert render(payload(rule(5, 3, 7, 100), rule(2, 0, 3, 30), rule(1, 0, 2, 20), rule(1, 0, 2, 60)),
                  trend_score=None) == ""
    old = {"topn": 10, "benchmark": {"max_drawdown_pct": -33.0},
           "by_exit_rule": {"bar": {"excess_annual_pct": 12.9, "median_holding_days": 100, "max_drawdown_pct": -45.3},
                            "rank": {"excess_annual_pct": 10.7, "median_holding_days": 30, "max_drawdown_pct": -52.2},
                            "time60": {"excess_annual_pct": -2.4, "median_holding_days": 60}}}
    t = render(old, trend_score=70, compact=False)
    assert "跌破買進線才賣（建議）" in t and "持滿 60 個交易日就賣** → 年化超額 -2.4%" in t, t
    assert "起始位移範圍" not in t, "舊檔沒有範圍就不印範圍"
    assert "同期基準只有 -33%" in t and "數字來源" not in t, "舊檔沒有期間欄位就不寫來源"


def _sim(rows, sizing, snap="S1", every=10, intervals=None):
    return {"data_snapshot": {"id": snap}, "engine": {"reweight": "drift", "sizing": sizing},
            "topn": 10, "date_range": ["2005-01-01", "2026-01-01"], "years": 21.0,
            "exit_every": every, "grid": 1, "by_exit_rule": rows, "by_interval": intervals or {}}


def sizing_text(eq, iv):
    old = ev.load_portfolio_sim
    ev.load_portfolio_sim = lambda sizing="equal": {"equal": eq, "invvol": iv}[sizing]
    try:
        return ui.sizing_note()
    finally:
        ev.load_portfolio_sim = old


def test_sizing_overlap_says_cannot_tell():
    eq = _sim({"bar": dict(rule(5.7, 2.2, 9.0, 100), cost_pct=36.3)}, "equal",
              intervals={"10": {"excess_annual_median_pct": 3.4, "excess_annual_min_pct": 0.5,
                                "excess_annual_max_pct": 6.0},
                         "60": {"excess_annual_median_pct": 5.3, "excess_annual_min_pct": -2.7,
                                "excess_annual_max_pct": 14.4, "avg_cost_pct": 43.2}})
    iv = _sim({"bar": dict(rule(5.9, 1.8, 8.7, 100), cost_pct=40.5)}, "invvol",
              intervals={"10": {"excess_annual_median_pct": 99, "excess_annual_min_pct": 98,
                                "excess_annual_max_pct": 99.5},
                         "60": {"excess_annual_median_pct": 6.0, "excess_annual_min_pct": -1.0,
                                "excess_annual_max_pct": 15.0, "avg_cost_pct": 47.0}})
    t = sizing_text(eq, iv)
    assert "分不出高下" in t and "共 2 種做法" in t, "每 exit_every 日換股＝掉出前 N 名，不重複算：" + t
    assert "+5.7%（+2.2 ~ +9.0）" in t and "+5.9%（+1.8 ~ +8.7）" in t, t
    assert "累計交易成本 36% → 40%" in t, t


def test_sizing_dominance_is_named():
    eq = _sim({"bar": rule(5.0, 4.0, 6.0, 100), "rank": rule(3.0, 2.0, 4.0, 30)}, "equal")
    iv = _sim({"bar": rule(8.0, 7.0, 9.0, 100), "rank": rule(3.1, 2.1, 4.1, 30)}, "invvol")
    t = sizing_text(eq, iv)
    assert "1 種在所有起始日都比較高" in t and "實測和每檔一樣多分不出高下" not in t, t


def test_sizing_not_comparable():
    eq = _sim({"bar": rule(5.0, 4.0, 6.0, 100)}, "equal")
    for iv in (_sim({"bar": rule(5.0, 4.0, 6.0, 100)}, "invvol", snap="S2"),
               dict(_sim({"bar": rule(5.0, 4.0, 6.0, 100)}, "invvol"), topn=20),
               dict(_sim({"bar": rule(5.0, 4.0, 6.0, 100)}, "invvol"),
                    engine={"reweight": "free", "sizing": "invvol"}),
               {}):
        t = sizing_text(eq, iv)
        assert "還沒有可以對照的實測" in t and "%" not in t, t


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
