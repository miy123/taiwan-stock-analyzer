"""
共用 UI 元件 —— 三個頁面（個股分析／智能選股／我的持股）顯示同一種資訊時，
必須呼叫同一個函式，而不是各自複製一份 HTML。

為什麼要抽出來：
  計分邏輯早就統一在 services/analysis.py，但「顯示」沒有。實測同樣的東西被寫了 3 遍：
    · 四格週期分數 + 實證效力標記 → 3 處
    · 本益比／殖利率徽章          → 3 處
    · 長線分實證區間（勝率/超額）  → 2 處
  結果就是每次調整（例如加效力標記、加本益比）都要三邊各改一次，很容易漏掉一處，
  造成同一個數字在不同頁長得不一樣。這裡集中之後，改一次三頁同步生效。

慣例：這些函式**只回傳 HTML 字串**，不直接呼叫 st.*，方便嵌進各頁不同的版面容器。
"""

from services.evidence import (
    horizon_efficacy,
    trend_bucket_stats, trend_threshold, trend_monotonicity, trend_bucket_rows,
)

# 「長」已從這裡移除：它就是**連續趨勢結構分**要回答的問題，而且舊的離散長線分
# 有 49% 的股票並列 94 分、鑑別力極差。同一張卡片放兩個都在講「長期」的數字
# （趨勢分 98 vs 長線分 94）只會讓人不知道該信哪個——這個坑本專案踩過兩次。
HORIZON_ORDER = [("ultra_short", "極短"), ("short", "短"), ("medium", "中")]


def peer_pe_line(stock_id, pe, inline=False) -> str:
    """
    同業本益比對照（「同業中位 26.6 (+4%)」）—— 三頁共用的唯一實作。

    同業＝官方產業別分類，取該產業的本益比**中位數**
    （`services/sector.peer_pe`，資料來自已經在抓的兩份快照，不新增請求）。
    同業檔數不足就回空字串，寧可不顯示。

    ⚠️ 標籤一定要寫「中位」兩個字。使用者拿 8039 台虹去對照別的網站：
    本益比兩邊都是 81.59（同一個官方數字），但對方的「同業**平均**」是 46.18、
    我們的同業是 28.0，於是看起來像抓錯。實際上 46.18 可以完全重現
    ——那是「只算上市 84 檔的算術平均」，而我們是「上市+上櫃 162 檔的中位數」。
    電子零組件有霖宏 191.7／聯穎 189.6／凱崴 144.0 這種百倍股，
    平均 39.9 與中位 28.0 差了 12 倍本益比，正是不用平均的理由。
    光靠 tooltip 不夠——使用者要滑上去才看得到，那時他已經先困惑過一次了。

    ⚠️ 這一行刻意用**中性灰、不隨貴／便宜變色**。本專案量過純低本益比持有
    3 個月超額 −4.57%、t=−3.96，把「比同業便宜」染成綠色等於在畫面上暗示
    它是好事，與自己的實證矛盾。它只回答「這檔在同業裡站哪」，不做價值判斷。
    """
    if not stock_id:
        return ""
    try:
        from services.sector import peer_pe
        p = peer_pe(stock_id, pe)
    except Exception:
        return ""
    if not p:
        return ""
    rel = p.get("rel_pct")
    body = (f"同業中位 {p['median']:.1f}"
            + (f" ({rel:+.0f}%)" if rel is not None else ""))
    # title 屬性不吃 markdown，不要在這裡寫 ** **
    tip = (f"{p['industry']} {p['n']} 檔（上市＋上櫃）的本益比中位數，不是平均"
           f"——本益比分布右偏，幾檔百倍股就能把平均拉高一截。"
           f"僅供定位參考，不進任何分數。")
    tag = "span" if inline else "div"
    pre = "　" if inline else ""
    return f"{pre}<{tag} title='{tip}' style='color:#78909c;'>{body}</{tag}>"


def pe_badge(pe, dividend_yield=None, highlight=False, min_width=88,
             stock_id=None) -> str:
    """
    本益比徽章（依高低變色），含殖利率與同業對照。無資料時明確說明而非留白。

    stock_id: 給了就多一行同業中位數（見 `peer_pe_line`）。虧損股也照樣顯示
              同業——「本益比 —，同業 26.6」比單獨一個「—」有用得多。
    """
    peer = peer_pe_line(stock_id, pe)
    if pe is None or pe <= 0:
        return (f"<div style='min-width:{min_width}px;font-size:11px;color:#666;'>"
                f"本益比 —<div>（虧損或無資料）</div>{peer}</div>")
    color = ("#4caf50" if pe < 12 else "#a9e34b" if pe < 20
             else "#ff9800" if pe < 35 else "#f44336")
    box = ("border:1px solid #ffd54f;border-radius:4px;padding:1px 4px;"
           if highlight else "")
    dy_txt = (f"殖利率 {dividend_yield * 100:.1f}%"
              if dividend_yield else "殖利率 —")
    return (
        f"<div style='min-width:{min_width}px;font-size:11px;color:#aaa;{box}'>"
        f"<div>本益比 <span style='color:{color};font-weight:800;font-size:14px;'>"
        f"{pe:.1f}</span></div><div>{dy_txt}</div>{peer}</div>"
    )


def pe_inline(pe, dividend_yield=None, stock_id=None) -> str:
    """單行版本的本益比（給持股卡片這種空間較窄的地方）。"""
    peer = peer_pe_line(stock_id, pe, inline=True)
    if pe is None or pe <= 0:
        return f"<span style='color:#666;'>本益比 —（虧損或無資料）</span>{peer}"
    color = ("#4caf50" if pe < 12 else "#a9e34b" if pe < 20
             else "#ff9800" if pe < 35 else "#f44336")
    dy = f"　殖利率 {dividend_yield * 100:.1f}%" if dividend_yield else ""
    return f"本益比 <b style='color:{color};'>{pe:.1f}</b>{dy}{peer}"


def horizon_cells(horizon: dict, selected_key=None, show_legend=True,
                  min_width=126) -> str:
    """
    週期分數格（極短／短／中，共三格），附實證效力標記（✅有效／🟡偏弱／🔴雜訊）。

    「長」那一格已移除——長期由趨勢結構分負責，全站只留一個長期數字。

    selected_key: 目前排序依據的週期會加框。整併成 5 個策略後沒有任何策略
                  會讀週期選單，所以實際上一律傳 None。
    """
    hz = horizon or {}
    cells = []
    for key, short in HORIZON_ORDER:
        h = hz.get(key) or {}
        sc = h.get("score", "-")
        hc = h.get("color", "#78909c")
        eff = horizon_efficacy(key)
        box = (f"border:1px solid {hc};border-radius:4px;"
               if key == selected_key else "")
        cells.append(
            f"<div style='text-align:center;padding:1px 4px;{box}'>"
            f"<div style='font-size:13px;font-weight:800;color:{hc};'>{sc}</div>"
            f"<div style='font-size:9px;color:#90a4ae;'>{short}"
            f"<span style='font-size:8px;'>{eff.get('tag', '')}</span></div></div>"
        )
    legend = ("<span style='font-size:8px;'>✅有效 🔴雜訊</span>"
              if show_legend else "")
    return (
        f"<div style='min-width:{min_width}px;'>"
        f"<div style='font-size:10px;color:#78909c;margin-bottom:2px;'>"
        f"週期評分 {legend}</div>"
        f"<div style='display:flex;gap:3px;'>{''.join(cells)}</div></div>"
    )


def bucket_verdict(b) -> tuple:
    """
    趨勢分某一格的判定 —— 三頁共用（個股頁「落在哪個區間」、持股頁卡片），**改一次三頁同步**。
    看校準過的顯著性（trend_bucket_rows 已補上），不是只看正負：
      ✅ 顯著為正　🟡 為正但未達顯著　⚠️ 為負但未達顯著　⛔ 顯著為負
    回傳 (圖示, 顏色, 短語)。
    ⚠️ 第 8 步以前兩頁都是「超額為正就 ✅」，連不顯著的 50~60 分那一格也是；只改一頁會讓同一檔股票
       在兩頁得到相反的判定，所以收斂到這裡。
    """
    pos, sig = (b.get("excess") or 0) > 0, bool(b.get("significant"))
    if pos and sig:
        return "✅", "#4caf50", "顯著贏過大盤"
    if pos:
        return "🟡", "#ff9800", "為正但未達顯著"
    if sig:
        return "⛔", "#f44336", "顯著輸給大盤"
    return "⚠️", "#ff9800", "為負但未達顯著"


def evidence_badge(trend_score, hold_days=20, min_width=150) -> str:
    """
    該檔**趨勢結構分**落在哪個實證區間 → 歷史超額與贏大盤比率。

    ⚠️ 以前這裡吃的是離散長線分、查的是離散分的分桶表。分數換成連續趨勢分之後
    那張表就不適用了（不同量表，只是數字範圍看起來像）。現在改讀
    `trend_score_thresholds.json`，也就是連續分自己量出來的數字。
    """
    b = trend_bucket_stats(trend_score, hold_days)
    if not b:
        return f"<div style='min-width:{min_width}px;'></div>"
    icon, color, phrase = bucket_verdict(b)
    return (
        f"<div style='min-width:{min_width}px;font-size:11px;'>"
        f"<div style='color:#78909c;'>趨勢分 {trend_score:.0f} 落在 {b['range']} 區間（{phrase}）</div>"
        f"<div style='color:{color};font-weight:700;'>{icon} "
        f"超額 {b.get('excess', 0):+.2f}%　贏大盤 {b.get('beat_rate', 0):.0f}%"
        f"　t={b.get('t', 0):+.1f}</div></div>"
    )


def rr_cell(rr, stop_pct=None, atr_pct=None, min_width=96) -> str:
    """風報比 + 停損幅度。"""
    if rr is None:
        return f"<div style='min-width:{min_width}px;'></div>"
    color = ("#4caf50" if rr >= 2.5 else "#a9e34b" if rr >= 1.5
             else "#ff9800" if rr >= 1 else "#f44336")
    second = ""
    if stop_pct is not None:
        second = f"停損 {abs(stop_pct):.1f}%"
        if atr_pct is not None:
            second += f"　ATR {atr_pct:.1f}%"
    return (
        f"<div style='min-width:{min_width}px;font-size:11px;color:#aaa;'>"
        f"<div>風報比 <span style='color:{color};font-weight:800;font-size:14px;'>"
        f"{rr:.2f}</span></div><div>{second}</div></div>"
    )


def threshold_note(hold_days=20) -> str:
    """
    「幾分以上才值得買」—— 數字全部從實證檔讀出，畫面上不寫死。
    先前這裡寫死的 179 期數字在換模型後就過期了，而且沒人發現。
    """
    rows = trend_bucket_rows(hold_days)
    thr = trend_threshold(hold_days)
    if not rows or thr is None:
        return ""
    neg = [r for r in rows if r["excess"] <= 0]
    top = rows[-1]
    rho = trend_monotonicity(hold_days)
    from services.scoring import BUY_BAR
    neg_txt = (f"**{neg[0]['lo']}–{neg[-1]['hi']} 分區間的超額報酬為負**"
               f"（{min(r['excess'] for r in neg):+.2f}% ~ "
               f"{max(r['excess'] for r in neg):+.2f}%），" if neg else "")
    # 買進線與轉正點的關係照實寫（第 8 步以前一律寫「買進線取較保守的 50 分」，那是轉正點還在 40 分時的說法；
    # 官方資料上轉正點就是 50，買進線就是轉正的那一格，不是比它保守）。
    # 買進線下方那一格若與 0 無異，就是「不要再往下放」的理由。
    bar_row = next((r for r in rows if r["hi"] <= BUY_BAR
                    and r["hi"] > BUY_BAR - 10), None)
    below_txt = (f"{bar_row['range']} 分 {bar_row['excess']:+.2f}%、t={bar_row['t']:+.2f}，"
                 + ("與 0 無異" if not bar_row.get("significant") else "顯著")
                 if bar_row else "")
    if thr == BUY_BAR:
        bar_txt = f"　（買進線 {BUY_BAR:.0f} 就是轉正的那一格" + (f"；{below_txt}" if below_txt else "") + "）"
    elif thr < BUY_BAR:
        bar_txt = (f"　（買進線 {BUY_BAR:.0f} 比轉正點高"
                   + (f"：{below_txt}，所以不往下放" if below_txt else "") + "）")
    else:
        bar_txt = f"　（⚠️ 轉正點高於買進線 {BUY_BAR:.0f}）"
    sig_pos = [r for r in rows if r["excess"] > 0 and r.get("significant")]
    sig_txt = (f"；{sig_pos[0]['lo']} 分以上 {len(sig_pos)} 格顯著為正" if sig_pos and all(
        r.get("significant") for r in rows if r["lo"] >= sig_pos[0]["lo"]) else "")
    return (
        f"{neg_txt}約 **{thr:.0f} 分以上轉正**{bar_txt}{sig_txt}；最高區間 "
        f"**{top['range']} 分：超額 {top['excess']:+.2f}%、t={top['t']:+.2f}、"
        f"贏大盤 {top['beat_rate']:.0f}%**。"
        + (f"　分數與後續超額的單調性 ρ={rho:+.2f}。" if rho is not None else "")
    )


def buy_bar() -> float:
    """
    三頁共用的買進門檻（趨勢分量表）—— 就是 `services.scoring.BUY_BAR`。

    ⚠️ 這裡曾經回傳 `trend_threshold()`（分桶表的「超額轉正點」＝40 分），
    於是同一件事在畫面上有兩個數字：智能選股按 50 分篩選、說明也寫 50，
    但個股分析的儀表板與我的持股的「實證門檻檢視」卻寫 40——
    一檔 45 分的股票在個股頁顯示「✅ 已達實證門檻」，在選股頁卻根本不會出現。
    `services/scoring.py` 已說明為何**刻意不採用轉正點**：40–50 那一格
    t 值只有 0.2~1.2，與 0 沒有統計差異，拿它當門檻是把雜訊當訊號。
    """
    from services.scoring import BUY_BAR
    return BUY_BAR


def overheat_badge(overheat: dict, compact: bool = True) -> str:
    """
    「利多已反映／漲多留意」徽章 —— 三頁共用。

    先前這個提醒只寫在個股分析頁的風險警語裡，選股頁與持股頁完全看不到，
    於是使用者在持股頁看到台虹長線 88 分卻沒有任何「它已經漲 105%、本益比 91」
    的提示。判斷邏輯在 `technical.overheat_flag()`（唯一實作），這裡只負責畫。
    """
    if not overheat:
        return ""
    lvl = overheat.get("level")
    color = "#f44336" if lvl == "high" else "#ff9800"
    icon = "🔥" if lvl == "high" else "⚠️"
    txt = overheat.get("short", "")
    if compact:
        tip = "　".join(overheat.get("bits", []))
        return (f"<span title='{tip}' style='background:{color}22;color:{color};"
                f"border:1px solid {color}66;border-radius:4px;padding:1px 5px;"
                f"font-size:10px;font-weight:700;margin-right:4px;'>"
                f"{icon}{txt}</span>")
    return (f"<div style='font-size:11px;color:{color};'>{icon} <b>{txt}</b>　"
            f"{'　'.join(overheat.get('bits', []))}</div>")


def trend_cell(trend_score, min_width=104, primary=True) -> str:
    """
    趨勢結構分 —— **全站的選股訊號**，卡片上要最顯眼。

    分數本身就是百分位，所以副標直接寫「贏過全市場 X%」，
    使用者不必去記「幾分算高」。
    """
    if trend_score is None:
        return (f"<div style='min-width:{min_width}px;text-align:center;"
                f"font-size:11px;color:#666;'>趨勢分 —<div>（尚未全市場掃描）</div></div>")
    color = ("#4caf50" if trend_score >= 80 else "#a9e34b" if trend_score >= 70
             else "#ff9800" if trend_score >= 50 else "#f44336")
    ring = (f"box-shadow:0 0 0 2px {color};border-radius:10px;"
            f"background:rgba(255,255,255,0.03);" if primary else "")
    return (
        f"<div style='min-width:{min_width}px;text-align:center;padding:5px 8px;{ring}'>"
        f"<div style='font-size:26px;font-weight:900;color:{color};line-height:1;'>"
        f"{trend_score:.0f}</div>"
        f"<div style='font-size:10px;color:#aaa;margin-top:2px;'>趨勢結構分 ★</div>"
        f"<div style='font-size:9px;color:#78909c;'>贏過全市場 {trend_score:.0f}%</div>"
        f"</div>"
    )


# 體質分（純品質）的等級界線。**不要沿用 recommendation.BASE_THRESHOLDS**——
# 那組 68/58/48/38 是為「綜合評分」設計的，量表不同。
#
# 界線對齊全市場實際分位（895 檔、日成交 2 億以上）：
#   p25=37　中位=52　p75=64　p90=70　p95=76　max=82
# 所以 ≥70 約是前 10%、≥60 約是前 30%、45~60 是中段。
# ⚠️ 拿掉估值因子後分布整體下移（少了便宜股 +12、高殖利率 +7 的加分），
#    舊的 75/62/50/38 會讓「體質優」變成前 5% 的稀有品，因此重新校準過。
HEALTH_BANDS = [(70, "體質優", "#4caf50"), (60, "體質良好", "#a9e34b"),
                (45, "體質中等", "#ff9800"), (32, "體質偏弱", "#f44336")]


def health_grade(fund_score) -> dict:
    """
    **基本面分** → 體質等級（不是買賣動作）。三頁共用的唯一實作。

    ⚠️ 體質看的是**基本面分**，不是綜合評分。綜合評分有 35% 是技術分
    （與趨勢結構分重複計算同一件事）、15% 新聞（有反身性）、15% 分析師目標價，
    拿它當「體質」名實不符。真正在講營收／ROE／淨利率／負債的是基本面分。
    """
    if fund_score is None:
        return {"label": "無資料", "color": "#78909c"}
    for bar, label, color in HEALTH_BANDS:
        if fund_score >= bar:
            return {"label": label, "color": color}
    return {"label": "體質差", "color": "#b71c1c"}


def health_cell(fund_score, min_width=88, has_financials=True,
                total_score=None) -> str:
    """
    基本面分 —— 顯示成**體質等級**，不是買賣動作。

    ⚠️ 這是使用者實際踩到的坑：卡片上「趨勢結構分 99 ★」旁邊緊接著一個
    「⛔ 建議出場」，而那個動作是從**綜合評分**算的（`_action_for(total_score)`），
    它的數字卻排在更右邊。等於把 A 的結論貼在 B 的數字旁邊，
    使用者只能問「到底該看哪個」。

    體質是**基本面分**（營收成長／ROE／淨利率／毛利率相對同業／負債），
    **不含估值**（2026-09-15 移出），也不是綜合評分。
    綜合評分縮成底下一行小字，因為它混了 35% 技術分（與趨勢結構分重複）、
    15% 新聞與 15% 分析師目標價，當「體質」看名實不符。

    has_financials=False 會明講「無財報資料」而不是給一個看起來正常的數字。
    `calculate_fundamental_score` 缺項就不加減分，於是**沒資料的股票會停在
    50 分**，和「各項剛好市場中位」的 56 幾乎分不出來——不標出來的話，
    任何以基本面為條件的篩選都會把「查無資料」當成「體質中等」放行。

    ⚠️ 2026-09-15 改用公開資訊觀測站的批次財報之後，**粗掃也算得出體質分**
    （涵蓋約 99%），所以 has_financials=False 的意思已經不是「還沒深度分析」，
    而是「官方批次財報查無這一檔」。兩條路徑用同一個判準
    （`fundamental.analyze_fundamentals` 回傳的 has_financials）。
    """
    if fund_score is None:
        return f"<div style='min-width:{min_width}px;'></div>"
    if not has_financials:
        return (f"<div style='min-width:{min_width}px;text-align:center;padding:5px 8px;'>"
                f"<div style='font-size:20px;font-weight:800;color:#666;line-height:1;'>—</div>"
                f"<div style='font-size:10px;color:#aaa;margin-top:2px;'>體質</div>"
                f"<div style='font-size:9px;color:#ffa726;' title='公開資訊觀測站的"
                f"批次財報查無這一檔（全市場涵蓋約 99%），沒有 ROE／營收成長／淨利率／"
                f"毛利率，算不出體質。不是「還沒深度分析」——粗掃也算得出體質分。'>"
                f"無財報資料</div></div>")
    g = health_grade(fund_score)
    label, color = g["label"], g["color"]
    sub = ("" if total_score is None else
           f"<div style='font-size:9px;color:#78909c;'>綜合 {total_score}</div>")
    return (
        f"<div style='min-width:{min_width}px;text-align:center;padding:5px 8px;'>"
        f"<div style='font-size:22px;font-weight:800;color:{color};line-height:1;'>"
        f"{fund_score}</div>"
        f"<div style='font-size:10px;color:#aaa;margin-top:2px;'>體質（基本面）</div>"
        f"<div style='font-size:9px;color:{color};'>{label}</div>{sub}</div>"
    )


def potential_cell(pot_total, primary=False, min_width=76) -> str:
    """
    潛力分。**一定要帶上「多頭失效」的註記**——它在卡片上長得跟趨勢分一樣是個
    大數字，不標清楚就會被當成另一個選股依據（實證是持有3個月顯著為負）。
    """
    color = "#7986cb"
    ring = (f"box-shadow:0 0 0 2px {color};border-radius:10px;"
            f"background:rgba(255,255,255,0.03);" if primary else "")
    return (
        f"<div style='min-width:{min_width}px;text-align:center;padding:5px 8px;{ring}'>"
        f"<div style='font-size:22px;font-weight:800;color:{color};line-height:1;'>"
        f"{pot_total}</div>"
        f"<div style='font-size:10px;color:#aaa;margin-top:2px;'>潛力分"
        f"{' ★' if primary else ''}</div>"
        f"<div style='font-size:9px;color:#78909c;'>多頭失效</div></div>"
    )


# 兩個分數差多少才值得解釋。個股分析頁用的也是這個門檻，維持一致。
DIVERGENCE_GAP = 15


def divergence_note(trend_score, fund_score, has_financials=True) -> str:
    """
    趨勢結構分與綜合評分差很多時，直接在卡片上說明該看哪個。

    不解釋的話畫面就是「99 分排第一」配上一個偏空的體質等級，
    使用者沒有辦法判斷這是矛盾還是互補。回傳空字串＝兩者一致，不必囉嗦。
    """
    if trend_score is None or fund_score is None or not has_financials:
        return ""
    gap = trend_score - fund_score
    if abs(gap) < DIVERGENCE_GAP:
        return ""
    # ⚠️ 只有**真的互相矛盾**時才解釋，光看分差不夠：趨勢 88 / 綜合 72 的差距
    #    有 16 分，但 72 分本來就是「體質佳」，硬要說「體質偏弱是風險提醒」
    #    就變成畫面自己講錯話。所以再看綜合評分落在買進線的哪一邊。
    from services.scoring import BUY_BAR
    # 「體質良好」以上就不算弱（HEALTH_BANDS 的第二階）
    weak_health = fund_score < HEALTH_BANDS[1][0]
    strong_trend = trend_score >= BUY_BAR
    if gap > 0 and not weak_health:
        return ""          # 兩邊都不差，沒有矛盾可解釋
    if gap < 0 and strong_trend:
        return ""          # 趨勢也達標，同樣沒有矛盾
    # 用與 health_cell 同一個等級字，否則格子寫「體質差」、說明寫「體質偏弱」，
    # 同一張卡片兩種說法。
    grade = health_grade(fund_score)["label"]
    if gap > 0:
        color, icon = "#ff9800", "⚠️"
        txt = (f"<b>趨勢強（{trend_score:.0f}）但{grade}（基本面 {fund_score}）</b>"
               "：價格結構排在全市場前段，這是本策略選它的理由；"
               "營收／獲利／負債面偏弱則是風險提醒，"
               "<b>不是叫你賣出</b>——基本面沒有進場時機的預測力。")
    else:
        color, icon = "#78909c", "ℹ️"
        txt = (f"<b>{grade}（基本面 {fund_score}）但趨勢落後（{trend_score:.0f}）</b>"
               "：營收獲利撐得住，但價格結構還沒轉強，進場時機訊號偏弱。")
    return (f"<div style='font-size:11px;color:#cfd8dc;margin-top:6px;"
            f"padding:5px 10px;background:#161b26;border-left:3px solid {color};"
            f"border-radius:4px;'>{icon} {txt}</div>")


# 說明用的實例股票：體質優／中／弱各一檔，看得出分數跨度。
# 台泥刻意留著——它是「水泥業同業不足 10 檔 → 毛利率那一項不計分」的例子。
_HEALTH_EXAMPLES = [("2330", "台積電"), ("2454", "聯發科"), ("1101", "台泥")]


def health_examples() -> str:
    """
    說明頁的實例 —— **即時算，不寫死**。

    ⚠️ 這裡原本是一張手寫表（台積電 → 77、聯發科 → 60）。加入「毛利率（相對同業）」
       之後實際分數變成 82 / 62，而畫面上的數字沒人會記得改——這正是本專案
       已經犯過四次的「換了模型、文字沒跟著改」。`check_consistency.py` 只抓
       回測數字與門檻數字，抓不到這一類，所以直接改成生成式。

    走的路徑與 `universe.scan_universe` 逐字相同（官方批次財報 + 官方快照 +
    `attach_peer_metrics`），所以這張表上的分數與卡片上的一定一致。
    取不到資料時回傳空字串，寧可不顯示也不要印一組沒有根據的數字。
    """
    try:
        from services.financials import get_bulk_fundamentals
        from services.universe import get_full_market_snapshot
        from services.fundamental import (
            calculate_fundamental_score, attach_peer_metrics,
        )
        bulk = get_bulk_fundamentals()
        snap = get_full_market_snapshot()
    except Exception:
        return ""

    lines = []
    for sid, name in _HEALTH_EXAMPLES:
        fin = bulk.get(sid) or {}
        meta = snap.get(sid) or {}
        if not fin:
            continue
        fundamentals = {
            "pe_ratio": meta.get("pe"), "pb_ratio": meta.get("pb"),
            "dividend_yield": meta.get("dy"),
            "roe": fin.get("roe"), "profit_margin": fin.get("profit_margin"),
            "revenue_growth": fin.get("revenue_growth"),
            "debt_to_equity": fin.get("debt_to_equity"),
            "gross_margin": fin.get("gross_margin"),
        }
        try:
            attach_peer_metrics(fundamentals, sid)
            score, reasons = calculate_fundamental_score({}, fundamentals)
        except Exception:
            continue
        detail = "　/　".join(reasons) if reasons else "各項皆無資料，停在中性 50"
        lines.append(f"- **{sid} {name} → {score}**　{detail}")
    return "\n".join(lines) + "\n" if lines else ""


def health_explainer() -> str:
    """
    體質分怎麼算的 —— 使用者直接問過，寫在畫面上而不是只留在程式碼裡。

    等級界線由 HEALTH_BANDS 生成；因子點數表對應
    `fundamental.calculate_fundamental_score()`，改那邊的分級時要一起改這裡。

    ⚠️ 加入「毛利率（相對同業）」後已重新量過：掃描池 875 檔的分位
    （p25=36、中位=52、p75=64、p90=73）與加入前幾乎相同，
    所以 HEALTH_BANDS **不需要**跟著調。
    """
    bands = "　→　".join(f"**{lab}** ≥{bar}" for bar, lab, _ in HEALTH_BANDS)
    from services.evidence import strategy_stats
    _vparts = []
    for _h, _lab in ((20, "1個月"), (60, "3個月")):
        _d = strategy_stats("lowpe", _h)
        if _d:
            _tag = ("顯著為負" if (_d.get("significant") and _d["excess"] < 0)
                    else "方向為負、未達校準門檻" if _d["excess"] < 0 else "為正")
            _vparts.append(f"持有{_lab} {_d['excess']:+.2f}%（{_tag}）")
    val_line = ("純低本益比（相對同業便宜）" + "、".join(_vparts) + "（見策略對照表）"
                if _vparts else "純低本益比的實證見策略對照表")
    return f"""
**體質分＝五個「賺不賺錢」的因子，不含估值。**

每個因子對照**台股實際分位數**給正負點（不是課本上的絕對規則），加總成 raw，再：

```
體質分 = 50 + 45 × tanh(raw ÷ 45)
```

| 因子 | 校準基準（市場分位） | 點數 |
|---|---|---|
| ROE | p25≈9%、p50≈15.5%、p75≈23% | +14 ～ −16 |
| 營收年增 | p25≈10%、p50≈23%、p75≈37% | +12 ～ −14 |
| 淨利率 | p25≈7.6%、p50≈14.6%、p75≈28% | +10 ～ −14 |
| **毛利率（相對同業）** | p25≈−8.7pp、p50≈0pp、p75≈+10.9pp、p90≈+23pp | +10 ～ −10 |
| 負債權益比 | p50≈30、p75≈81 | +5 ～ −12 |

等級（對齊全市場分位：中位 52、p75 64、p90 70）：{bands}

### 毛利率為什麼要「相對同業」
毛利率**極度吃產業**：產業中位數從生技醫療 41% 到電子通路 8.3%，差 33 個百分點；
個股層級台積電 67% vs 鴻海 6.2%。直接套全市場級距等於系統性地獎勵半導體／生技、
處罰通路組裝——那不是體質差，是商業模式不同（跟金融業不計負債權益比同一個道理）。
所以這一項量的是「**在自己的產業裡贏不贏同業**」，單位是百分點。
同業中位數取自官方產業別分類，檔數不足的產業不計分。

已經有淨利率了為什麼還要它：毛利率在損益表**上半部**，不會被業外一次性損益汙染；
而且它量的是相對位置，與淨利率的絕對水準是不同訊號。點數刻意給得比 ROE 小
（±10 vs ±16），因為兩者仍有部分重疊。

### 為什麼不含本益比與殖利率
品質與價值在因子投資裡是**兩個獨立因子**，分開的理由正是它們常常負相關
——好公司通常貴。混成一個數字，兩個問題都答不清楚。對本站更有三個理由：

1. **這裡量過估值是負的**：{val_line}。
   混進來等於讓體質分獎勵一個自己量過會賠錢的因子。實測：
   亞泥品質 39 卻因本益比 9.7 被加到 58，聯發科品質 60 卻因本益比 75 掉到 46。
2. **估值已經另外顯示**：卡片有獨立的本益比徽章，過熱警示也用本益比判斷。
3. **體質門檻是加掛在動能策略上的**，而動能本來就會挑到漲多因此偏貴的股票。
   帶估值的體質分會系統性扣它們分，等於用濾網抵銷主訊號。

⚠️ 殖利率也是價格掛勾的（殖利率 = 股利 ÷ 股價），所以跟本益比一起歸在估值。

**為什麼要用 tanh 壓縮**：原本用課本門檻（「ROE>10 就加分」），結果中位數股票
幾乎拿滿所有加分，31 檔裡有 13 檔 ≥90 分、7 檔並列 100 分，這個維度等於沒有
鑑別力。改用市場分位當基準再壓縮之後，即使每項都拿滿也只到約 89 分，
強者之間的排序才留得住。

**實例**（即時算，不是寫死的；與卡片走同一條路徑）
{health_examples()}
本益比完全不影響上面任何一個數字——貴不貴請看本益比徽章。

**三個限制**
1. **50 分不是「中等」，是「什麼都沒加減」**。缺欄位就跳過不扣分，
   所以查無財報也會落在 50 附近。因此另外用 `has_financials` 標記，
   不靠分數判斷有沒有資料。
2. **只看獲利能力，不看貴不貴**。體質優的股票可能已經很貴——
   這正是為什麼它不能單獨當買進理由。
3. **金融業不計負債權益比**。銀行的存款就是負債，D/E 動輒 1200，
   而分級是以一般產業校準的（p75≈81），照算會把每家金融股打成「財務風險大」。

**資料來源**：公開資訊觀測站的批次財報（綜合損益表／資產負債表／月營收），
證交所與櫃買各一組，涵蓋約 99% 的上市櫃股。ROE 依季別年化（當期累計 × 4÷季別）。
⚠️ 它是**當期累計數**，與 yfinance 的 TTM 窗口不同，數字不會完全一樣。
"""


def score_legend() -> str:
    """
    卡片上每個數字是什麼、哪個能拿來選股 —— 三頁共用的唯一說明。

    **所有數字都從實證檔生成。** 這張表先前是手寫的，換模型後就過期了，
    而且沒有任何測試會抓到（`check_consistency.py` 就是為此而寫的）。
    """
    from services.evidence import (
        strategy_stats, get_stats_for_model, trend_bucket_rows,
    )
    from services.recommendation import weight_note_str
    # 權重一律引用 recommendation 的定義。手寫的那份原本寫成
    # 「技術40%＋基本面30%」，與實際的 35/35 不符，而且沒有任何測試會抓到。
    _wnote = weight_note_str(True).replace(" + ", "＋").replace(" ", "")
    tr = strategy_stats("trend", 60) or {}
    lp = strategy_stats("lowpe", 60) or {}
    lp1 = strategy_stats("lowpe", 20) or {}
    ct = strategy_stats("contrarian", 60) or {}

    def _icon(d, neg_icon="⛔"):
        """✅／⛔ 只給過校準門檻的；沒過就是 🟡。不要依 t 的大小自己判斷。"""
        if not d or not d.get("significant"):
            return "🟡"
        return "✅" if d.get("excess", 0) > 0 else neg_icon
    lp_icon = "⛔" if any(_icon(d) == "⛔" for d in (lp1, lp)) else "🟡"
    total = get_stats_for_model("綜合強勢(技術)", 20) or {}

    def fmt(d, extra=""):
        if not d:
            return "（無實證資料）"
        sig = "" if d.get("t") is None else f"、t={d['t']:+.2f}"
        if d.get("t") is not None:
            sig += ("（顯著）" if d.get("significant") else
                    f"（未達校準門檻 ±{d['t_crit']:.2f}）" if d.get("t_crit") else "")
        return f"超額 **{d['excess']:+.2f}%**{sig}{extra}"

    rows = trend_bucket_rows(60)
    top = rows[-1] if rows else None
    trend_line = (f"{_icon(tr)} **本站的排序主訊號**。持有3個月{fmt(tr)}"
                  f"、贏大盤 {tr.get('beat_rate', 0):.0f}%"
                  if tr else "★ 選股主訊號")
    if top:
        trend_line += f"；最高分區間（{top['range']}）達 {top['excess']:+.2f}%"

    total_line = ("🟡 弱。"
                  + (f"超額 {total.get('excess_return', 0):+.2f}%、"
                     f"t={total.get('t_stat', 0):+.2f}"
                     f"（{'顯著' if total.get('significant') else '**不顯著**'}）"
                     if total else "預測力弱")
                  + "。當健檢用，不要拿來排序")

    return f"""
| 卡片上的數字 | 代表什麼 | 能當選股指標嗎 |
|---|---|---|
| **趨勢結構分** ★ | 距季線／均線排列／季線斜率在**當日全市場的百分位**。80 分＝趨勢強度贏過八成股票 | {trend_line} |
| **體質（基本面）** | ROE／營收成長／淨利率／**毛利率（相對同業）**／負債，對照台股實際分位數校準。**不含估值** | 🟡 體質好不代表會漲——這是**風險面**，不是進場時機 |
| 本益比徽章 | 貴不貴（估值）。刻意與體質分開：好公司通常貴，混在一起兩個問題都答不清 | {lp_icon} 單獨用不會賺（見下方「本益比」列） |
| 綜合評分（小字） | {_wnote}。有 35% 是技術分，與趨勢結構分重複計算同一件事 | {total_line} |
| 潛力分 | 低基期／成長／上漲空間，找「還沒漲的」。**題材已不計分** | {_icon(ct)} 持有3個月{fmt(ct)} |
| 極短／短／中 週期評分 | 各持有期的技術強弱（1–3天／1週／1個月） | 🟡 越短週期越弱，僅供參考 |
| 本益比 | 估值 | {lp_icon} **單獨用不會賺**：持有1個月{fmt(lp1)}；3個月{fmt(lp)} |
| 融資使用率 | 籌碼風險 | ⛔ 回測顯示無選股訊號，只當**風險警示**用 |

**結論：選股看「趨勢結構分」，其他都是背景資訊。**
但它是純技術的**相對排名**，不看貴不貴——高分常常正是因為已經漲很多，
請搭配 🔥 過熱警示與本益比一起看。

### 高分卻顯示「體質差」，該看哪個？
**兩個都要看，但它們回答的是不同問題：**

| | 回答什麼 | 高分代表 |
|---|---|---|
| 趨勢結構分 ★ | **現在是不是進場時機** | 價格結構強，排在全市場前段 |
| 體質（基本面） | **這家公司賺不賺錢** | 營收成長、ROE、淨利率、負債健康（不看貴不貴） |

一檔股票可以「趨勢很強、體質很差」——漲很多所以估值貴、籌碼亂，
這在強勢股身上很常見（台虹就是：趨勢 99、本益比 93、近 60 日漲逾一倍）。
**這不是矛盾，是兩件事。**

排序與進出場看**趨勢結構分**（五個策略裡平均超額最高的那個，實際數字見上表）；
體質只給等級當風險提醒，它沒有進場時機的預測力，
所以卡片上不會用它說「買進」或「出場」。
兩者差距大時，卡片下方會直接寫出該怎麼讀，不必自己猜。

⚠️ **體質分全市場都算得出來**（公開資訊觀測站的批次財報，涵蓋約 99%），
不必深度分析。少數查不到的會標「無財報資料」而不是給一個看起來正常的分數
——因為缺項不加減分，沒資料的會停在 50 分，和「各項剛好市場中位」的 56 分
幾乎分不出來。
"""


def strategy_caption(key: str, hold_days: int = 60) -> str:
    """
    策略選單上的說明 —— **一律用可比較的數字，不要用形容詞**。

    先前寫的是「✅實證最強」「✅族群動能有效」，使用者無從判斷哪個強；
    而且那些數字來自不同次回測，本來就不能互比。現在全部來自
    `strategy_comparison.json`（同一批日期、同一個基準、同一次執行）。
    """
    from services.evidence import strategy_stats, strategy_ranking
    st = strategy_stats(key, hold_days)
    if not st:
        return "（尚未納入策略對照回測）"
    rank = [k for k, _ in strategy_ranking(hold_days)].index(key) + 1
    total = len(strategy_ranking(hold_days))
    # 顯著與否用校準門檻（strategy_stats 已補上 significant／t_crit），不要寫 1.96
    good = st["excess"] > 0 and st.get("significant")
    bad = st["excess"] < 0 and st.get("significant")
    icon = "✅" if good else "⛔" if bad else "🟡"
    lab = {20: "1個月", 40: "2個月", 60: "3個月"}.get(hold_days, f"{hold_days}日")
    crit = f"（門檻 ±{st['t_crit']:.2f}）" if st.get("t_crit") else ""
    if st.get("threshold_may_be_low"):
        crit += "⚠️門檻可能偏低"
    return (f"{icon} 第{rank}/{total}名　持有{lab}超額 **{st['excess']:+.2f}%**"
            f"　t={st['t']:+.2f}{crit}　贏大盤 {st['beat_rate']:.0f}%"
            + (f"　·　{vs_0050_text(key, hold_days)}" if vs_0050_text(key, hold_days) else ""))


def vs_0050_text(key: str, hold_days: int = 60, bold: bool = True) -> str:
    """
    「比 0050 多／少多少」—— 第 9 步的產品決定，選股頁每個策略的實證旁都要有。
    數字與顯著與否全部讀實證檔（strategy_comparison.json 的 vs_0050，校準門檻），不要寫死。
    """
    from services.evidence import strategy_vs_0050
    v = strategy_vs_0050(key, hold_days)
    if not v:
        return ""
    exc = v["excess"]
    word = "多" if exc >= 0 else "少"
    num = f"**{abs(exc):.2f}%**" if bold else f"{abs(exc):.2f}%"     # 「多／少」已經講了方向
    sig = "統計顯著" if v.get("significant") else "不顯著"
    return f"比同期買 0050 {word} {num}（t={v['t']:+.2f}，{sig}）"


def strategy_table(hold_days: int = 60) -> str:
    """五個策略的並排比較 —— 同一次回測，直接可比。"""
    from services.evidence import (
        strategy_ranking, strategy_walk_forward, load_strategy_comparison,
    )
    from services.strategies import STRATEGIES
    rows = strategy_ranking(hold_days)
    if not rows:
        return ""
    meta = load_strategy_comparison()
    label = {s["key"]: s["label"] for s in STRATEGIES}
    lab = {20: "1個月", 40: "2個月", 60: "3個月"}.get(hold_days, f"{hold_days}日")
    out = [f"| 名次 | 策略 | 持有{lab}超額 | t值 | 贏大盤 | 走查前半 | 走查後半 |",
           "|---|---|---|---|---|---|---|"]
    for i, (k, v) in enumerate(rows, 1):
        w = strategy_walk_forward(k, hold_days)
        f, s = w.get("first_half"), w.get("second_half")
        flip = ""
        if f is not None and s is not None and f * s < 0:
            flip = " ⚠️翻盤"
        out.append(
            f"| {i} | {label.get(k, k)} | **{v['excess']:+.2f}%** | {v['t']:+.2f} | "
            f"{v['beat_rate']:.0f}% | {f:+.2f}% | {s:+.2f}%{flip} |"
        )
    out.append("")
    out.append(f"*{meta.get('generated_periods', '—')} 期（{meta.get('date_range', ['', ''])[0]}"
               f" ~ {meta.get('date_range', ['', ''])[1]}）、每次選前 "
               f"{meta.get('topn', 10)} 名、扣成本前。*"
               "**同一批換股日、同一個等權基準，所以這張表可以直接比。**")
    return "\n".join(out)


def cross_evidence(keys, hold_days: int = 60) -> str:
    """
    交叉篩選的實證 —— 逐組報出「交集 vs 單獨用較強的那個」。

    使用者要用這個選股，就必須看到它到底有沒有比較好。

    ⚠️ **結語一定要由資料生成，不要寫死。** 這裡原本寫死「每一組可測的交集
    都比較差」，2026-09-22 重跑後 `趨勢∩族群` 變成 +8.65% vs 單獨 +6.57%
    （交集反而贏），寫死的那句話就當場變成畫面自己打自己。
    而且**兩次跑出來的方向相反**（上一次是 +6.29% vs +6.81%，交集較差），
    代表這個組合的估計本身不穩定——所以結語只陳述「這次幾組贏、幾組輸」，
    不下「交集比較好／比較差」的通則。
    """
    from itertools import combinations
    from services.evidence import cross_stats, strategy_stats, cross_top_n
    from services.strategies import STRATEGIES
    label = {s["key"]: s["label"] for s in STRATEGIES}
    n = cross_top_n()
    lines, any_row, deltas = [], False, []      # deltas: (差, 顯著與否, 有沒有配對檢定)
    for a, b in combinations(keys, 2):
        c = cross_stats(a, b, hold_days)
        if not c or not c.get("periods"):
            lines.append(f"| {label.get(a, a)} ∩ {label.get(b, b)} | "
                         f"樣本不足 | — | — | — |")
            continue
        any_row = True
        sa = strategy_stats(a, hold_days).get("excess", 0)
        sb = strategy_stats(b, hold_days).get("excess", 0)
        best = max(sa, sb)
        pv = c.get("paired") or {}
        if pv.get("mean_diff") is not None:
            # 同一批日期的逐期差（配對檢定）；沒過校準門檻就不下好壞
            d, sig = pv["mean_diff"], bool(pv.get("significant"))
            mark = ("✅" if d > 0 else "⛔") if sig else "—"
            cell = f"{d:+.2f}% {mark}（p={pv['p_value']:.2f}）"
            deltas.append((d, sig, True))
        else:
            d = c["excess"] - best
            cell = f"{d:+.2f}%（未經配對檢定）"
            deltas.append((d, False, False))
        lines.append(
            f"| {label.get(a, a)} ∩ {label.get(b, b)} | {c['periods']} 期"
            f"（平均 {c.get('avg_picks', 0):.1f} 檔）| **{c['excess']:+.2f}%** | "
            f"{best:+.2f}% | {cell} |"
        )
    if not lines:
        return ""
    lab = {20: "1個月", 40: "2個月", 60: "3個月"}.get(hold_days, f"{hold_days}日")
    head = (f"每個策略取前 {n} 名取交集，持有{lab}的超額報酬：\n\n"
            f"| 組合 | 有交集期數 | 交集超額 | 單獨用較強的那個 | 差異 |\n"
            f"|---|---|---|---|---|\n")
    # 結語由上表的實際差異生成。寫死會出事：不同次回測方向會變號。
    tot = len(deltas)
    paired = [x for x in deltas if x[2]]
    if paired:
        sw = sum(1 for d, s, _ in paired if s and d > 0)
        sl = sum(1 for d, s, _ in paired if s and d < 0)
        verdict = (f"**同一批日期配對檢定下，{len(paired)} 組裡顯著較好 {sw} 組、"
                   f"顯著較差 {sl} 組，其餘與 0 無法區分。**")
    elif tot:
        win = sum(1 for d, _, _ in deltas if d > 0)
        verdict = (f"**這次 {tot} 組裡有 {win} 組的平均高於「單獨用較強的那一個」、"
                   f"{tot - win} 組較低（不同批日期的平均相減，未經配對檢定）。**")
    tail = (f"\n\n{verdict}\n\n"
            "⚠️ 這些數字**跨次執行會變號**（同一組 趨勢∩族群 在兩次回測裡一次較差、"
            "一次較好），交集期數又比單押少，估計本來就比較不穩。"
            "→ 交叉篩選適合用來**找共識標的、縮小研究範圍**，"
            "不要憑這張表斷定它一定比單押強或弱。"
            if any_row else "")
    return head + "\n".join(lines) + tail


def exit_plan(trend_score, rank=None, compact=True) -> str:
    """
    出場建議 —— **建議「跌破買進線才賣」，另外兩種當參考**。三頁共用，數字全部由實測檔生成。

    第 9 步的產品決定（使用者，2026-12-18）：只主推一種條件，「掉出前 N 名就換」與
    「持滿 60 個交易日就賣」列為參考做法，各附實測數字。

    ⚠️ 主推哪一種是**產品選擇，不是實證結論**，畫面要照數字講清楚：
      · 參考做法的範圍（所有起始位移）與建議做法重疊，就說「分不出高下」；
        參考做法的中位數較高時要點名（第 6 步實測：持滿 60 日 +7.5% 高於跌破買進線 +5.7%）；
      · 某個參考做法在所有起始位移都高於建議做法，要警告 —— 那時這個建議就站不住了；
      · 換手是否最低、持有天數也都讀實證檔，不要寫死「成本最低」；
      · 持滿 20 日在所有起始位移都為負時照實警告（它不在參考清單，但那是使用者最可能想到的做法）。
    精簡版只有一行：建議條件＋同規則中位持有天數，參考做法只列名稱與中位持有天數。
    """
    from services.evidence import exit_rules
    from services.scoring import BUY_BAR

    def _days(d):
        v = d.get("median_holding_days")
        return f"{v:.0f}" if isinstance(v, (int, float)) else "—"

    er = exit_rules()
    if not er or trend_score is None:
        return ""
    br, rk, t60, t20 = (er.get(k) or {} for k in ("bar", "rank", "time60", "time20"))
    topn = load_portfolio_sim_topn()
    gap = trend_score - BUY_BAR
    cond = (f"跌破 {BUY_BAR:.0f} 分（目前 {trend_score:.0f}，還有 {gap:.0f} 分緩衝）"
            if gap >= 0 else f"**已跌破 {BUY_BAR:.0f} 分**（目前 {trend_score:.0f}）")
    rank_now = f"目前第 {rank} 名，" if rank else ""
    refs = [(f"掉出前 {topn} 名就換", rk), ("持滿 60 個交易日就賣", t60)]
    refs = [(n, d) for n, d in refs if d.get("excess_annual_pct") is not None]
    if compact:
        ref_txt = "、".join(
            (f"掉出前 {topn} 名（{rank_now}中位持有 {_days(d)} 日）" if d is rk
             else f"持滿 60 日（中位持有 {_days(d)} 日）")
            for n, d in refs)
        return (f"🚪 建議出場：{cond}，同規則中位持有 **{_days(br)} 日**"
                + (f"　·　參考做法：{ref_txt}" if ref_txt else ""))

    def _rng(d):
        lo, hi = d.get("excess_annual_min_pct"), d.get("excess_annual_max_pct")
        return f"（起始位移範圍 {lo:+.1f} ~ {hi:+.1f}）" if lo is not None and hi is not None else ""

    def _line(name, d):
        exc, mdd = d.get("excess_annual_pct"), d.get("max_drawdown_pct")
        to = (d.get("avg_turnover") or 0) * 100
        mdd_txt = f"、最大回檔 {mdd:.1f}%" if mdd is not None else ""
        return (f"**{name}** → 年化超額 {exc:+.1f}%{_rng(d)}{mdd_txt}、"
                f"中位持有 {_days(d)} 日、換手 {to:.0f}%")

    b_exc = br.get("excess_annual_pct")
    if b_exc is None:
        return ""
    lines = [f"**建議：趨勢結構分跌破買進線（{BUY_BAR:.0f} 分）才賣。** 目前 {trend_score:.0f} 分"
             + (f"，還有 {gap:.0f} 分緩衝。" if gap >= 0 else "，**已經跌破**。"),
             "· " + _line("跌破買進線才賣（建議）", br)]
    # markdown 的單一換行會被併成同一行，用硬換行（行尾兩個空白）
    lines.append("其他做法（參考）：  \n" + "  \n".join("· " + _line(n, d) for n, d in refs) if refs else "")

    # 建議是產品選擇，實測站不站得住，照數字講
    b_lo, b_hi = br.get("excess_annual_min_pct"), br.get("excess_annual_max_pct")
    beat = [n for n, d in refs if b_hi is not None and d.get("excess_annual_min_pct") is not None
            and d["excess_annual_min_pct"] > b_hi]
    below = [n for n, d in refs if b_lo is not None and d.get("excess_annual_max_pct") is not None
             and d["excess_annual_max_pct"] < b_lo]
    higher = [n for n, d in refs if d["excess_annual_pct"] > b_exc and n not in beat]
    notes = []
    if beat:
        notes.append("⚠️ " + "、".join(beat) + "在所有起始位移都高於建議做法 —— 這份實測不支持這個建議。")
    if higher:
        notes.append("、".join(higher) + "的實測中位數比建議做法高，但範圍重疊、**分不出高下**。")
    if refs and not beat and not higher and len(below) < len(refs):
        notes.append("建議做法的中位數最高，但和參考做法的範圍重疊、**分不出高下**。")
    if refs and len(below) == len(refs):
        notes.append("建議做法在所有起始位移都高於參考做法。")
    tos = [(d.get("avg_turnover"), n) for n, d in refs if d.get("avg_turnover") is not None]
    if br.get("avg_turnover") is not None and tos and br["avg_turnover"] < min(t for t, _ in tos):
        notes.append("選它的理由是換手最低（交易成本最少）、規則與選股用的是同一條線；"
                     "中位持有天數是事後統計，不是目標持有期。")
    else:
        notes.append("中位持有天數是事後統計，不是目標持有期。")
    t20_hi = t20.get("excess_annual_max_pct")
    if t20.get("excess_annual_pct") is not None and t20_hi is not None and t20_hi < 0:
        notes.append(f"⚠️ 不要短抱：持滿 20 個交易日就賣的年化超額 {t20['excess_annual_pct']:+.1f}%，"
                     "所有起始位移都為負。")
    lines.append("\n\n".join(notes))

    src = _exit_source()
    b_mdd = br.get("max_drawdown_pct")
    return ("\n\n".join(x for x in lines if x) + "\n\n" + _drawdown_warning(b_mdd, *[d.get("max_drawdown_pct") for _, d in refs])
            + (f"\n\n{src}" if src else ""))


def _exit_source() -> str:
    """
    出場數字的來源（期間、資料、評估間隔）—— 全部讀實證檔。回檔 −79% 這種數字不講期間，
    讀者不知道那是 2008 年。
    """
    from services.evidence import load_portfolio_sim
    p = load_portfolio_sim()
    rng, yrs, every = p.get("date_range"), p.get("years"), p.get("exit_every")
    if not rng or yrs is None:
        return ""
    data = "證交所官方資料（含期間內已下市公司）" if p.get("survivorship_free") else "只有存活公司的資料"
    return (f"數字來源：滾動持倉模擬，{rng[0]} ~ {rng[1]}（{yrs:.1f} 年），{data}；"
            + (f"每 {every} 個交易日評估一次出場、" if every else "")
            + f"買進取前 {p.get('topn') or 10} 名，年化超額對同池等權。")


def _drawdown_warning(*mdds) -> str:
    """
    回檔警語 —— **由實證檔生成**，不要寫死數字。

    ⚠️ 這句原本寫死「兩者的最大回檔都在 −40% 以上，而同期基準只有 −27%」。
       `check_consistency` 檢查 1 當時抓不到，因為它的樣式要求小數點，
       而這兩個是整數百分比（樣式已修）。重跑一次模擬數字就會變，
       寫死等於在畫面上斷言一個不再成立的下限。
    """
    from services.evidence import load_portfolio_sim
    b = (load_portfolio_sim().get("benchmark") or {}).get("max_drawdown_pct")
    worst = min([m for m in mdds if m], default=None)
    if worst is None:
        return ""
    # 「都在 X% 附近」會誇大表現較好的那個——取最深的那一個並說成「最深到」
    if b is None:
        return (f"⚠️ 最深的一次回檔到 {worst:.0f}%，"
                "報酬是用「中途抱得住」換來的。")
    return (f"⚠️ 最深的一次回檔到 {worst:.0f}%，而同期基準只有 {b:.0f}%。"
            "報酬是用「中途抱得住」換來的。")


def sizing_note() -> str:
    """
    「依波動調整」的實測說明 —— 全部由 portfolio_sim.json 與 portfolio_sim_invvol.json 生成。
    分不分得出高下看所有起始位移的範圍有沒有重疊，不寫死（第 9 步：做成選項，畫面寫明實測結果）。
    """
    from services.evidence import sizing_comparison, load_portfolio_sim
    rows = sizing_comparison()
    if not rows:
        return "依波動調整還沒有可以對照的實測（兩份持倉模擬不是同一份資料或同一組設定）。"

    def _rng(r):
        lo, hi = r.get("excess_annual_min_pct"), r.get("excess_annual_max_pct")
        return (lo, hi) if lo is not None and hi is not None else None

    usable = [r for r in rows if r["eq"].get("excess_annual_pct") is not None
              and r["iv"].get("excess_annual_pct") is not None
              and _rng(r["eq"]) and _rng(r["iv"])]
    if not usable:
        return "依波動調整還沒有可以對照的實測。"
    higher = sum(r["iv"]["excess_annual_pct"] > r["eq"]["excess_annual_pct"] for r in usable)
    iv_dom = [r for r in usable if _rng(r["iv"])[0] > _rng(r["eq"])[1]]
    eq_dom = [r for r in usable if _rng(r["eq"])[0] > _rng(r["iv"])[1]]

    def _fmt(r):
        lo, hi = _rng(r)
        return f"{r['excess_annual_pct']:+.1f}%（{lo:+.1f} ~ {hi:+.1f}）"

    p = load_portfolio_sim()
    rng, yrs = p.get("date_range"), p.get("years")
    head = ("依波動調整：每次換股時，近 60 個交易日漲跌幅度越大的股票買越少、越小的買越多"
            "（比例跟波動成反比）。")
    src = (f"實測（{rng[0]} ~ {rng[1]}，{yrs:.1f} 年，同一批股票、同樣的換股日）："
           if rng and yrs is not None else "實測：")
    bar = next((r for r in usable if r["kind"] == "by_exit_rule" and r["key"] == "bar"), None)
    body = ""
    if bar:
        body += (f"以建議的「跌破買進線才賣」來說，每檔一樣多年化超額 {_fmt(bar['eq'])}、"
                 f"依波動調整 {_fmt(bar['iv'])}（括號是不同起始日的最差 ~ 最好）。")
    body += f"出場規則與換股頻率共 {len(usable)} 種做法裡，依波動調整的中位數有 {higher} 種較高"
    if not iv_dom and not eq_dom:
        body += "，但每一種的範圍都和每檔一樣多重疊 —— **實測和每檔一樣多分不出高下**。"
    else:
        parts = []
        if iv_dom:
            parts.append(f"{len(iv_dom)} 種在所有起始日都比較高")
        if eq_dom:
            parts.append(f"{len(eq_dom)} 種在所有起始日都比較低")
        body += "；依波動調整有 " + "、".join(parts) + "，其餘範圍重疊、分不出高下。"
    if bar:
        ce, ci = bar["eq"].get("cost_pct"), bar["iv"].get("cost_pct")
        me, mi = bar["eq"].get("max_drawdown_pct"), bar["iv"].get("max_drawdown_pct")
        extra = []
        if ce is not None and ci is not None:
            extra.append(f"累計交易成本 {ce:.0f}% → {ci:.0f}%"
                         + ("（每次換股要把留著的股票調回比例）" if ci > ce else ""))
        if me is not None and mi is not None:
            extra.append(f"最深回檔 {me:.1f}% → {mi:.1f}%")
        if extra:
            body += "同一個出場規則，" + "、".join(extra) + "。"
    return head + src + body


def load_portfolio_sim_topn() -> int:
    from services.evidence import load_portfolio_sim
    return load_portfolio_sim().get("topn") or 10


def dist_basis_note() -> str:
    """
    趨勢分是對照**哪一天**的全市場分布算的 —— 三頁共用。

    ⚠️ 為什麼一定要顯示：趨勢結構分的定義是「贏過**當天**全市場幾 %」。
    分布檔（market_distribution.json）先前**沒有存日期**，`score_single()`
    也只判斷「檔案在不在」，於是一份幾個月前的分布會被靜靜當成基準用，
    畫面上完全看不出來。那與 `scoring` 自己寫的「寧可明講也不要給一個
    假的排名」互相矛盾。

    分數照給、不隱藏（隱藏會讓個股頁變成廢頁），但基準日必須寫出來。
    """
    from services.scoring import distribution_age, DIST_FRESH_DAYS
    asof, age = distribution_age()
    if asof is None:
        return ("⚠️ 這份全市場分布**沒有記錄基準日**（在加上日期之前就存下來的）。"
                "請到 **🎯 智能選股** 重新掃描一次，之後就會顯示基準日。")
    if age is None:
        return f"⚠️ 全市場分布的基準日 `{asof}` 無法解讀，建議重新掃描。"
    if age > DIST_FRESH_DAYS:
        return (f"⚠️ 趨勢分對照的是 **{asof}**（{age} 天前）那一天的全市場分布。"
                f"超過 {DIST_FRESH_DAYS} 天就不宜再當成「目前」的排名——"
                "請到 **🎯 智能選股** 重新掃描。")
    return f"對照 **{asof}** 的全市場分布（{age} 天前）。"


def backtest_method_note(hold_days: int = 60) -> str:
    """
    回測怎麼做的、哪裡不能盡信 —— 三頁共用，**全部由實證檔生成**。

    使用者問「真的有嚴格驗證過去時間點嗎？不能只抓一天」——答案是有
    （每週一個進場點、上百個時點），但同時必須講清楚三件事：
    重疊視窗、股票池怎麼挑、生存者偏誤。先前畫面上一句都沒有。
    """
    from services.evidence import method_meta
    m = method_meta()
    if not m.get("periods"):
        return ""
    lab = {20: "1個月", 40: "2個月", 60: "3個月"}.get(hold_days, f"{hold_days}日")
    rng = m.get("date_range") or ["—", "—"]
    u = m.get("universe") or {}
    cv = m.get("caveats") or {}
    every = m.get("every")
    lines = [
        f"**怎麼測的**：{rng[0]} ~ {rng[1]} 之間，每 {every} 個交易日換一次股，"
        f"共 **{m['periods']} 個不同的進場時點**；每次都用當天的資料重新選前 "
        f"{m.get('topn')} 名，持有{lab}後與**當日全池等權**的報酬相比。"
        "所以「剛好買在起漲」與「買在漲完」都會發生上百次，不是靠某一天的運氣。",
    ]
    if u:
        lines.append(
            f"**可投資範圍**：{u.get('selection', '')}"
            f"（候選 {u.get('pool')} 檔、每期取前 {u.get('per_period_cap')} 檔）。")
    if cv.get("t_stat"):
        lines.append(f"**t 值**：{cv['t_stat']}。")
    lines.append("**顯著性**：t 要超過模擬校準的門檻才算數（依期數、持有天數、換股間隔而定；"
                 "持有期重疊時 1.96 太寬鬆）。同時比好幾個策略時，挑出來最好的那個"
                 "還要再打折（多重檢定沒有校正）。")
    if cv.get("survivorship"):
        if m.get("survivorship_free"):
            lines.append(f"**樣本**：{cv['survivorship']}。")
        else:
            lines.append(f"⚠️ **生存者偏誤**：{cv['survivorship']}。")
    return "\n\n".join("・" + x for x in lines)


def limits_note(strategy_key: str = "trend", hold_days: int = 60) -> str:
    """
    持股頁「限制」那段 —— 期數、期間、樣本、贏同池比率與對 0050 的超額全部由策略對照檔生成。
    先前寫死「近 3 年、139 次、66%、有存活者偏誤」，實證檔換了之後就變成畫面在講另一份資料。
    ⚠️ 進場時點彼此的持有期重疊（每天進場、抱 3 個月），不能說成「重複 N 次」：
       獨立的樣本只有約 進場時點 × 換股間隔 ÷ 持有天數 段。
    """
    from services.evidence import method_meta, strategy_stats, load_strategy_comparison
    m = method_meta()
    if not m.get("periods"):
        return ""
    rng = m.get("date_range") or ["—", "—"]
    st = strategy_stats(strategy_key, hold_days)
    lab = {20: "1個月", 40: "2個月", 60: "3個月"}.get(hold_days, f"{hold_days}日")
    sample = ("樣本含期間內已下市的公司（證交所官方行情）" if m.get("survivorship_free")
              else "有存活者偏誤（已下市公司不在樣本內）")
    every = m.get("every") or 1
    blocks = int(m["periods"] * every / hold_days)
    out = (f"{m['periods']} 個進場時點（{rng[0]} ~ {rng[1]}；持有期彼此重疊，不重疊的{lab}只有約 "
           f"{blocks} 段）；{sample}。這是**一籃子 {m.get('topn')} 檔**的統計優勢，不是對單一檔股票的預測")
    if st.get("beat_rate") is not None:
        lose = 100 - float(st["beat_rate"])
        out += (f"——持有{lab}贏同池等權的期數比率 {float(st['beat_rate']):.0f}%，"
                f"代表每 100 次仍有約 {lose:.0f} 次落後")
    vs = ((load_strategy_comparison().get("strategies", {}).get(strategy_key) or {})
          .get(f"h{hold_days}") or {}).get("vs_0050") or {}
    if vs.get("excess") is not None:
        out += f"；對 0050 平均超額 {float(vs['excess']):+.2f}%"
    return out + "。"


def nonoverlap_note(strategy_key: str, hold_days: int = 60) -> str:
    """不重疊子樣本的 t 範圍 —— 重疊視窗的第二道佐證，由實證檔生成。"""
    from services.evidence import nonoverlap_stats
    n = nonoverlap_stats(strategy_key, hold_days)
    if not n:
        return ""
    return (f"完全不重疊的子樣本（{n.get('subsamples')} 組、每組約 {n.get('n')} 期）："
            f"t 中位 **{n.get('t_med'):+.2f}**，範圍 "
            f"{n.get('t_min'):+.2f} ~ {n.get('t_max'):+.2f}。")


def pe_addon_note(strategy_key: str, hold_days: int = 60) -> str:
    """
    加掛估值門檻對**這個策略**的實際影響 —— 一句話，由實證檔生成。

    這個條件與體質門檻不同：它**量得出來**（本益比在回測裡是 point-in-time 的），
    所以不能只寫「影響未知」就算了，要把量到的數字講出來。
    查無資料時明說沒量過，不要沉默。
    """
    from services.evidence import addon_pe_stats
    a = addon_pe_stats(strategy_key, hold_days)
    lab = {20: "1個月", 40: "2個月", 60: "3個月"}.get(hold_days, f"{hold_days}日")
    if not a:
        return ("這個條件**尚未在本策略上量過**，加了之後的表現是未知數。")
    d = a.get("delta_vs_base")
    if d is None:
        return "這個條件在本策略上**樣本不足**，量不出可靠的影響。"
    # `lowpe` 策略本身的篩選就是同一個條件，疊上去差值必然是 0——
    # 印「提高 0.00 個百分點」是畫面在講廢話，直接說清楚。
    if abs(d) < 0.005:
        return ("本策略的篩選條件**本來就是**「本益比低於同業」，"
                "再疊一次不會改變任何結果。")
    pv = a.get("paired_vs_base") or {}
    head = (f"這個條件**量得出來**：疊在本策略上，持有{lab}的超額報酬變成 "
            f"**{a['excess']:+.2f}%**（t={a.get('t', 0):+.2f}），")
    if pv.get("mean_diff") is not None:
        # 同一批日期逐期相減（配對檢定）；沒過校準門檻就不說「拖低／提高」
        md = pv["mean_diff"]
        if pv.get("significant"):
            body = (head + f"同一批日期比不加它{'拖低' if md < 0 else '提高'} "
                    f"**{abs(md):.2f} 個百分點**（配對 p={pv['p_value']:.2f}）")
        else:
            body = (head + f"同一批日期與不加它的差是 {md:+.2f} 個百分點，"
                    f"**與 0 無法區分**（配對 p={pv['p_value']:.2f}）")
        body += f"，平均選到 {a.get('avg_picks', 0):.1f} 檔。"
    else:
        arrow = "拖低" if d < 0 else "提高"
        body = (head + f"比不加它{arrow} **{abs(d):.2f} 個百分點**"
                f"（不同期數的平均相減，未經配對檢定），平均選到 {a.get('avg_picks', 0):.1f} 檔。")
    # ⚠️ 平均檔數太少時，那個「比較好」多半是雜訊，不能就這樣印出去。
    #    實測「漲停動能＋估值門檻」平均只選到 0.6 檔（大部分期別根本選不到），
    #    數字看起來最漂亮，其實是每期押 0~1 檔的結果。
    #    ⚠️ 期數一律從實證檔讀，不要寫死——check_consistency 檢查 1 會抓。
    from services.evidence import total_periods
    picks, per = a.get("avg_picks") or 0, a.get("periods") or 0
    tot = total_periods()
    if picks < 2 or (tot and per < tot * 0.45):
        body += (f"　⚠️ 但**樣本太薄**（{tot or '—'} 期裡只有 {per} 期選得到標的、"
                 f"平均 {picks:.1f} 檔），這個差異比較可能是雜訊而不是效果。")
    return body


def hold_longer_note() -> str:
    """「抱越久超額越大」的證據 —— 取最高分區間在各持有期的超額，由資料生成。"""
    from services.evidence import trend_bucket_rows
    parts = []
    for h in (20, 40, 60):
        rows = trend_bucket_rows(h)
        if rows:
            parts.append(f"{ {20:'1個月', 40:'2個月', 60:'3個月'}[h] } "
                         f"{rows[-1]['excess']:+.2f}%")
    if not parts:
        return "同一批高分股，持有越久超額越大。"
    return ("同一批高分股（分數最高的區間），持有越久超額越大："
            + "　→　".join(parts) + "。")


def cmp_periods():
    """策略對照回測的期數（畫面顯示期數時用，不要寫死）。"""
    from services.evidence import load_strategy_comparison
    return load_strategy_comparison().get("generated_periods")


def bucket_table(hold_days=60) -> str:
    """分數區間 → 後續表現的表格（由實證檔生成，畫面上不寫死任何數字）。"""
    from services.evidence import trend_bucket_rows, trend_monotonicity
    rows = trend_bucket_rows(hold_days)
    if not rows:
        return ""
    lab = {20: "1個月", 40: "2個月", 60: "3個月"}.get(hold_days, f"{hold_days}日")
    out = [f"| 趨勢分區間 | 持有{lab}超額 | t值 | 贏大盤比率 | 絕對報酬 |",
           "|---|---|---|---|---|"]
    for r in rows:
        star = " ⬅" if r["lo"] >= 90 else ""
        out.append(f"| {r['range']}{star} | {r['excess']:+.2f}% | {r['t']:+.2f} | "
                   f"{r['beat_rate']:.0f}% | {r['abs_return']:+.2f}% |")
    rho = trend_monotonicity(hold_days)
    if rho is not None:
        out.append("")
        out.append(f"單調性 Spearman **ρ = {rho:+.2f}** —— 分數與後續超額幾乎完全同向。")
    return "\n".join(out)


def trend_delta_badge(delta, prev_date=None) -> str:
    """
    趨勢分與上次快照的變化。

    刻意在「沒有前次資料」時回傳空字串而不是「0」——
    「查無資料」與「沒有變化」是兩件事，混在一起顯示會誤導。
    """
    if delta is None:
        return ""
    if abs(delta) < 1:
        return ("<div style='font-size:9px;color:#78909c;'>≈ 持平</div>")
    up = delta > 0
    color = "#f03e3e" if up else "#2f9e44"      # 台股習慣：紅漲綠跌
    arrow = "▲" if up else "▼"
    tip = f"對比 {prev_date}" if prev_date else ""
    return (f"<div title='{tip}' style='font-size:10px;color:{color};font-weight:700;'>"
            f"{arrow} {abs(delta):.0f}</div>")
