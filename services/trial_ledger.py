"""
試驗紀錄簿 —— 每一次研究執行測了什麼、用什麼設定、結果如何，一次一行、只能往後加。

## 為什麼要有

第 2 步的校準門檻只處理了「持有期重疊」，沒有處理「試了幾次」。研究歷史上試過幾百種規格，
挑出最好的那一個，它的 t 本來就會偏大（同時比 22 個相關模型時，最大 t 的 5% 門檻約 3.9）。
要校正多重檢定，先得知道分母：到底試過幾個假設。以前沒有記，所以這個數字算不出來。

## 做法

  · `research_ledger.jsonl`（專案根目錄，進版控）：研究腳本每跑完一次寫一行 ——
    時間、腳本、設定、git 版本與有沒有未提交的程式修改、價格快照、輸出檔的 sha256，
    以及這次看過的每一格（家族／名稱／持有期／t／期數／換股間隔／估計值），
    包括只印在畫面上、沒有存進輸出檔的檢定。
  · **只能往後加**：每一行帶前一行的雜湊、序號連號。`verify()` 抓得到不小心的改寫、刪除、調換、
    塞入與寫到一半的行；但有心人可以把整條鏈重算一遍，所以真正的保證來自 git：
    `history_problems()` 要求每一版**已提交**的紀錄簿都是下一版的開頭（check_consistency 第 5 項）。
    還沒提交的紀錄沒有這層保護 —— 紀錄簿要跟著實證檔一起提交。
  · **腳本只寫不讀**：輸出檔不會因為紀錄簿變長而改變（同一份快照重跑仍逐位元相同）；
    寫入成功的訊息印到 stderr，也不影響輸出。多重檢定的校正在讀的時候才算（`summary()`）。

## 什麼算一次「試驗」

同一支腳本、同一個家族、同一格（名稱＋持有期）、同一組設定（argparse 的參數，不含要用哪一份
價格快照）就是同一個試驗；換了任何設定（年數、換股間隔、股票池、成交時點、相位…）就是另一個。
同一個試驗重跑只算一次、取最新的結果。三個例外都讓校正偏保守，不會偏寬：
  · 回填的歷史試驗設定記法不同（程式也不同），之後重跑同一個規格會另算一次；
  · 新增命令列參數之後，同樣的規格會變成新的試驗；
  · ⚠️ 反過來：靠**改程式**而不是改參數去試不同規格，紀錄簿會把它們當成同一個試驗、只留最新一次 ——
    要讓分母正確，規格要做成命令列參數。

沒有 t 值的格子（分數分桶表、持倉模擬的年化超額、分盤勢的平均）也記：它們同樣被拿來做過決定，
只是不進顯著性的校正。
"""

import fcntl
import hashlib
import json
import math
import os
import re
import subprocess
import sys
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
LEDGER_NAME = "research_ledger.jsonl"
GENESIS = "0" * 64
VERSION = 1


class LedgerError(RuntimeError):
    """紀錄簿的狀態不允許再寫（例如最後一行寫到一半）—— 先修好再寫，不要接在壞掉的行後面。"""


def ledger_path():
    """紀錄簿位置。測試用環境變數 RESEARCH_LEDGER 指到別處，不要碰到專案的那一份。"""
    return Path(os.environ.get("RESEARCH_LEDGER") or (ROOT / LEDGER_NAME))


# ════════════════════════════════════════════════════════════════════════
# 寫
# ════════════════════════════════════════════════════════════════════════

def _canon(obj):
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _digest(entry):
    body = {k: v for k, v in entry.items() if k != "hash"}
    return hashlib.sha256(_canon(body).encode("utf-8")).hexdigest()


def _num(x, nd=4):
    try:
        x = float(x)
    except (TypeError, ValueError):
        return None
    return round(x, nd) if math.isfinite(x) else None


def _int(x):
    try:
        x = int(x)
    except (TypeError, ValueError):
        return None
    return x if x > 0 else None


def cell(family, name, horizon=None, t=None, n=None, every=None, estimate=None, kind="excess"):
    """
    一格。family＝同一類比較（例如策略、模型、分數分桶）；name＝這一格是誰；horizon＝持有幾個交易日；
    t＝Newey-West t（沒有就 None）；n＝檢定用的期數（沒有檢定就 None）；every＝換股間隔（交易日）；
    estimate＝估計值（例如平均超額 %）。
    """
    return {"family": str(family), "name": str(name), "horizon": _int(horizon),
            "t": _num(t), "n": _int(n), "every": _int(every),
            "estimate": _num(estimate), "kind": str(kind)}


def _git(root, *args):
    return subprocess.run(["git", "-C", str(root), *args], capture_output=True, timeout=20)


def _git_state(root=None):
    """目前的 commit，以及有沒有未提交的 .py 修改（有的話，這次結果不能從 commit 重現）。"""
    root = root or ROOT
    try:
        sha = _git(root, "rev-parse", "HEAD")
        if sha.returncode != 0:
            return {"commit": None, "dirty": None}
        st = _git(root, "status", "--porcelain", "--", "*.py")
        return {"commit": sha.stdout.decode().strip() or None, "dirty": bool(st.stdout.strip())}
    except Exception:
        return {"commit": None, "dirty": None}


def _sha256_file(p):
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _tail_state(f):
    """
    回傳 (最後一筆的 hash, 下一筆的序號)。檔案不是「空的」或「以一筆完整紀錄＋換行結尾」就拒絕寫：
    接在寫到一半的行後面會把兩筆黏成一行（而且還回報寫入成功），接在空行後面會讓序號對不上。
    從檔尾往回讀，不把整份讀進來（紀錄簿會越來越長）。
    """
    f.seek(0, os.SEEK_END)
    size = f.tell()
    if size == 0:
        return GENESIS, 0
    f.seek(max(size - 2, 0))
    if f.read()[-2:] != b"}\n":
        raise LedgerError("紀錄簿的結尾不是一筆完整的紀錄（最後一行寫到一半、少了換行，或多了空行）。"
                          "先跑 `python3 research_ledger.py --verify` 找出問題、修好再寫。")
    block, data, pos = 1 << 16, b"", size
    while pos > 0:
        step = min(block, pos)
        pos -= step
        f.seek(pos)
        data = f.read(step) + data
        if data.count(b"\n") >= 2 or pos == 0:
            break
    last = data.rstrip(b"\n").split(b"\n")[-1]
    try:
        e = json.loads(last.decode("utf-8"))
        return e["hash"], int(e["seq"]) + 1
    except Exception as exc:
        raise LedgerError(f"紀錄簿最後一行讀不懂（{exc}）。先跑 --verify 找出問題、修好再寫。")


def config_of(args, drop=("snapshot",)):
    """argparse 的參數 → 這次試驗的設定（拿掉「用哪一份價格快照」這種不改變假設的選項）。"""
    d = dict(vars(args)) if not isinstance(args, dict) else dict(args)
    return {k: v for k, v in sorted(d.items()) if k not in drop}


def record(script, cells, config=None, argv=None, snapshot=None, outputs=(), source="run",
           note=None, ts=None, git=None, path=None):
    """
    寫一行。回傳寫入的那一筆（含 seq 與 hash）。
    outputs：這次寫出的檔案路徑（記 sha256，之後能確認實證檔就是這一次的產物）。
    寫入時鎖住檔案，兩支腳本同時跑完也不會把雜湊鏈接錯。紀錄簿結尾壞掉就丟 LedgerError。
    """
    path = Path(path or ledger_path())
    path.parent.mkdir(parents=True, exist_ok=True)
    outs = {}
    for p in outputs or ():
        p = Path(p)
        if p.exists():
            outs[p.name] = _sha256_file(p)
    entry = {
        "v": VERSION,
        "ts": ts or datetime.now().astimezone().isoformat(timespec="seconds"),
        "script": str(script),
        "source": source,
        "config": config or {},
        "argv": list(argv) if argv is not None else None,
        "git": git if git is not None else _git_state(),
        "snapshot": ({k: snapshot.get(k) for k in ("id", "asof", "content_sha256")}
                     if isinstance(snapshot, dict) else None),
        "outputs": outs,
        "note": note,
        "cells": list(cells),
    }
    return append_entry(entry, path)


def append_entry(entry, path):
    """
    把一筆接到 `path` 的雜湊鏈後面（補上 seq／prev／hash）並回傳。鎖住檔案寫，結尾壞掉就丟 LedgerError。
    試驗紀錄簿與向前紀錄（services/forward_log）共用這一份：鏈怎麼接只有一個實作，`verify()` 才驗得了兩邊。
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a+b") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        try:
            prev, seq = _tail_state(f)
            entry["seq"], entry["prev"] = seq, prev
            entry["hash"] = _digest(entry)
            f.seek(0, os.SEEK_END)
            f.write((_canon(entry) + "\n").encode("utf-8"))
            f.flush()
            os.fsync(f.fileno())
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)
    return entry


def record_quietly(*a, **kw):
    """
    研究腳本用：紀錄簿寫不進去只警告，不讓整次研究白跑（結果已經存檔了）。
    訊息印到 stderr、不含序號 —— 同一份快照重跑時，stdout 仍逐位元相同。
    """
    try:
        e = record(*a, **kw)
        print(f"已記入試驗紀錄簿：{len(e['cells'])} 格（{ledger_path().name}）", file=sys.stderr)
        return e
    except Exception as exc:
        print(f"⚠️ 試驗紀錄簿寫入失敗（結果檔已存出，但這次沒有記到）：{exc}", file=sys.stderr)
        return None


# ════════════════════════════════════════════════════════════════════════
# 讀與驗證
# ════════════════════════════════════════════════════════════════════════

def _raw_lines(path):
    with open(path, "rb") as f:
        data = f.read()
    return data, data.split(b"\n")


def load(path=None):
    """所有讀得懂的紀錄（空行、壞掉的行略過 —— 問題由 verify() 回報）。"""
    path = Path(path or ledger_path())
    if not path.exists():
        return []
    out = []
    for raw in _raw_lines(path)[1]:
        if not raw.strip():
            continue
        try:
            out.append(json.loads(raw.decode("utf-8")))
        except Exception:
            continue
    return out


def verify(path=None):
    """
    檢查雜湊鏈：每一行能解析、hash 對得上內容、prev 接得上前一筆、序號連號、檔案以換行結尾。
    空行只回報一次，不讓後面每一行都跟著報錯。
    ⚠️ 抓的是不小心的改動；把整條鏈重算過的改寫要靠 `history_problems()`（已提交的部分）。
    回傳 (ok, [問題說明])。
    """
    path = Path(path or ledger_path())
    if not path.exists():
        return True, []
    data, lines = _raw_lines(path)
    problems = []
    if data and not data.endswith(b"\n"):
        problems.append("最後一行沒有換行（可能寫到一半）")
    if lines and lines[-1] == b"":
        lines = lines[:-1]
    prev, k = GENESIS, 0
    for i, raw in enumerate(lines):
        if not raw.strip():
            problems.append(f"第 {i + 1} 行是空行（紀錄簿不會寫空行）")
            continue
        try:
            e = json.loads(raw.decode("utf-8"))
        except UnicodeDecodeError:
            problems.append(f"第 {i + 1} 行不是 UTF-8")
            prev, k = None, k + 1
            continue
        except json.JSONDecodeError:
            problems.append(f"第 {i + 1} 行不是合法的 JSON")
            prev, k = None, k + 1
            continue
        if not isinstance(e, dict) or "hash" not in e:
            problems.append(f"第 {i + 1} 行缺 hash")
            prev, k = None, k + 1
            continue
        if _digest(e) != e["hash"]:
            problems.append(f"第 {i + 1} 行的內容被改過（hash 對不上）")
        if prev is not None and e.get("prev") != prev:
            problems.append(f"第 {i + 1} 行接不上前一筆（中間被刪除、插入或調換）")
        if e.get("seq") != k:
            problems.append(f"第 {i + 1} 行的序號是 {e.get('seq')}，應該是 {k}")
        prev, k = e.get("hash"), k + 1
    return (not problems), problems


def is_prefix(old_text, new_text):
    """已提交的紀錄簿必須是現在這份的開頭 —— 只能往後加，不能截掉或改寫已提交的部分。"""
    return new_text.startswith(old_text)


def history_problems(root=None, name=LEDGER_NAME):
    """
    git 歷史（第一父鏈）上每一版紀錄簿都必須是下一版的開頭，最後一版必須是工作目錄這份的開頭。
    這才擋得住「把整條雜湊鏈重算一遍」的改寫 —— 只要改寫前的版本提交過。沒有 git 時回 []。
    """
    root = Path(root or ROOT)
    try:
        log = _git(root, "log", "--first-parent", "--reverse", "--format=%H", "--", name)
    except Exception:
        return []
    if log.returncode != 0:
        return []
    problems, prev = [], None
    for c in log.stdout.decode().split():
        shown = _git(root, "show", f"{c}:{name}")
        if shown.returncode != 0:
            problems.append(f"commit {c[:8]} 刪掉了紀錄簿")
            prev = ""
            continue
        text = shown.stdout.decode("utf-8", errors="replace")
        if prev is not None and not is_prefix(prev, text):
            problems.append(f"commit {c[:8]} 改寫或截掉了之前提交的紀錄")
        prev = text
    if prev is not None:
        p = root / name
        now = p.read_bytes().decode("utf-8", errors="replace") if p.exists() else ""
        if not is_prefix(prev, now):
            problems.append("工作目錄裡的紀錄簿改寫或截掉了已提交的部分")
    return problems


# ════════════════════════════════════════════════════════════════════════
# 多重檢定
# ════════════════════════════════════════════════════════════════════════

def trial_key(entry, c):
    return (entry["script"], c["family"], c["name"], c.get("horizon"), _canon(entry.get("config") or {}))


def latest_trials(entries):
    """{試驗: (格, 那一筆紀錄)}，同一個試驗取最新的一次。"""
    out = {}
    for e in entries:
        for c in e.get("cells") or ():
            out[trial_key(e, c)] = (c, e)
    return out


def summary(entries=None, alpha=0.05):
    """
    依「腳本 × 家族」彙總：跑過幾次、不同試驗幾個、有 t 值的幾個、算得出 p 的幾個，
    以及在**整個家族所有有 t 值的試驗**一起做 Holm 校正之後，還有幾個顯著。
    p 值用第 2 步的校準算法（依期數、持有天數、換股間隔模擬），所以與實證檔的判定一致；
    有 t 但算不出 p 的（例如沒記換股間隔的舊 run）以 p=1 計入 Holm 的分母 —— 偏保守，不偏寬。

    ⚠️ 校準 p 值的下限是 1/(NULL_REPS+1)。家族裡有 t 的試驗數 m 乘上這個下限超過 alpha 時，
       Holm 之後不可能顯著（`holm_floor_hit`）—— 那時要加模擬次數或縮小家族。
    """
    from services.backtest_stats import p_value, holm, NULL_REPS
    entries = load() if entries is None else entries
    runs = Counter(e["script"] for e in entries)
    fams = defaultdict(list)
    for k, (c, e) in latest_trials(entries).items():
        fams[(e["script"], c["family"])].append((k, c, e))
    rows = []
    for (script, fam), items in sorted(fams.items()):
        with_t = {k: c for k, c, _e in items if c.get("t") is not None}
        pv, raw = {}, {}
        for k, c in with_t.items():
            p = (p_value(c["t"], c["n"], c["horizon"], c["every"])
                 if c.get("n") and c.get("horizon") and c.get("every") else None)
            raw[k] = p
            pv[k] = p if p is not None else 1.0
        adj = holm(pv) if pv else {}
        best = max(with_t, key=lambda k: abs(with_t[k]["t"])) if with_t else None
        m = len(with_t)
        rows.append({
            "script": script, "family": fam, "runs": runs[script],
            "trials": len(items), "with_t": m,
            "testable": sum(1 for p in raw.values() if p is not None),
            "sig_raw": sum(1 for p in raw.values() if p is not None and p <= alpha),
            "sig_holm": sum(1 for p in adj.values() if p is not None and p <= alpha),
            "holm_floor_hit": bool(m and m / (NULL_REPS + 1) > alpha),
            "best": ({"name": with_t[best]["name"], "horizon": with_t[best]["horizon"],
                      "t": with_t[best]["t"], "p": raw[best], "p_holm": adj.get(best)}
                     if best is not None else None),
        })
    return rows


# ════════════════════════════════════════════════════════════════════════
# 從各研究腳本的輸出取出「這次看過的格子」（新執行與回填共用）
# ════════════════════════════════════════════════════════════════════════

def _every_from(d, *texts):
    if isinstance(d, dict) and _int(d.get("every")):
        return int(d["every"])
    for s in texts:
        m = re.search(r"每\s*(\d+)\s*(?:個)?交易日", s or "")
        if m:
            return int(m.group(1))
    return None


def _h(key):
    m = re.search(r"\d+", str(key))
    return int(m.group(0)) if m else None


def _paired(family, name, h, pt, every):
    return cell(family, name, h, pt.get("t"), pt.get("n"), every, pt.get("mean_diff"), kind="diff")


def cells_strategy_comparison(p, walk_forward=True):
    """
    strategy_comparison.json。walk_forward=False 時不從輸出取前後半段（輸出只存平均，
    腳本自己會把印出來的 t 另外記進去）；回填舊檔時用 True，只記得到平均。
    """
    every = _every_from(p)
    out = []
    for k, rec in (p.get("strategies") or {}).items():
        for hk, r in rec.items():
            if not re.fullmatch(r"h\d+", hk) or not isinstance(r, dict):
                continue
            h = _h(hk)
            out.append(cell("strategy", k, h, r.get("t"), r.get("periods"), every, r.get("excess")))
            if isinstance(r.get("paired_vs_trend"), dict):
                out.append(_paired("paired_vs_trend", k, h, r["paired_vs_trend"], every))
            if isinstance(r.get("vs_0050"), dict):
                v = r["vs_0050"]
                out.append(cell("vs_0050", k, h, v.get("t"), v.get("periods"), every, v.get("excess")))
            # alpha 的 t 沒有校準（不重疊迴歸），只記估計值、不進校正
            for bn, g in ((r.get("beta_alpha") or {}).items()):
                if isinstance(g, dict):
                    out.append(cell(f"alpha_{bn}", k, h, None, None, every, g.get("alpha_annual"),
                                    kind="alpha_annual"))
        if walk_forward:
            for hk, wf in (rec.get("walk_forward") or {}).items():
                for half in ("first_half", "second_half"):
                    if isinstance(wf, dict) and half in wf:
                        out.append(cell("walk_forward", f"{k}:{half}", _h(hk), None, None, every, wf[half]))
    pairs = (p.get("cross_screen") or {}).get("pairs") or {}
    for name, rec in (pairs.items() if isinstance(pairs, dict) else ()):
        for hk, r in rec.items():
            if re.fullmatch(r"h\d+", hk) and isinstance(r, dict):
                out.append(cell("cross", name, _h(hk), r.get("t"), r.get("periods"), every, r.get("excess")))
            m = re.fullmatch(r"paired_vs_best_solo_h(\d+)", hk)
            if m and isinstance(r, dict):
                out.append(_paired("paired_cross", name, int(m.group(1)), r, every))
    for k, rec in (p.get("addon_pe") or {}).items():
        for hk, r in (rec.items() if isinstance(rec, dict) else ()):
            if re.fullmatch(r"h\d+", hk) and isinstance(r, dict):
                out.append(cell("addon_pe", k, _h(hk), r.get("t"), r.get("periods"), every, r.get("excess")))
                if isinstance(r.get("paired_vs_base"), dict):
                    out.append(_paired("paired_addon_pe", k, _h(hk), r["paired_vs_base"], every))
    return out


def cells_backtest_run(run, every=None, regime=True):
    """
    backtest_results.json 的一個 run。換股間隔依序讀 run 的 every、label、method；
    都讀不到就留空（不拿整份檔案的 meta 去猜 —— 那是最近一次執行寫的，見 evidence._run_every）。
    regime=False：不取 by_regime_1m —— backtest_research 自己會記這一次算的分盤勢平均（regime_cells），
    再從 run 裡取一次會讓同一格記兩次。回填舊檔時才取（第 8 步以前那一塊是從舊檔沿用的 179 期舊表）。
    """
    every = every or _every_from(run, run.get("label"), run.get("method"))
    out = []
    for name, hs in (run.get("models") or {}).items():
        for hk, r in (hs.items() if isinstance(hs, dict) else ()):
            if str(hk).isdigit() and isinstance(r, dict):
                out.append(cell("model", name, int(hk), r.get("t_stat"), r.get("periods"), every,
                                r.get("excess_return")))
    if regime:
        # by_regime_1m：{模型: {盤勢: {excess_return, periods}}}，持有 1 個月，沒有 t
        for name, regimes in (run.get("by_regime_1m") or {}).items():
            for rg, r in (regimes.items() if isinstance(regimes, dict) else ()):
                if isinstance(r, dict):
                    out.append(cell("regime", f"{name}:{rg}", 20, None, None, every, r.get("excess_return")))
    return out


def cells_factor_models(p, every=None):
    every = every or _every_from(p)
    n = p.get("generated_periods")
    out = []
    for name, rec in (p.get("models") or {}).items():
        for hk, r in (rec.items() if isinstance(rec, dict) else ()):
            if re.fullmatch(r"h\d+", hk) and isinstance(r, dict):
                out.append(cell("factor_model", name, _h(hk), r.get("t"), r.get("periods") or n, every,
                                r.get("excess")))
    return out


def cells_trend_buckets(p):
    every = _every_from(p)
    out = []
    for hk, blk in (p.get("buckets") or {}).items():
        for r in (blk or {}).get("rows") or ():
            out.append(cell("trend_bucket", r.get("range"), _h(hk), r.get("t"), r.get("periods"), every,
                            r.get("excess")))
    return out


def cells_score_thresholds(p, every=None):
    """分數分桶表沒有檢定；每格的 n 是合併的股票觀測數，不是期數，所以不記成 n。"""
    out = []
    for name, rows in (p.get("scores") or {}).items():
        for r in rows or ():
            for hk, v in r.items():
                if hk != "range" and isinstance(v, dict):
                    out.append(cell("score_bucket", f"{name}:{r.get('range')}", _h(hk), None, None,
                                    every, v.get("excess")))
    return out


def cells_portfolio_sim(p, exit_every=None):
    """
    持倉模擬的年化超額（沒有檢定）。換股頻率那一欄的間隔就是那一列本身；
    出場規則固定每 EXIT_EVERY 個交易日評估一次（由腳本傳進來，回填舊檔時不知道就留空）。
    """
    out = []
    for k, r in (p.get("by_interval") or {}).items():
        out.append(cell("interval", f"每{k}日", None, None, None, _int(k),
                        r.get("excess_annual_median_pct"), kind="annual_excess"))
    for k, r in (p.get("by_exit_rule") or {}).items():
        out.append(cell("exit_rule", k, None, None, None, exit_every,
                        r.get("excess_annual_pct"), kind="annual_excess"))
    return out
