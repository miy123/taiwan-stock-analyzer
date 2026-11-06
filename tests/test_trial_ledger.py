"""
試驗紀錄簿（services/trial_ledger.py、research_ledger.py、check_consistency 第 5 項）的測試。
不用 pytest，直接執行：

    python3 -B tests/test_trial_ledger.py

一律寫到暫存檔（環境變數 RESEARCH_LEDGER）與暫存的 git 倉庫，不碰專案的 research_ledger.jsonl。
每一項都是「壞掉就會讓多重檢定的分母不可信」的性質：
  1. 寫入與讀回、雜湊鏈、序號；結尾壞掉（寫到一半、少換行、多空行）拒絕再寫；非 UTF-8 不讓檢查當掉
  2. 不小心的改寫、刪除、調換、塞入抓得到；把整條鏈重算過的改寫，靠 git 歷史抓
  3. 多支程式同時寫入，不會掉筆、不會把鏈接錯；最後一行超過 64 KB 也接得對
  4. 試驗的定義：同一格同一組設定只算一次（取最新）；換設定、換家族、換持有期都是另一個試驗
  5. Holm 在整個家族所有有 t 的試驗一起做（算不出 p 的以 p=1 計入），最強一格看 |t|
  6. 各研究腳本輸出的取出函式：實際輸出格式的每一個配對檢定都要記到；t 用 Newey-West（不是 t_raw）
  7. 回填：每個檔案只補一次、研究腳本寫過的不補、有未提交修改的不補、不拿 meta 猜換股間隔
  8. 研究腳本只寫不讀；寫入訊息印到 stderr、不含序號（stdout 不因紀錄簿變長而改變）
"""

import contextlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

TMP = Path(tempfile.mkdtemp(prefix="ledger_test_"))
os.environ["RESEARCH_LEDGER"] = str(TMP / "default.jsonl")      # 防呆：任何漏傳 path 的呼叫都寫到這裡

from services import trial_ledger as tl                             # noqa: E402
from services.backtest_stats import p_value, holm, NULL_REPS       # noqa: E402
import research_ledger as rl                                       # noqa: E402

PY = sys.executable
G = {"commit": None, "dirty": None}
FIXTURE = ROOT / "tests" / "fixtures" / "strategy_comparison_sample.json"


def fresh(name):
    p = TMP / f"{name}.jsonl"
    if p.exists():
        p.unlink()
    return p


def cells_a():
    return [tl.cell("strategy", "trend", 60, 2.5, 179, 5, 5.3),
            tl.cell("strategy", "lowpe", 20, -3.1, 179, 5, -1.2),
            tl.cell("bucket", "90-100", 60, None, 139, 5, 5.1)]


def git_repo(name):
    d = TMP / name
    if d.exists():
        shutil.rmtree(d)
    d.mkdir()
    for args in (["init", "-q"], ["config", "user.email", "t@t"], ["config", "user.name", "t"],
                 ["config", "commit.gpgsign", "false"]):
        subprocess.run(["git", "-C", str(d), *args], check=True, capture_output=True)
    return d


def commit(d, msg="c"):
    subprocess.run(["git", "-C", str(d), "add", "-A"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(d), "commit", "-q", "-m", msg], check=True, capture_output=True)


def rechain(lines):
    """把一串紀錄重新編號、重算 prev／hash —— 有心人改寫時會做的事。"""
    out, prev = [], tl.GENESIS
    for i, ln in enumerate(lines):
        r = json.loads(ln)
        r["seq"], r["prev"] = i, prev
        r["hash"] = tl._digest(r)
        prev = r["hash"]
        out.append(tl._canon(r) + "\n")
    return out


# ════════════════════════════════════════════════════════════════════════
# 1　寫入、讀回、結尾
# ════════════════════════════════════════════════════════════════════════

def test_ledger_path_override():
    assert tl.ledger_path() == TMP / "default.jsonl", "測試要寫到暫存檔，不能碰專案的紀錄簿"


def test_record_load_verify():
    p = fresh("basic")
    for i in range(3):
        e = tl.record("strategy_comparison.py", cells_a(), config={"years": 5.0, "i": i},
                      argv=["--years", "5"], snapshot={"id": "S1", "asof": "2026-10-21",
                                                       "content_sha256": "x" * 64, "extra": 1},
                      git={"commit": "abc", "dirty": False}, path=p)
        assert e["seq"] == i
    rows = tl.load(p)
    assert [r["seq"] for r in rows] == [0, 1, 2]
    assert rows[0]["prev"] == tl.GENESIS and rows[1]["prev"] == rows[0]["hash"]
    assert rows[2]["snapshot"] == {"id": "S1", "asof": "2026-10-21", "content_sha256": "x" * 64}
    assert rows[1]["cells"][2]["t"] is None and rows[1]["cells"][0]["horizon"] == 60
    assert tl.verify(p) == (True, [])
    assert tl.verify(TMP / "missing.jsonl") == (True, []), "沒有紀錄簿＝空的、完整"


def test_broken_tail_refuses_to_append():
    base = fresh("tail")
    for i in range(3):
        tl.record("x.py", cells_a(), config={"i": i}, git=G, path=base)
    good = base.read_bytes()
    cases = {
        "少了最後的換行": good[:-1],
        "最後一行寫到一半": good[:-40],
        "結尾多一行空行": good + b"\n",
    }
    for name, data in cases.items():
        p = TMP / f"tail_{len(data)}.jsonl"
        p.write_bytes(data)
        try:
            tl.record("x.py", cells_a(), config={"i": 9}, git=G, path=p)
            raise AssertionError(f"{name}：應該拒絕再寫")
        except tl.LedgerError:
            pass
        assert p.read_bytes() == data, f"{name}：拒絕時不能動到檔案"
        ok, problems = tl.verify(p)
        assert not ok, f"{name}：verify 要回報"
        with contextlib.redirect_stderr(io.StringIO()):
            assert tl.record_quietly("x.py", cells_a(), config={}, git=G, path=p) is None
    # 空行只報一次，不連帶讓後面每一行都報序號錯
    lines = good.split(b"\n")
    p = TMP / "tail_blank_mid.jsonl"
    p.write_bytes(b"\n".join(lines[:1] + [b""] + lines[1:]))
    ok, problems = tl.verify(p)
    assert not ok and len(problems) == 1 and "空行" in problems[0], problems
    assert len(tl.load(p)) == 3
    # 非 UTF-8：回報、不當掉
    p = TMP / "tail_bytes.jsonl"
    p.write_bytes(good + b"\xff\xfe\n")
    ok, problems = tl.verify(p)
    assert not ok and any("UTF-8" in x for x in problems)
    assert len(tl.load(p)) == 3


def test_long_last_line():
    """最後一筆超過 64 KB（往回讀一塊讀不完）也要接得對。"""
    p = fresh("long")
    tl.record("x.py", cells_a(), config={}, git=G, path=p)
    big = [tl.cell("f", f"name{i:05d}", 20, 1.0, 100, 5, 0.1) for i in range(1500)]
    tl.record("x.py", big, config={"big": 1}, git=G, path=p)
    assert len(p.read_bytes().split(b"\n")[1]) > 1 << 16
    e = tl.record("x.py", cells_a(), config={"after": 1}, git=G, path=p)
    assert e["seq"] == 2 and tl.verify(p) == (True, [])


# ════════════════════════════════════════════════════════════════════════
# 2　改寫偵測
# ════════════════════════════════════════════════════════════════════════

def _lines(p):
    return p.read_text(encoding="utf-8").splitlines(keepends=True)


def test_tamper_detection():
    base = fresh("tamper")
    for i in range(4):
        tl.record("x.py", cells_a(), config={"i": i}, git=G, path=base)
    good = _lines(base)
    cases = {}
    e = json.loads(good[1])
    e["cells"][0]["t"] = 9.9
    cases["改內容"] = good[:1] + [json.dumps(e, ensure_ascii=False) + "\n"] + good[2:]
    e2 = json.loads(good[1])
    e2["cells"][0]["t"] = 9.9
    e2["hash"] = tl._digest(e2)
    cases["改內容並重算自己的 hash"] = good[:1] + [tl._canon(e2) + "\n"] + good[2:]
    cases["刪中間一行"] = good[:1] + good[2:]
    cases["調換兩行"] = [good[0], good[2], good[1], good[3]]
    cases["塞一行亂碼"] = good[:2] + ["not json\n"] + good[2:]
    # 刪一行、後面重接 prev／hash 但沒重新編號：只剩序號露餡
    rest, prev = [], json.loads(good[0])["hash"]
    for ln in good[2:]:
        r = json.loads(ln)
        r["prev"] = prev
        r["hash"] = tl._digest(r)
        prev = r["hash"]
        rest.append(tl._canon(r) + "\n")
    cases["刪一行後重接雜湊鏈（序號沒改）"] = good[:1] + rest
    for i, (name, lines) in enumerate(cases.items()):
        p = TMP / f"tamper_{i}.jsonl"
        p.write_text("".join(lines), encoding="utf-8")
        ok, problems = tl.verify(p)
        assert not ok and problems, f"{name} 應該被抓到"
    # 整條鏈重算過（連序號）：verify 看不出來 —— 這正是要靠 git 歷史的原因
    p = TMP / "tamper_full_rechain.jsonl"
    p.write_text("".join(rechain(good[:1] + good[2:])), encoding="utf-8")
    assert tl.verify(p) == (True, []), "整條鏈重算過的改寫 verify 抓不到（文件也這樣寫）"
    old, now = "".join(good), "".join(good[:2])
    assert not tl.is_prefix(old, now) and tl.is_prefix(now, old)


def test_git_history_catches_rechained_rewrites():
    d = git_repo("hist")
    led = d / tl.LEDGER_NAME
    (d / "a.py").write_text("x = 1\n")
    commit(d, "init")
    assert tl.history_problems(d) == [], "還沒有紀錄簿"
    for i in range(3):
        tl.record("x.py", [tl.cell("f", "A", 20, 0.3 * i, 100, 5, 0.1)], config={"i": i}, git=G, path=led)
        commit(d, f"run {i}")
    assert tl.history_problems(d) == []
    tl.record("x.py", cells_a(), config={"new": 1}, git=G, path=led)
    assert tl.history_problems(d) == [], "還沒提交的新紀錄是往後加，合法"
    # 工作目錄裡改寫已提交的部分（而且整條鏈重算過，verify 看不出來）
    good = _lines(led)
    led.write_text("".join(rechain(good[:1] + good[2:])), encoding="utf-8")
    assert tl.verify(led) == (True, [])
    assert any("工作目錄" in x for x in tl.history_problems(d))
    # 改寫之後還提交：歷史上那一版不是下一版的開頭
    commit(d, "rewrite")
    assert any("改寫或截掉" in x for x in tl.history_problems(d))
    # 刪掉紀錄簿也抓得到
    d2 = git_repo("hist_del")
    led2 = d2 / tl.LEDGER_NAME
    tl.record("x.py", cells_a(), config={}, git=G, path=led2)
    commit(d2, "first")
    led2.unlink()
    commit(d2, "delete")
    assert any("刪掉" in x for x in tl.history_problems(d2))
    # 沒有 git：只回空清單、不當掉
    nogit = TMP / "nogit"
    nogit.mkdir(exist_ok=True)
    assert tl.history_problems(nogit) == []


def test_check_consistency_uses_history():
    """check_consistency 第 5 項＝verify＋git 歷史（拿掉歷史比對要被抓到）。"""
    import check_consistency as cc
    src = Path(cc.__file__).read_text(encoding="utf-8")
    body = src[src.index("def check_ledger"):src.index("def main")]
    assert "history_problems" in body and "verify" in body


# ════════════════════════════════════════════════════════════════════════
# 3　同時寫入
# ════════════════════════════════════════════════════════════════════════

def test_concurrent_appends():
    p = fresh("concurrent")
    code = ("import sys; sys.path.insert(0, %r)\n"
            "from services import trial_ledger as tl\n"
            "for i in range(15):\n"
            "    tl.record('w.py', [tl.cell('f', 'n', 20, 1.0, 100, 5, 0.1)], config={'w': %%d, 'i': i},\n"
            "              git={'commit': None, 'dirty': None}, path=%r)\n") % (str(ROOT), str(p))
    procs = [subprocess.Popen([PY, "-B", "-c", code % w]) for w in range(6)]
    for pr in procs:
        assert pr.wait(timeout=120) == 0
    rows = tl.load(p)
    assert len(rows) == 6 * 15, len(rows)
    assert sorted(r["seq"] for r in rows) == list(range(90))
    assert tl.verify(p)[0]


# ════════════════════════════════════════════════════════════════════════
# 4～5　試驗的定義與 Holm
# ════════════════════════════════════════════════════════════════════════

def test_trial_definition_and_holm():
    p = fresh("trials")
    tl.record("s.py", [tl.cell("fam", "A", 60, 1.0, 179, 5, 1.0)], config={"years": 5}, git=G, path=p)
    tl.record("s.py", [tl.cell("fam", "A", 60, 3.4, 179, 5, 4.0)], config={"years": 5}, git=G, path=p)
    tl.record("s.py", [tl.cell("fam", "A", 60, 0.5, 179, 5, 0.3),
                       tl.cell("fam", "B", 20, -3.9, 179, 5, -1.0),     # |t| 最大但是負的
                       tl.cell("fam", "C", 20, None, 179, 5, 0.2),      # 沒有 t：只算試驗數
                       tl.cell("fam", "D", 20, 2.2, 179, None, 0.2)],   # 有 t、算不出 p：p=1 進 Holm
              config={"years": 3}, git=G, path=p)
    tl.record("t.py", [tl.cell("other", "Z", 20, 2.0, 100, 5, 1.0)], config={}, git=G, path=p)
    rows = {(r["script"], r["family"]): r for r in tl.summary(tl.load(p))}
    r = rows[("s.py", "fam")]
    assert r["runs"] == 3 and r["trials"] == 5 and r["with_t"] == 4 and r["testable"] == 3
    pv = {"A5": p_value(3.4, 179, 60, 5), "A3": p_value(0.5, 179, 60, 5), "B3": p_value(-3.9, 179, 20, 5),
          "D3": 1.0}
    adj = holm(pv)
    assert r["sig_raw"] == sum(1 for k, v in pv.items() if k != "D3" and v <= 0.05)
    assert r["sig_holm"] == sum(1 for v in adj.values() if v <= 0.05)
    assert r["best"]["name"] == "B" and r["best"]["t"] == -3.9, "最強一格看 |t|"
    assert abs(r["best"]["p_holm"] - adj["B3"]) < 1e-12
    assert rows[("t.py", "other")]["trials"] == 1, "不同腳本是不同家族"
    assert not r["holm_floor_hit"]


def test_trial_key_separates_family_and_horizon():
    p = fresh("keys")
    tl.record("s.py", [tl.cell("f1", "X", 20, 1.0, 179, 5), tl.cell("f1", "X", 60, 1.0, 179, 5),
                       tl.cell("f2", "X", 20, 1.0, 179, 5)], config={}, git=G, path=p)
    assert len(tl.latest_trials(tl.load(p))) == 3
    rows = {r["family"]: r for r in tl.summary(tl.load(p))}
    assert rows["f1"]["trials"] == 2 and rows["f2"]["trials"] == 1


def test_holm_floor_warning():
    p = fresh("floor")
    m = int(0.05 * (NULL_REPS + 1)) + 1
    tl.record("s.py", [tl.cell("big", f"c{i}", 20, 1.0, 179, 5) for i in range(m)], config={}, git=G, path=p)
    r = tl.summary(tl.load(p))[0]
    assert r["holm_floor_hit"] and r["sig_holm"] == 0


# ════════════════════════════════════════════════════════════════════════
# 6　取出函式
# ════════════════════════════════════════════════════════════════════════

def _paired_dicts(x, path=""):
    if isinstance(x, dict):
        if {"t", "p_value", "mean_diff"} <= set(x):
            yield path, x
        for k, v in x.items():
            yield from _paired_dicts(v, f"{path}/{k}")


def test_extractors_real_strategy_payload():
    """實際輸出格式（完整預設設定跑出來的、裁剪過）：每一個配對檢定都要變成一格，t 與期數照抄。"""
    p = json.loads(FIXTURE.read_text(encoding="utf-8"))
    cells = tl.cells_strategy_comparison(p)
    diffs = [c for c in cells if c["kind"] == "diff"]
    found = list(_paired_dicts(p))
    assert len(found) == 11 and len(diffs) == len(found), (len(found), len(diffs))
    fams = {c["family"] for c in diffs}
    assert fams == {"paired_vs_trend", "paired_cross", "paired_addon_pe"}, fams
    by = {(c["family"], c["name"], c["horizon"]): c for c in diffs}
    for path, pt in found:
        parts = path.strip("/").split("/")
        if parts[0] == "strategies":
            key = ("paired_vs_trend", parts[1], int(parts[2][1:]))
        elif parts[0] == "cross_screen":
            key = ("paired_cross", parts[2], int(re.search(r"h(\d+)$", parts[3]).group(1)))
        else:
            key = ("paired_addon_pe", parts[1], int(parts[2][1:]))
        c = by[key]
        assert c["t"] == tl._num(pt["t"]) and c["n"] == tl._int(pt["n"]), (key, c, pt)
    for k, rec in p["strategies"].items():
        for hk, r in rec.items():
            if re.fullmatch(r"h\d+", hk) and isinstance(r, dict):
                c = next(c for c in cells if c["family"] == "strategy" and c["name"] == k
                         and c["horizon"] == int(hk[1:]))
                assert c["t"] == tl._num(r["t"]) != tl._num(r.get("t_raw")), "t 要用 Newey-West"
                assert c["n"] == r["periods"] and c["every"] == p["every"]
    assert all(c["family"] != "walk_forward" for c in tl.cells_strategy_comparison(p, walk_forward=False))


def test_extractors_on_committed_evidence():
    """專案裡實際的實證檔：t 照抄 Newey-West 的欄位（不是 t_raw）、持有期與期數正確。"""
    def load(name):
        return json.loads((ROOT / name).read_text(encoding="utf-8"))
    sc = load("strategy_comparison.json")
    cells = tl.cells_strategy_comparison(sc)
    n_strat = sum(1 for rec in sc["strategies"].values() for k, v in rec.items()
                  if re.fullmatch(r"h\d+", k) and isinstance(v, dict))
    assert sum(1 for c in cells if c["family"] == "strategy") == n_strat > 0
    br = load("backtest_results.json")
    for run in br["runs"].values():
        bc = tl.cells_backtest_run(run, regime=False)
        rows = [(name, int(h), r) for name, hs in run["models"].items() for h, r in hs.items()
                if str(h).isdigit()]
        assert len(bc) == len(rows) > 0
        own = run.get("every") or tl._every_from({}, run.get("label"), run.get("method"))
        for c, (name, h, r) in zip(bc, rows):
            assert (c["name"], c["horizon"], c["t"], c["n"], c["every"]) == \
                (name, h, tl._num(r["t_stat"]), r["periods"], own), (c, r)
    tb = load("trend_score_thresholds.json")
    for c in tl.cells_trend_buckets(tb):
        r = next(r for r in tb["buckets"][str(c["horizon"])]["rows"] if r["range"] == c["name"])
        assert c["t"] == tl._num(r["t"]) and c["n"] == r["periods"] and c["every"] == tb["every"]
    fm = load("factor_model_results.json")
    for c in tl.cells_factor_models(fm):
        assert c["t"] == tl._num(fm["models"][c["name"]][f"h{c['horizon']}"]["t"])
    assert all(c["n"] is None for c in tl.cells_score_thresholds(load("score_thresholds.json")))
    ps = tl.cells_portfolio_sim(load("portfolio_sim.json"), exit_every=10)
    assert all(c["every"] == int(c["name"][1:-1]) for c in ps if c["family"] == "interval")
    assert all(c["every"] == 10 and c["n"] is None for c in ps if c["family"] == "exit_rule")


# ════════════════════════════════════════════════════════════════════════
# 7　回填
# ════════════════════════════════════════════════════════════════════════

def test_backfill_rules():
    d = git_repo("bf")
    for name in ("strategy_comparison.json", "backtest_results.json", "trend_score_thresholds.json"):
        shutil.copy2(ROOT / name, d / name)
    commit(d, "evidence")
    led = TMP / "bf_ledger.jsonl"
    if led.exists():
        led.unlink()
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        n1 = rl.backfill(root=d, ledger=led)
        n2 = rl.backfill(root=d, ledger=led)
    br = json.loads((d / "backtest_results.json").read_text(encoding="utf-8"))
    assert n1 == 2 + len(br["runs"]) and n2 == 0, "每個檔案只補一次"
    rows = tl.load(led)
    assert all(r["source"] == "backfill" and r["git"]["commit"] for r in rows)
    assert not any(c["family"] == "regime" for r in rows for c in r["cells"]), "來源不明的盤勢表不回填"
    # 換股間隔只從 run 本身讀：沒有的就留空，不拿 meta 猜
    for r in rows:
        if r["script"] == "backtest_research.py":
            run = br["runs"][r["config"]["run"]]
            own = run.get("every") or tl._every_from({}, run.get("label"), run.get("method"))
            assert all(c["every"] == own for c in r["cells"])
    # 研究腳本寫過的檔案、有未提交修改的檔案都不補
    shutil.copy2(ROOT / "score_thresholds.json", d / "score_thresholds.json")
    shutil.copy2(ROOT / "portfolio_sim.json", d / "portfolio_sim.json")
    commit(d, "more")
    tl.record("portfolio_sim.py", [], config={}, git=G, outputs=[d / "portfolio_sim.json"], path=led)
    st = json.loads((d / "score_thresholds.json").read_text(encoding="utf-8"))
    st["periods"] = (st.get("periods") or 0) + 1                                # 內容有效、只是沒提交
    (d / "score_thresholds.json").write_text(json.dumps(st, ensure_ascii=False), encoding="utf-8")
    assert rl._backfill_items(d), "改過的檔案仍然取得出格子（所以是「未提交」這條規則擋下的）"
    with contextlib.redirect_stdout(out):
        n3 = rl.backfill(root=d, ledger=led)
    assert n3 == 0, out.getvalue()
    # 紀錄簿壞了就不補
    led.write_bytes(led.read_bytes()[:-1])
    with contextlib.redirect_stdout(out):
        assert rl.backfill(root=d, ledger=led) == 0


def test_git_state_dirty():
    d = git_repo("dirty")
    (d / "a.py").write_text("x = 1\n")
    commit(d)
    assert tl._git_state(d) == {"commit": tl._git(d, "rev-parse", "HEAD").stdout.decode().strip(), "dirty": False}
    (d / "a.py").write_text("x = 2\n")
    assert tl._git_state(d)["dirty"] is True
    assert tl._git_state(TMP / "nogit") == {"commit": None, "dirty": None}


# ════════════════════════════════════════════════════════════════════════
# 8　研究腳本
# ════════════════════════════════════════════════════════════════════════

def test_outputs_hash_and_quiet_failure():
    p = fresh("outputs")
    out = TMP / "result.json"
    out.write_text('{"a": 1}', encoding="utf-8")
    e = tl.record("s.py", [], outputs=[out, TMP / "nope.json"], git=G, path=p)
    assert e["outputs"] == {"result.json": tl._sha256_file(out)}, "不存在的輸出檔不記"
    bad = TMP / "a_dir"
    bad.mkdir(exist_ok=True)
    old = os.environ["RESEARCH_LEDGER"]
    os.environ["RESEARCH_LEDGER"] = str(bad)
    err = io.StringIO()
    try:
        with contextlib.redirect_stderr(err):
            assert tl.record_quietly("s.py", []) is None
    finally:
        os.environ["RESEARCH_LEDGER"] = old
    assert "寫入失敗" in err.getvalue()


def test_status_line_goes_to_stderr_without_seq():
    """stdout 是研究結果；寫入訊息不能印在那裡，也不能含序號（否則同一份快照重跑 stdout 會不同）。"""
    p = fresh("quiet")
    os.environ["RESEARCH_LEDGER"], old = str(p), os.environ["RESEARCH_LEDGER"]
    out, err = io.StringIO(), io.StringIO()
    try:
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            for _ in range(2):
                tl.record_quietly("s.py", cells_a(), config={}, git=G)
    finally:
        os.environ["RESEARCH_LEDGER"] = old
    assert out.getvalue() == ""
    lines = err.getvalue().splitlines()
    assert len(lines) == 2 and lines[0] == lines[1], lines


def test_research_scripts_only_write():
    """研究腳本只呼叫寫入，不讀紀錄簿 —— 否則輸出會隨紀錄簿變長而改變，同一份快照重跑就不再逐位元相同。"""
    scripts = ["strategy_comparison.py", "portfolio_sim.py", "backtest_research.py",
               "factor_model_research.py", "trend_score_buckets.py", "score_threshold_analysis.py",
               "score_value_analysis.py", "validate_runup_penalty.py"]
    for s in scripts:
        src = (ROOT / s).read_text(encoding="utf-8")
        assert "ledger.record_quietly(" in src, f"{s} 沒有寫進紀錄簿"
        for bad in ("ledger.load(", "ledger.summary(", "ledger.latest_trials(", "ledger.verify(",
                    "ledger.history_problems("):
            assert bad not in src, f"{s} 讀了紀錄簿（{bad}）"
    src = (ROOT / "backtest_research.py").read_text(encoding="utf-8")
    assert "regime=False" in src, "沿用舊檔的盤勢表不能記成這一次的結果"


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
