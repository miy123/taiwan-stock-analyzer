"""
check_consistency.py 第 8 步加的檢查的測試（暫存資料夾、不渲染頁面、不連網）：

    python3 -B tests/test_consistency.py

每一項都是本專案真的發生過的錯：
  1. 檢查 6：backtest_results.json 裡沒有 data_snapshot 的舊 run（factor_3y、robustness_1y）、
     從舊檔沿用的分盤勢表（期數比所在 run 多，或只涵蓋一小部分、或沒有判讀規則）、
     程式讀一個不存在的 run（關鍵字、位置參數、預設值都算；註解與 docstring 不算）、
     策略的分盤勢模型查不到、各實證檔不是同一份快照算的 —— 都要被抓到；現行的實證檔要通過。
  2. 檢查 1 的範圍：app.py 與 services/ 底下每一支會出現在畫面上的字串都要掃（第 8 步以前只掃
     app.py 與 ui.py）；明列的非回測數字檔例外。docstring 與註解仍然不掃。
"""

import json
import shutil
import sys
import tempfile
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import check_consistency as cc                                     # noqa: E402
from services import strategies as strat_mod                       # noqa: E402

TMP = Path(tempfile.mkdtemp(prefix="cc_test_"))


def make_root(name, mutate_bt=None, mutate_files=None, app_patch=None):
    """把現行的 app.py、services/ 與實證檔複製到暫存資料夾，必要時改壞其中一處。"""
    d = TMP / name
    shutil.copytree(ROOT / "services", d / "services", ignore=shutil.ignore_patterns("__pycache__"))
    app = (ROOT / "app.py").read_text(encoding="utf-8")
    if app_patch:
        app = app_patch(app)
    (d / "app.py").write_text(app, encoding="utf-8")
    bt = json.loads((ROOT / "backtest_results.json").read_text(encoding="utf-8"))
    if mutate_bt:
        mutate_bt(bt)
    (d / "backtest_results.json").write_text(json.dumps(bt, ensure_ascii=False), encoding="utf-8")
    for f in cc.EVIDENCE_FILES:
        j = json.loads((ROOT / f).read_text(encoding="utf-8"))
        if mutate_files and f in mutate_files:
            mutate_files[f](j)
        (d / f).write_text(json.dumps(j, ensure_ascii=False), encoding="utf-8")
    return d


def problems_for(d):
    old = cc.ROOT
    cc.ROOT = d
    try:
        return cc.check_evidence_current()
    finally:
        cc.ROOT = old


def test_current_evidence_passes():
    assert problems_for(make_root("ok")) == [], problems_for(make_root("ok2"))


def test_stale_run_without_snapshot():
    def add_old(bt):
        bt["runs"]["factor_3y"] = {"periods": 139, "models": {"T1 趨勢(連續)": {"20": {"t_stat": 2.21}}}}
    p = problems_for(make_root("stale", mutate_bt=add_old))
    assert any("factor_3y" in m and "data_snapshot" in m for m in p), p


def test_carried_over_regime_table():
    def inflate(bt):
        r = bt["runs"]["main_3y"]
        name = next(iter(r["by_regime_1m"]))
        r["by_regime_1m"][name] = {"多頭": {"excess_return": 4.6, "periods": 122},
                                   "震盪": {"excess_return": 0.03, "periods": 31},
                                   "空頭": {"excess_return": 2.1, "periods": 26}}
    p = problems_for(make_root("regime", mutate_bt=inflate))
    assert any("179 期" in m and "沿用" in m for m in p), p


def test_code_reads_missing_run():
    """關鍵字、位置參數、預設值三種寫法都要抓到；只出現在註解或 docstring 裡的不算。"""
    cases = {
        "keyword": ('ev_stats_model("綜合強勢(技術)", hold_days=20)',
                    'ev_stats_model("綜合強勢(技術)", hold_days=20, run="factor_3y")'),
        "positional": ('ev_total = ev_stats_model("綜合強勢(技術)", hold_days=20)',
                       'ev_total = ev_stats_model("綜合強勢(技術)", 20, "factor_3y")'),
        "default": ('def render_evidence_table():',
                    'def _old_reader(run: str = "factor_3y"):\n    return run\n\n\ndef render_evidence_table():'),
    }
    for name, (old, new) in cases.items():
        d = make_root(f"missing_{name}", app_patch=lambda s, o=old, n=new: s.replace(o, n, 1))
        app = (d / "app.py").read_text(encoding="utf-8")
        assert new.split("\n")[0] in app, f"{name}：測試的修改沒有套上 app.py（呼叫的寫法變了？）"
        p = problems_for(d)
        assert any("factor_3y" in m and "沒有這個 run" in m for m in p), (name, p)
    # 註解與 docstring 裡提到舊 run 不是讀取
    d = make_root("mention_only", app_patch=lambda s: s.replace(
        'def render_evidence_table():',
        'def _doc_only():\n    """第 8 步以前這裡呼叫 get_stats_for_model(..., run="factor_3y")。"""\n'
        '    return None  # 舊版 run="factor_3y"\n\n\ndef render_evidence_table():', 1))
    assert '"""第 8 步以前' in (d / "app.py").read_text(encoding="utf-8")
    assert problems_for(d) == [], problems_for(d)


def test_stale_table_inside_a_long_run():
    """把近 3 年的分盤勢表複製進 2005 起的 run：期數沒有超過，但只涵蓋一小部分 —— 也要抓到。"""
    def copy_small(bt):
        bt["runs"]["official_2005"]["by_regime_1m"] = bt["runs"]["main_3y"]["by_regime_1m"]
    p = problems_for(make_root("small", mutate_bt=copy_small))
    assert any("official_2005" in m and "不是這一次算的" in m for m in p), p

    def no_rule(bt):
        bt["runs"]["main_3y"].pop("by_regime_rule", None)
    p = problems_for(make_root("norule", mutate_bt=no_rule))
    assert any("main_3y" in m and "by_regime_rule" in m for m in p), p


def test_strategy_regime_model_must_exist():
    s = strat_mod.BY_KEY["contrarian"]
    old = s["evidence_model"]
    s["evidence_model"] = "T1 趨勢(連續)"
    try:
        p = problems_for(make_root("model"))
    finally:
        s["evidence_model"] = old
    assert any("contrarian" in m and "T1 趨勢(連續)" in m for m in p), p


def test_mixed_snapshots():
    def other(j):
        j["data_snapshot"] = {"id": "20261022-1737"}
    p = problems_for(make_root("mixed", mutate_files={"portfolio_sim.json": other}))
    assert any("不是同一份價格快照" in m for m in p), p


def test_scan_covers_all_services_but_the_listed_exceptions():
    assert "services/strategies.py" in cc.UI_FILES and "services/evidence.py" in cc.UI_FILES
    assert "app.py" in cc.UI_FILES
    assert not (set(cc.UI_FILES) & cc.NOT_BACKTEST_FILES)
    d = TMP / "scan"
    (d / "services").mkdir(parents=True)
    (d / "services" / "strategies.py").write_text(
        'X = {"caption": "近期連日漲停（139 期回測、+60日超額 +7.18%）"}\n', encoding="utf-8")
    old_root, old_files = cc.ROOT, cc.UI_FILES
    cc.ROOT, cc.UI_FILES = d, ["services/strategies.py"]
    try:
        hits = cc.scan_hardcoded()
    finally:
        cc.ROOT, cc.UI_FILES = old_root, old_files
    assert hits and hits[0][0] == "services/strategies.py", hits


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
        shutil.rmtree(TMP, ignore_errors=True)
    print(f"\n{len(tests) - failed}/{len(tests)} 通過")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
