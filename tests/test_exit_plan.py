"""
出場建議（services/ui.exit_plan）的測試：文字必須忠於 portfolio_sim.json 的數字。
不用 pytest，直接執行：

    python3 -B tests/test_exit_plan.py

每一項都是本專案寫錯過的地方：
  1. 範圍（所有起始位移）重疊就不能標「較優」；不重疊才標，而且標在中位數高的那一條
  2. 固定天數出場照實寫：一正一負說「要看選幾天」、全負才說「為負」、整段高於條件出場要警告
     （舊版寫死「持滿 60 日是唯一為負的規則」，第 6 步重跑後不成立）；開頭那句也看數字，
     固定天數的中位數不輸條件出場時，不說「出場不看日期」
  3. 精簡版的兩種條件是兩條規則，各附自己的中位持有天數（舊版只附跌破買進線那一條的天數）
  4. 完整版最後一行寫數字來源（期間、年數、有沒有含已下市公司），全部讀實證檔
  5. 讀不到實證檔不出字；舊格式（沒有範圍欄位）不當掉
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


def test_overlap_means_no_winner():
    p = payload(rule(5.0, 3.1, 7.0, 100), rule(2.0, 0.6, 3.3, 30), rule(-5.8, -8.9, -2.8, 20), rule(4.4, 1.2, 7.5, 60))
    t = render(p, trend_score=70, compact=False)
    assert "較優" not in t and "分不出高下" in t, t
    assert t.index("跌破買進線才賣") < t.index("掉出前 N 名就換"), "中位數高的排前面"


def test_disjoint_ranges_tag_the_higher_one():
    p = payload(rule(2.0, 0.5, 3.0, 100), rule(9.0, 6.0, 12.0, 30), rule(1.0, -1.0, 3.0, 20), rule(1.0, 0.2, 2.0, 60))
    t = render(p, trend_score=70, compact=False)
    first = t.split("\n\n")[1]
    assert "掉出前 N 名就換" in first and "較優" in first, t
    assert "分不出高下" not in t and t.count("較優") == 1


def test_fixed_day_rules_reported_as_measured():
    mixed = render(payload(rule(5, 3, 7, 100), rule(2, 0.6, 3.3, 30), rule(-5.8, -8.9, -2.8, 20),
                           rule(4.4, 1.2, 7.5, 60)), trend_score=70, compact=False)
    assert "要看選幾天" in mixed and "持滿 20 個交易日就賣 -5.8%（所有起始位移都為負）" in mixed, mixed
    assert "持滿 60 個交易日就賣 +4.4%（所有起始位移都為正" in mixed
    assert "唯一" not in mixed, "不能再說某一種是唯一為負的規則"
    neg = render(payload(rule(5, 3, 7, 100), rule(2, 0.6, 3.3, 30), rule(-1, -3, 0.5, 20),
                         rule(-2, -4, -0.5, 60)), trend_score=70, compact=False)
    assert "固定天數出場實測年化超額為負" in neg and "起始位移範圍 -3.0 ~ +0.5" in neg, neg
    pos = render(payload(rule(5, 3, 7, 100), rule(2, 0.6, 3.3, 30), rule(1, -0.5, 2, 20),
                         rule(3, 1, 4, 60)), trend_score=70, compact=False)
    assert "固定天數出場實測：" in pos and "為負" not in pos, pos
    beat = render(payload(rule(2, 1, 3, 100), rule(1, 0, 2, 30), rule(1, -0.5, 2, 20),
                          rule(6, 4, 8, 60)), trend_score=70, compact=False)
    assert "⚠️ 其中持滿 60 日在所有起始位移都高於兩種條件出場" in beat, beat


def test_headline_follows_the_numbers():
    # 固定天數的中位數輸給條件出場：可以說「出場不看日期，看條件」
    worse = render(payload(rule(5, 3, 7, 100), rule(2, 0.6, 3.3, 30), rule(-5.8, -8.9, -2.8, 20),
                           rule(4.4, 1.2, 7.5, 60)), trend_score=70, compact=False)
    assert worse.startswith("**出場不看日期，看條件。**"), worse
    # 第 6 步的實測：持滿 60 日中位 +7.5% 高於跌破買進線 +5.7%（範圍重疊）—— 不能再說「不看日期」
    better = render(payload(rule(5.7, 2.2, 9.0, 100), rule(3.4, 0.5, 6.0, 30), rule(-4.9, -8.9, -2.8, 20),
                            rule(7.5, 0.4, 10.2, 60)), trend_score=70, compact=False)
    assert "出場不看日期" not in better and "固定天數不一定比較差" in better, better
    assert "⚠️ 其中" not in better, "範圍重疊時不警告「整段高於」"


def test_compact_gives_each_rule_its_own_holding_days():
    p = payload(rule(5, 3, 7, 100), rule(2, 0.6, 3.3, 30), rule(-5.8, -8.9, -2.8, 20), rule(4.4, 1.2, 7.5, 60))
    t = render(p, trend_score=BUY_BAR + 12, rank=4, compact=True)
    assert "擇一" in t and "**100 日**" in t and "**30 日**" in t, t
    assert t.index("100 日") < t.index("掉出前 10 名（目前第 4 名）") < t.index("30 日"), t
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
    assert "分不出高下" in t and "持滿 60 個交易日就賣 -2.4%" in t and "較優" not in t, t
    assert "同期基準只有 -33%" in t and "數字來源" not in t, "舊檔沒有期間欄位就不寫來源"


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
