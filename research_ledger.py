"""
試驗紀錄簿（research_ledger.jsonl）的命令列工具。說明見 services/trial_ledger.py。

    python3 research_ledger.py              # 摘要：每個家族試了幾個、Holm 校正後還剩幾個顯著
    python3 research_ledger.py --verify     # 檢查紀錄簿：雜湊鏈，以及已提交的部分沒被改寫
    python3 research_ledger.py --backfill   # 把還沒進紀錄簿的實證檔補記進來（每個檔案只補一次）

摘要裡的「試驗」是「同一支腳本、同一格、同一組設定」；同一個試驗重跑只算一次。
Holm 校正是在**整個家族所有有 t 值的試驗**一起做 —— 挑出最好的那一格時，
它要贏過的是「試了這麼多次、總有一個看起來很好」的機率，不是只跟這一次的同伴比。
"""

import argparse
import json
import sys
from pathlib import Path

from services import trial_ledger as tl

ROOT = Path(__file__).resolve().parent

BACKFILL_NOTE = ("回填：第 4 步（2026-11）之前產生的實證檔。在那之前試過的規格沒有逐次記錄，"
                 "這裡只是看得到的部分 —— 試驗數是下限。")


def _git_last(root, path):
    """最後一次修改這個檔案的 commit 與時間（回填用，讓紀錄指回產生它的版本）。"""
    try:
        out = tl._git(root, "log", "-1", "--format=%H %cI", "--", path.name).stdout.decode().split()
        if len(out) == 2:
            return {"commit": out[0], "dirty": False}, out[1]
    except Exception:
        pass
    return {"commit": None, "dirty": None}, None


def _uncommitted(root, path):
    """這個檔案跟 HEAD 不一樣（或還沒進版控）？那就不是「已提交的歷史」，不能當回填。"""
    try:
        r = tl._git(root, "status", "--porcelain", "--", path.name)
        return r.returncode != 0 or bool(r.stdout.strip())
    except Exception:
        return True


def _backfill_items(root=ROOT):
    """
    (檔案, 腳本, 設定, 格子) —— 每一份實證檔各一筆；backtest_results 每個 run 各一筆。
    換股間隔只從資料本身讀（run 自己的 every／label／method），讀不到就留空、不拿 meta 去猜。
    backtest_results 的分盤勢表不回填：檔案裡那一塊是沿用更早的執行（期數對不上本 run），來源不明。
    """
    root = Path(root)
    items = []

    def load(name):
        p = root / name
        return (p, json.loads(p.read_text(encoding="utf-8"))) if p.exists() else (p, None)

    p, d = load("strategy_comparison.json")
    if d:
        items.append((p, "strategy_comparison.py",
                      {"every": d.get("every"), "periods": d.get("generated_periods"), "topn": d.get("topn")},
                      tl.cells_strategy_comparison(d)))
    p, d = load("backtest_results.json")
    if d:
        for run_key, run in (d.get("runs") or {}).items():
            items.append((p, "backtest_research.py",
                          {"run": run_key, "label": run.get("label"), "periods": run.get("periods")},
                          tl.cells_backtest_run(run, regime=False)))
    p, d = load("factor_model_results.json")
    if d:
        items.append((p, "factor_model_research.py",
                      {"periods": d.get("generated_periods"), "topn": d.get("topn")},
                      tl.cells_factor_models(d)))
    p, d = load("trend_score_thresholds.json")
    if d:
        items.append((p, "trend_score_buckets.py", {"every": d.get("every"), "periods": d.get("periods")},
                      tl.cells_trend_buckets(d)))
    p, d = load("score_thresholds.json")
    if d:
        items.append((p, "score_threshold_analysis.py", {"periods": d.get("periods")},
                      tl.cells_score_thresholds(d)))
    p, d = load("portfolio_sim.json")
    if d:
        items.append((p, "portfolio_sim.py",
                      {"strategy": d.get("strategy"), "topn": d.get("topn"), "grid": d.get("grid"),
                       "years": d.get("years")},
                      tl.cells_portfolio_sim(d)))
    return items


def backfill(root=ROOT, ledger=None):
    """
    每個檔案只補一次：紀錄簿裡已經有任何一筆（回填或研究腳本）寫過這個檔名，就不再補 ——
    之後的內容都是研究腳本自己記的，再補會把同一次執行算兩次。有未提交修改的檔案也不補。
    回傳新增的筆數。
    """
    root = Path(root)
    ledger = Path(ledger or tl.ledger_path())
    ok, problems = tl.verify(ledger)
    if not ok:
        print("❌ 紀錄簿有問題，先修好再回填：")
        for p in problems[:5]:
            print("   ", p)
        return 0
    seen = {name for e in tl.load(ledger) for name in (e.get("outputs") or {})}
    n_new = 0
    for path, script, cfg, cells in _backfill_items(root):
        label = f"{path.name} {cfg.get('run', '')}".strip()
        if path.name in seen:
            print(f"  已經在紀錄簿裡：{label}")
            continue
        if _uncommitted(root, path):
            print(f"  ⚠️ 不補 {label}：檔案有未提交的修改（或還沒進版控），不是已提交的歷史")
            continue
        git, ts = _git_last(root, path)
        e = tl.record(script, cells, config={"backfill": path.name, **cfg}, source="backfill",
                      note=BACKFILL_NOTE, ts=ts, git=git, outputs=[path], path=ledger)
        n_new += 1
        print(f"  補記 {label}：{len(cells)} 格（第 {e['seq'] + 1} 筆）")
    print(f"回填完成：新增 {n_new} 筆")
    return n_new


def show_summary():
    entries = tl.load()
    if not entries:
        print("紀錄簿是空的。研究腳本跑完會自動記；既有的實證檔可以用 --backfill 補記。")
        return
    ok, problems = tl.verify()
    hist = tl.history_problems(ROOT)
    print(f"紀錄簿 {tl.ledger_path().name}：{len(entries)} 筆、"
          f"{sum(len(e.get('cells') or ()) for e in entries)} 格；"
          f"雜湊鏈 {'✅ 完整' if ok else '❌ 有問題'}；已提交的部分 {'✅ 沒被改' if not hist else '❌ 被改過'}")
    for p in (problems + hist)[:5]:
        print("   ", p)
    dirty = sum(1 for e in entries if (e.get("git") or {}).get("dirty"))
    if dirty:
        print(f"⚠️ 其中 {dirty} 筆是在有未提交程式修改時跑的（結果無法從 commit 重現）")
    rows = tl.summary(entries)
    print()
    print(f"{'腳本':<28}{'家族':<18}{'執行':>5}{'試驗':>6}{'有t值':>6}{'算得出p':>8}"
          f"{'單看顯著':>9}{'Holm後':>7}   最大 |t| 的那一格")
    for r in rows:
        b = r["best"]
        if b is None:
            best = "—"
        else:
            p = f"p={b['p']:.4f}" if b["p"] is not None else "p 算不出來"
            best = f"{b['name']} {b['horizon']}日 t={b['t']:+.2f} {p} → Holm {b['p_holm']:.3f}"
        print(f"{r['script']:<28}{r['family']:<18}{r['runs']:>5}{r['trials']:>6}{r['with_t']:>6}"
              f"{r['testable']:>8}{r['sig_raw']:>9}{r['sig_holm']:>7}   {best}")
        if r["holm_floor_hit"]:
            print(f"{'':<46}⚠️ 這個家族有 {r['with_t']} 個 t，模擬 p 值的下限乘上去已超過 0.05，"
                  "Holm 之後不可能顯著")
    print("\n單看顯著：只看單一格的校準門檻。Holm 後：在同一家族所有有 t 值的試驗一起校正"
          "（算不出 p 的以 p=1 計入）。")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--verify", action="store_true", help="只檢查紀錄簿（雜湊鏈＋已提交的部分）")
    g.add_argument("--backfill", action="store_true", help="把還沒進紀錄簿的實證檔補記進來")
    args = ap.parse_args()
    if args.verify:
        ok, problems = tl.verify()
        problems += tl.history_problems(ROOT)
        print("✅ 紀錄簿完整" if not problems else "❌ 紀錄簿有問題：")
        for p in problems:
            print("   ", p)
        sys.exit(0 if not problems else 1)
    if args.backfill:
        backfill()
        return
    show_summary()


if __name__ == "__main__":
    main()
