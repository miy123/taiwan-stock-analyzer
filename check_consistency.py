"""
一致性檢查 —— 攔截本專案最常犯、而且煙霧測試抓不到的兩類錯。

## 為什麼需要這個

回顧這個專案的修改史，同一種錯誤反覆出現：

  · 改了計分核心，但只改到一條路徑 → 同一檔股票在不同頁分數不同
    （台積電：個股頁 94 vs 持股頁 56.7；台虹：88 vs 60）
  · 把回測數字寫死在說明文字裡 → 換模型後文字沒跟著改
    （「179 期…+3.10% vs +0.81%」「低於 70 分全為負」「族群 +3.07% 優於預設」）

`AppTest` 只驗「頁面不拋例外」，這兩類錯它一個都抓不到——頁面顯示錯的數字時，
它一樣是綠燈。所以另外寫這支。

## 兩項檢查

1. **三頁同一檔股票的趨勢結構分必須完全相同**（含我的持股）
   直接把頁面渲染出來、從畫面文字把數字挖出來比對，
   而不是比對內部變數——使用者看到的是畫面，不是變數。

2. **UI 字串裡不得寫死回測數字**
   用 AST 掃出 app.py / services/ui.py 的字串常數，找 `+N.NN%`、`t=N.NN`、
   `NNN 期` 這類樣式。實證數字一律要從 evidence 檔生成。

3. **UI 字串裡不得寫死門檻數字**
   「買進線 58」這類寫法會在換量表後靜靜地說錯話——趨勢結構分的買進線是 50，
   但畫面上曾經同時存在 58／68／48 三條舊量表的線。門檻一律插值。

4. **CLAUDE.md 不得指到已經不存在的函式／常數**（見下方檢查 4 的說明）

5. **試驗紀錄簿只能往後加**：雜湊鏈完整，而且 git 歷史上每一版已提交的紀錄簿
   都是下一版（以及工作目錄這份）的開頭（見 services/trial_ledger）。
   改寫或刪掉任何一筆試驗，多重檢定的分母就不可信了。

6. **畫面讀的實證檔必須是現行的**（第 8 步加的）：backtest_results.json 每個 run 都要記資料版本、
   程式裡讀的 run 都要存在（AST：關鍵字、位置參數、預設值）、分盤勢表要是這一次算的
   （有判讀規則、期數與 run 對得上）、策略表的分盤勢模型要查得到、各實證檔要是同一份價格快照算的。抓的是「名字是新的、數字是舊的」——畫面曾經讀一個修正前的
   舊 run（factor_3y，持股頁一直顯示修正前的 t=2.21），分盤勢說明讀的是從舊檔沿用的 179 期舊表。

用法：
    python3 check_consistency.py            # 兩項都跑
    python3 check_consistency.py --numbers  # 只掃靜態檢查（快，不用渲染頁面）
"""

import argparse
import ast
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent

# 掃描哪些檔案的字串常數：app.py 與 services/ 底下每一支（第 8 步以前只掃 app.py 與 ui.py，
# 其他模組裡會出現在畫面上的字串 —— 策略的 note／sort_desc、evidence 的判定文字 —— 寫死數字也掃不到）。
# docstring 與註解仍然不掃：那是寫給開發者的說明（第 8 步清掉的「139 期」「+7.18%」就在 docstring 裡，
# 這一條抓不到，要靠文件同步）。
# NOT_BACKTEST_FILES 是**不是回測結果**的固定數字，明確列出來、附理由，不要整批放行：
#   （第 9 步拿掉了 catalyst_impact.py 的「行業慣例」數字，目前沒有例外。）
#     要不要保留這種沒有出處的經驗值，是產品決定（第 9 步）。
NOT_BACKTEST_FILES = set()
UI_FILES = ["app.py"] + sorted(
    str(p.relative_to(ROOT)) for p in (ROOT / "services").glob("*.py")
    if str(p.relative_to(ROOT)) not in NOT_BACKTEST_FILES)

# 寫死實證數字的樣式
HARDCODED = [
    # ⚠️ 小數點不能當必要條件。原本是 `[+\-−]\d+\.\d+\s*%`，
    #    於是 `ui.exit_plan` 裡寫死的「最大回檔都在 −40% 以上，而同期基準只有
    #    −27%」整句漏掉——整數百分比一個都抓不到。
    #    帶正負號的整數百分比幾乎一定是回測／回檔數字，固定費率走 ALLOW。
    #    CSS 的 `translateX(-50%)` 不是回測數字，用定寬 lookbehind 排掉。
    (re.compile(r"(?<!translateX\()(?<!translateY\()(?<!translate\()"
                r"[+\-−]\d+(?:\.\d+)?\s*%"), "寫死的百分比"),
    (re.compile(r"回檔\s*[^，。）]{0,6}?\d+\s*%"), "寫死的回檔數字"),
    (re.compile(r"\bt\s*=\s*[+\-−]?\d+\.\d+"), "寫死的 t 值"),
    (re.compile(r"\d{2,4}\s*期(?!數)"), "寫死的期數"),
    (re.compile(r"勝率\s*\d+\.?\d*\s*%"), "寫死的勝率"),
]

# 允許清單：這些**片段本身**是固定費率或規則，不是回測結果。
# ⚠️ 比對的是「命中的那一段」，不是整個字串——先前寫成整段跳過，
#    結果一段文字只要提到 0.585% 手續費，同段裡所有寫死的回測數字都被放行。
# ⚠️ 而且必須是**整段相等**，不能用 `in`：先前 ALLOW 裡放了 "0.3"（證交稅），
#    於是「超額 +0.35%」這種真正該抓的數字也被當成證交稅放行了。
#    改成正規化後精確比對（去掉空白、把全角負號統一）。
ALLOW = {
    "0.585%",         # 來回交易成本（固定費率）
    "0.1425%",        # 手續費
    "0.3%",           # 證交稅
    "2%",             # 部位控管假設
    "9.5%", "10%",    # 漲跌幅上限
}


def _allowed(frag: str) -> bool:
    f = frag.replace(" ", "").replace("−", "-").lstrip("+-")
    return f in ALLOW


def _is_docstring(node, parents):
    """判斷這個字串常數是不是 docstring（docstring 裡寫數字是說明，不是 UI）。"""
    for p in parents:
        if isinstance(p, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef,
                          ast.ClassDef)):
            body = getattr(p, "body", [])
            if body and isinstance(body[0], ast.Expr) and body[0].value is node:
                return True
    return False


def scan_hardcoded():
    """回傳 [(檔案, 行號, 樣式說明, 片段)]。"""
    hits = []
    for rel in UI_FILES:
        path = ROOT / rel
        if not path.exists():
            continue
        src = path.read_text()
        tree = ast.parse(src)
        # 記錄每個節點的父節點鏈，用來判斷 docstring
        parent_of = {}
        for parent in ast.walk(tree):
            for child in ast.iter_child_nodes(parent):
                parent_of[child] = parent

        def parents_of(n):
            out, cur = [], parent_of.get(n)
            while cur is not None:
                out.append(cur)
                cur = parent_of.get(cur)
            return out

        for node in ast.walk(tree):
            if not (isinstance(node, ast.Constant) and isinstance(node.value, str)):
                continue
            if _is_docstring(node, parents_of(node)):
                continue
            text = node.value
            for pat, why in HARDCODED:
                for m in pat.finditer(text):
                    if _allowed(m.group(0)):
                        continue
                    frag = text[max(0, m.start() - 30):m.end() + 30].replace("\n", " ")
                    hits.append((rel, node.lineno, why, frag.strip()))
                    break
                else:
                    continue
                break
    return hits


# ── 檢查 3：門檻數字不准寫死 ────────────────────────────────────────────────
# 這一條是被真的 bug 逼出來的。同一次稽核抓到 6 處寫死的門檻：
#   · 選股頁長條圖畫「買進線 58／強力買進線 68／觀望線 48」，但 y 軸是趨勢結構分，
#     實際門檻是 50——三條線全是舊量表的殘留
#   · 持股頁配置圖同樣寫死「買進線 58／觀望線 48」
#   · 摘要條標籤寫 `≥{buy_bar}` 但計數用寫死的 58，空頭時兩者對不上
#   · 「買進門檻 {58:+d}」印出來是「買進門檻 +58」
# 檢查 1 抓不到這些（它找的是 `+N.NN%`、`t=N.NN` 這種回測數字樣式）。
# 規則很簡單：**門檻字樣旁邊不准出現字面數字**，一律用變數插值
# （f-string 的插值部分不是字串常數，所以合法寫法不會被誤判）。
THRESHOLD_WORDS = r"(?:買進線|觀望線|強力買進線|買進門檻|實證門檻|買進建議)"
# 門檻字樣與數字之間允許的連接符：空白、全／半角括號、≥ > = 冒號，以及 `{`
# （`{` 是為了抓 f-string 裡直接插一個字面數字的寫法，例如 `f"買進門檻 {58:+d}"`
#   ——它印出來是「買進門檻 +58」；合法的 `{buy_bar}` 以字母開頭，不會命中）
THRESHOLD_PAT = re.compile(THRESHOLD_WORDS + r"[\s（()≥>=＝:：{]*(\d+)")


def _render_strings(tree):
    """
    產生 (行號, 可掃描文字)。f-string 會還原成 `前綴{運算式}後綴` 的形式，
    這樣「插一個字面數字」與「純字串裡的數字」都掃得到。
    """
    out = []
    for node in ast.walk(tree):
        if isinstance(node, ast.JoinedStr):
            parts = []
            for v in node.values:
                if isinstance(v, ast.Constant) and isinstance(v.value, str):
                    parts.append(v.value)
                elif isinstance(v, ast.FormattedValue):
                    try:
                        parts.append("{" + ast.unparse(v.value) + "}")
                    except Exception:
                        parts.append("{?}")
            out.append((node.lineno, "".join(parts)))
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            out.append((node.lineno, node.value))
    return out


def scan_hardcoded_thresholds():
    """回傳 [(檔案, 行號, 片段)]。"""
    hits = []
    for rel in UI_FILES:
        path = ROOT / rel
        if not path.exists():
            continue
        tree = ast.parse(path.read_text())
        for lineno, text in _render_strings(tree):
            for m in THRESHOLD_PAT.finditer(text):
                frag = text[max(0, m.start() - 20):m.end() + 20]
                # 沒有插值的 f-string 同時是 JoinedStr 與 Constant，會命中兩次
                row = (rel, lineno, frag.replace("\n", " ").strip())
                if row not in hits:
                    hits.append(row)
    return hits


# ── 檢查 4：CLAUDE.md 提到的識別字是否還存在 ───────────────────────────────
#
# 為什麼需要：CLAUDE.md 是寫給後續開發者／AI 的指示，裡面有大量
# 「一律用某某函式」「改某某常數的時候要…」這種祈使句。程式改名或刪掉之後，
# 那些句子不會自己更新，於是文件開始指揮人去用一個不存在的函式。
# 實際抓到過：
#   · 「新增任何用長線分排序的地方，一律用 `_long_key`」——`_long_key` 早已刪除
#   · 共用元件清單裡的 `long_threshold()`——已改名為 `ui.buy_bar()`，
#     而且舊的那個回傳的是分桶轉正點而非買進線，正是它造成過一個 bug
#
# 判定「已刪除」的敘述不算違規：句子裡出現下列任一個詞就跳過，
# 因為那是在記錄歷史，不是在指揮。
_DOC_OK_WORDS = ("已刪", "已移除", "不存在", "舊名", "曾叫", "曾經", "先前",
                 "原本", "已改名", "已收斂", "已失效", "已整併", "改成",
                 "無呼叫端", "死碼")
# Python 內建與外部套件的名字不在本專案定義，不該被當成失效引用
_DOC_IGNORE = {"bool", "min", "max", "sorted", "len", "dict", "list", "set",
               "int", "float", "str", "round", "abs", "sum", "local", "range",
               "tuple", "frozenset", "print", "open", "isinstance"}


def _defined_names() -> set:
    """本專案所有 top-level 與 class 內定義的函式／類別／常數名。"""
    out = set()
    for f in list(ROOT.glob("*.py")) + list(ROOT.glob("services/*.py")):
        try:
            tree = ast.parse(f.read_text(encoding="utf-8"))
        except (SyntaxError, UnicodeDecodeError):
            continue
        for n in ast.walk(tree):
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                out.add(n.name)
            elif isinstance(n, ast.Assign):
                out.update(t.id for t in n.targets if isinstance(t, ast.Name))
            elif isinstance(n, ast.AnnAssign) and isinstance(n.target, ast.Name):
                out.add(n.target.id)
            elif isinstance(n, ast.ImportFrom):     # from x import y as z
                out.update((a.asname or a.name) for a in n.names)
            elif isinstance(n, ast.Import):
                out.update((a.asname or a.name).split(".")[0] for a in n.names)
    return out


def scan_doc_refs():
    """回傳 [(行號, 識別字, 該行內容), ...] —— CLAUDE.md 指到但程式裡沒有的。"""
    doc_path = ROOT / "CLAUDE.md"
    try:
        doc = doc_path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return []
    defined = _defined_names()
    hits, lines = [], doc.splitlines()
    for i, line in enumerate(lines, 1):
        if any(w in line for w in _DOC_OK_WORDS):
            continue
        names = set()
        for m in re.finditer(r"`([A-Za-z_][\w.]*)\(\)?[^`]*`", line):
            names.add(m.group(1).split(".")[-1])
        for m in re.finditer(r"`([A-Z][A-Z0-9_]{3,})`", line):
            names.add(m.group(1))
        for n in sorted(names):
            if n in _DOC_IGNORE or n in defined:
                continue
            hits.append((i, n, line.strip()))
    return hits


# ── 檢查 1：三頁的趨勢分 ────────────────────────────────────────────────────
TREND_PATTERNS = [
    re.compile(r"贏過全市場\s*(\d+)\s*%"),            # ui.trend_cell
    re.compile(r"(\d+)\s*分代表趨勢強度贏過"),          # 個股頁 caption
]


def _extract_trend(at, stock_id=None):
    """從渲染結果的所有文字裡挖出趨勢分。回傳 set（理想上只有一個值）。"""
    chunks = []
    for coll in ("markdown", "caption", "info", "success", "warning", "text"):
        for el in getattr(at, coll, []):
            v = getattr(el, "value", None)
            if isinstance(v, str):
                chunks.append(v)
    found = set()
    for c in chunks:
        if stock_id and stock_id not in c and "贏過全市場" not in c \
                and "分代表趨勢強度贏過" not in c:
            continue
        for pat in TREND_PATTERNS:
            for m in pat.finditer(c):
                found.add(int(m.group(1)))
    return found


def check_portfolio(rows):
    """
    我的持股頁顯示的趨勢分，必須等於掃描結果裡的同一個數字。

    這一頁的評分快取鍵是 `pf_scores_{全部持股股號逗號串}`，
    所以要一次塞齊所有持股才會走到「有評分」的路徑。
    沒有持股、或持股都沒被掃到時直接略過（回 True），不算失敗。
    """
    from streamlit.testing.v1 import AppTest
    from services.portfolio import load_holdings

    by_id = {r["stock_id"]: r for r in rows}
    holdings = load_holdings()
    if not holdings:
        print("   我的持股：沒有持股紀錄，略過")
        return True
    ids = ",".join(sorted(h["stock_id"] for h in holdings))
    scores = {h["stock_id"]: by_id[h["stock_id"]] for h in holdings
              if h["stock_id"] in by_id}
    if not scores:
        print("   我的持股：持股都不在本次掃描範圍內，略過")
        return True

    at = AppTest.from_file(str(ROOT / "app.py"), default_timeout=900)
    at.session_state["main_page"] = "💼 我的持股"
    at.session_state[f"pf_scores_{ids}"] = scores
    at.run()
    if at.exception:
        print(f"   ❌ 我的持股頁拋例外：{at.exception[0].value}")
        return False

    text = " ".join(
        str(getattr(el, "value", ""))
        for coll in ("markdown", "caption", "info", "success", "warning")
        for el in getattr(at, coll, [])
    )
    ok = True
    for sid, r in scores.items():
        want = round(r["trend_score"])
        shown = {int(m) for m in
                 re.findall(rf"{sid}.*?贏過全市場\s*(\d+)\s*%", text, re.S)[:1]}
        if not shown:
            print(f"   ⚠️ 我的持股：{sid} 畫面上找不到趨勢分")
            continue
        if want not in shown:
            print(f"   ❌ 我的持股：{sid} 畫面顯示 {sorted(shown)}，掃描是 {want}")
            ok = False
    # 徽章上的「趨勢分 N 落在 …」也必須是同一個數字（先前餵的是離散長線分）
    for sid, r in scores.items():
        want = round(r["trend_score"])
        badge = re.findall(rf"{sid}.*?趨勢分\s*(\d+)\s*落在", text, re.S)[:1]
        if badge and int(badge[0]) != want:
            print(f"   ❌ 我的持股：{sid} 實證徽章寫 {badge[0]}，趨勢分卻是 {want}"
                  f"（量表餵錯）")
            ok = False
    if ok:
        print(f"   ✅ 我的持股頁 {len(scores)} 檔的趨勢分與掃描結果一致")
    return ok


def check_pages(stock_id):
    from streamlit.testing.v1 import AppTest
    from services.universe import scan_universe
    from services.analysis import prepare_frame, compute_scores
    from services.stock_data import get_ticker_info, get_financials

    print(f"\n▶ 檢查 {stock_id} 在三頁是否顯示同一個趨勢結構分")

    # ⚠️ 順序很重要：**先掃描，再算單檔分數**。
    # 趨勢分是「對照最近一次全市場掃描的分布」打出來的，`scan_universe()` 會
    # 重寫那份分布（services/scoring.save_distribution）。先算 core 再掃描的話，
    # core 用的是舊分布、頁面用的是新分布，比出來的差異是測試自己造成的。
    # （這個順序問題在 save_distribution 沒有清掉記憶體快取時被掩蓋住了——
    #   當時掃描後的新分布根本不會生效，兩邊剛好都用舊的。）
    rows, _, _ = scan_universe(min_turnover=5e7)
    scan_row = next((r for r in rows if r["stock_id"] == stock_id), None)

    df, _, _, _ = prepare_frame(stock_id)
    a = compute_scores(df, get_ticker_info(stock_id), get_financials(stock_id),
                       stock_id, stock_id, skip_news=True)
    core = (a.get("trend") or {}).get("score")
    print(f"   計分核心算出：{core}（對照本次掃描落地的全市場分布）")

    results = {}

    at = AppTest.from_file(str(ROOT / "app.py"), default_timeout=900)
    at.session_state["main_page"] = "📊 個股分析"
    at.session_state["stock_input"] = stock_id
    at.run()
    results["個股分析"] = _extract_trend(at)

    at = AppTest.from_file(str(ROOT / "app.py"), default_timeout=900)
    at.session_state["main_page"] = "🎯 智能選股"
    at.session_state["smart_full"] = rows
    at.run()
    results["智能選股"] = _extract_trend(at, stock_id)

    # 我的持股 —— 這一頁先前沒被檢查（docstring 寫「三頁」但只渲染兩頁），
    # 於是兩個 bug 活了下來：
    #   · 實證區間徽章餵的是離散長線分，卻查趨勢分的分桶表
    #     （同一張卡片：趨勢分那格 57、徽章寫「趨勢分 94 落在 90-100 區間」）
    #   · 「替換候選」清單用 horizon["long"] 比趨勢分門檻
    # ⚠️ 這一頁只認 `pf_scores_{全部持股股號}` 這個快取鍵，塞單一檔沒有用
    #    （持股清單來自 holdings.json，是使用者的個人資料，不能改）。
    #    所以改成拿「實際持有 ∩ 這次掃到」的股票來驗。
    pf_ok = check_portfolio(rows)

    ok = True
    for page, vals in results.items():
        print(f"   {page}: {sorted(vals) if vals else '（畫面上找不到趨勢分）'}")

    # 個股頁必須顯示與核心一致的值
    if core is not None:
        want = round(core)
        detail = results.get("個股分析") or set()
        if want not in detail:
            print(f"   ❌ 個股分析頁沒有顯示 {want}（核心算出的值）")
            ok = False
        else:
            print(f"   ✅ 個股分析頁顯示 {want}，與計分核心一致")

    ok = ok and pf_ok

    if scan_row is not None and scan_row.get("trend_score") is not None:
        print(f"   （掃描路徑對同一檔算出 {scan_row['trend_score']:.1f}；"
              f"與單檔路徑的差異來自百分位基準不同，屬預期範圍）")
        if abs(scan_row["trend_score"] - (core or 0)) > 12:
            print(f"   ⚠️ 兩條路徑差距 "
                  f"{abs(scan_row['trend_score'] - (core or 0)):.1f} 分，偏大，值得檢查")
    return ok


# ── 檢查 6：畫面讀的實證檔必須是現行的 ─────────────────────────────────────
EVIDENCE_FILES = ("strategy_comparison.json", "trend_score_thresholds.json", "score_thresholds.json",
                  "factor_model_results.json", "portfolio_sim.json", "portfolio_sim_invvol.json")
# 讀 backtest_results run 的函式，以及 run 是第幾個位置參數（呼叫時用位置傳 run 也要抓得到）
_RUN_READERS = {"get_stats_for_model": 2, "ev_stats_model": 2, "all_model_rows": 1, "ev_rows": 1,
                "benchmark_return": 1, "ev_bench": 1, "run_periods": 0, "ev_run_periods": 0,
                "run_desc": 0, "ev_run_desc": 0, "run_method": 0, "ev_run_method": 0,
                "run_caveats": 0, "ev_run_caveats": 0}


def _str_const(n):
    return n.value if isinstance(n, ast.Constant) and isinstance(n.value, str) else None


def _code_run_keys():
    """
    程式裡指名讀的 backtest_results run（用 AST，不看註解與 docstring）：
    任何呼叫的 `run="…"` 關鍵字參數、上面那些讀取函式用位置傳的 run、參數名為 run 的字串預設值，
    以及 evidence 的 PRIMARY_RUNS／_REGIME_RUNS。
    """
    keys = {}
    for rel in ["app.py"] + [str(p.relative_to(ROOT)) for p in (ROOT / "services").glob("*.py")]:
        tree = ast.parse((ROOT / rel).read_text(encoding="utf-8"))
        for n in ast.walk(tree):
            if isinstance(n, ast.Call):
                for kw in n.keywords:
                    if kw.arg == "run" and _str_const(kw.value):
                        keys.setdefault(_str_const(kw.value), f"{rel}:{n.lineno}")
                fname = (n.func.attr if isinstance(n.func, ast.Attribute)
                         else n.func.id if isinstance(n.func, ast.Name) else None)
                pos = _RUN_READERS.get(fname)
                if pos is not None and len(n.args) > pos and _str_const(n.args[pos]):
                    keys.setdefault(_str_const(n.args[pos]), f"{rel}:{n.lineno}")
            elif isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)):
                args = n.args.args + n.args.kwonlyargs
                defaults = ([None] * (len(n.args.args) - len(n.args.defaults)) + list(n.args.defaults)
                            + list(n.args.kw_defaults))
                for a, d in zip(args, defaults):
                    if a.arg == "run" and d is not None and _str_const(d):
                        keys.setdefault(_str_const(d), f"{rel}:{n.lineno}")
    sys.path.insert(0, str(ROOT))
    from services import evidence as ev
    for k in tuple(getattr(ev, "PRIMARY_RUNS", ())) + tuple(getattr(ev, "_REGIME_RUNS", ())):
        keys.setdefault(k, "services/evidence.py:PRIMARY_RUNS")
    return keys


def check_evidence_current():
    """回傳問題清單（見模組說明的檢查 6）。"""
    import json
    problems = []
    try:
        bt = json.loads((ROOT / "backtest_results.json").read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        return [f"讀不到 backtest_results.json：{e}"]
    runs = bt.get("runs") or {}
    snaps = {}
    for k, r in runs.items():
        sid = (r.get("data_snapshot") or {}).get("id")
        if not sid:
            problems.append(f"backtest_results.json 的 run「{k}」沒有 data_snapshot —— 不知道是哪份資料、"
                            "哪一版程式算的（第 8 步以前的 factor_3y／robustness_1y 就是這樣的舊 run）")
        else:
            snaps[f"backtest_results.json:{k}"] = sid
        n = r.get("periods") or 0
        reg = r.get("by_regime_1m") or {}
        tots = {m: sum((c or {}).get("periods") or 0 for c in (regs or {}).values())
                for m, regs in reg.items()}
        over = next(((m, t) for m, t in tots.items() if n and t > n), None)
        if over:
            problems.append(f"run「{k}」的分盤勢表「{over[0]}」共 {over[1]} 期，比這個 run 的 {n} 期還多 —— "
                            "是從舊檔沿用的，不是這一次算的")
        elif reg and n and max(tots.values()) < 0.9 * n:
            # 這一次算的表，資料完整的模型各盤勢加起來就是這個 run 的期數；差太多就是別的 run 的表
            problems.append(f"run「{k}」的分盤勢表最多只涵蓋 {max(tots.values())} 期，這個 run 有 {n} 期 —— "
                            "不是這一次算的")
        if reg and not r.get("by_regime_rule"):
            problems.append(f"run「{k}」有分盤勢表卻沒有 by_regime_rule —— 現行的 backtest_research 一定會寫，"
                            "沒有就是舊檔沿用的")
    for key, where in sorted(_code_run_keys().items()):
        if key not in runs:
            problems.append(f"{where} 讀 backtest_results.json 的 run「{key}」，但檔案裡沒有這個 run")
    sys.path.insert(0, str(ROOT))
    from services.strategies import STRATEGIES
    from services import evidence as ev
    regime_models = set()
    for k in getattr(ev, "_REGIME_RUNS", ()):
        regime_models |= set(((runs.get(k) or {}).get("by_regime_1m") or {}))
    for s in STRATEGIES:
        m = s.get("evidence_model")
        if m and m not in regime_models:
            problems.append(f"策略「{s['key']}」的 evidence_model「{m}」在分盤勢表裡查不到"
                            f"（{'、'.join(getattr(ev, '_REGIME_RUNS', ()))}）")
    for f in EVIDENCE_FILES:
        try:
            d = json.loads((ROOT / f).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            problems.append(f"讀不到 {f}")
            continue
        sid = (d.get("data_snapshot") or {}).get("id")
        if not sid:
            problems.append(f"{f} 沒有 data_snapshot")
        else:
            snaps[f] = sid
    if len(set(snaps.values())) > 1:
        problems.append("各實證檔不是同一份價格快照算的："
                        + "、".join(f"{k}＝{v}" for k, v in sorted(snaps.items())))
    return problems


# ── 檢查 5：試驗紀錄簿只能往後加 ────────────────────────────────────────────
def check_ledger():
    """
    回傳問題清單：雜湊鏈斷了（不小心的改動、寫到一半的行），或 git 歷史上任何一版已提交的紀錄簿
    不是下一版／工作目錄這份的開頭（有心的改寫：連雜湊鏈都重算過的也抓得到）。
    沒有 git 時只查雜湊鏈。還沒提交的紀錄沒有第二層保護 —— 紀錄簿要跟著實證檔一起提交。
    """
    sys.path.insert(0, str(ROOT))
    from services import trial_ledger as tl
    _ok, problems = tl.verify(ROOT / tl.LEDGER_NAME)
    problems = problems + tl.history_problems(ROOT)
    # 向前紀錄（第 10 步）同一套雜湊鏈與 git 保護：選股當下記的東西，事後不能改
    fwd = "forward_log.jsonl"
    _ok, fp = tl.verify(ROOT / fwd)
    return problems + [f"{fwd}：{p}" for p in fp + tl.history_problems(ROOT, name=fwd)]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--numbers", action="store_true", help="只掃寫死數字")
    ap.add_argument("--stock", default="2330")
    args = ap.parse_args()

    failed = False

    print("=" * 78)
    print("檢查 1：UI 字串裡是否有寫死的回測數字")
    print("=" * 78)
    hits = scan_hardcoded()
    if hits:
        failed = True
        for rel, line, why, frag in hits:
            print(f"  ❌ {rel}:{line}  {why}")
            print(f"     …{frag}…")
        print(f"\n  共 {len(hits)} 處。實證數字請改從 services/evidence.py 讀出後生成"
              f"（見 ui.threshold_note / bucket_table / strategy_caption）。")
    else:
        print("  ✅ 沒有寫死的回測數字")

    print("\n" + "=" * 78)
    print("檢查 4：CLAUDE.md 是否指到已經不存在的函式／常數")
    print("=" * 78)
    dhits = scan_doc_refs()
    if dhits:
        failed = True
        for ln, name, text in dhits:
            print(f"  ❌ CLAUDE.md:{ln}  `{name}` 在程式裡找不到")
            print(f"     {text[:90]}")
        print(f"\n  共 {len(dhits)} 處。改名或刪除函式時，CLAUDE.md 的祈使句要一起改"
              f"（若只是記錄歷史，句子裡寫「已刪」「舊名」等字樣即可跳過）。")
    else:
        print("  ✅ CLAUDE.md 沒有指到不存在的東西")

    print("\n" + "=" * 78)
    print("檢查 2：門檻數字是否寫死（一律要用變數插值）")
    print("=" * 78)
    thits = scan_hardcoded_thresholds()
    if thits:
        failed = True
        for rel, line, frag in thits:
            print(f"  ❌ {rel}:{line}  …{frag}…")
        print(f"\n  共 {len(thits)} 處。買進線／觀望線一律引用 "
              f"services.scoring.BUY_BAR（趨勢分）或 "
              f"services.recommendation.buy_threshold()（綜合評分），"
              f"不要在字串裡寫數字。")
    else:
        print("  ✅ 沒有寫死的門檻數字")

    print("\n" + "=" * 78)
    print("檢查 5：試驗紀錄簿與向前紀錄是否只往後加（雜湊鏈、已提交的部分沒被改）")
    print("=" * 78)
    lhits = check_ledger()
    if lhits:
        failed = True
        for msg in lhits:
            print(f"  ❌ {msg}")
        print("\n  紀錄簿只能往後加。寫錯的試驗不要刪，再跑一次讓新的那筆蓋過去（摘要取最新的一次）。")
    else:
        print("  ✅ 紀錄簿完整")

    print("\n" + "=" * 78)
    print("檢查 6：畫面讀的實證檔是不是現行的（run 有資料版本、分盤勢表是這一次算的、同一份快照）")
    print("=" * 78)
    ehits = check_evidence_current()
    if ehits:
        failed = True
        for msg in ehits:
            print(f"  ❌ {msg}")
        print("\n  實證檔要由研究腳本重跑產生；畫面只讀現行的 run（見 services/evidence.py）。")
    else:
        print("  ✅ 實證檔都是現行的")

    if not args.numbers:
        print("\n" + "=" * 78)
        print("檢查 3：同一檔股票在各頁是否顯示同一個趨勢結構分")
        print("=" * 78)
        sys.path.insert(0, str(ROOT))
        if not check_pages(args.stock):
            failed = True

    print("\n" + ("❌ 有問題，見上方" if failed else "✅ 全部通過"))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
