"""
選股策略的**單一定義表** —— 一個策略的所有面向都寫在同一筆資料裡。

為什麼要有這張表：
  策略邏輯原本散在 app.py 的 12 個地方（選項清單、說明文字、篩選/排序的 if-elif、
  初篩鍵、圖表指標、圖表顏色、實證對照、是否吃週期選單…）。新增一個策略要記得
  12 處都改，實際上已經出過兩次事：
    · 加 `bestproven` 時漏掉初篩對照表 → KeyError 整頁掛掉
    · 加多個策略後，「週期選單」對 7 個策略中的 6 個其實沒作用，UI 卻看不出來
  改成宣告式之後，漏填欄位會在載入時就被 validate() 抓到，而不是等使用者點到才炸。

每個策略必須提供：
  key / label / sort_desc / prelim_key / color
  evidence_model — 分盤勢說明用的「同家族舊模型」：backtest_results.json 裡的模型名稱，
                   只拿來查分盤勢平均（`evidence.regime_stats_for_model`）；None＝沒有對應的模型。
                   本策略自己的實證一律讀 strategy_comparison.json（`evidence.strategy_stats`）。
  metric(r)      — 卡片與長條圖顯示的主要數字
  filters        — [(說明, fn(r, ctx) -> (bool, 細節字串))]，**唯一的條件來源**：
                   select() 篩選、explain() 解釋、bar_note() 產生說明文字都讀它
  sort_key(r, ctx) — 排序鍵
選填：
  note           — bar_note 括號裡的補充說明

`select(results, ctx)` 的 ctx = {"buy_bar": float, "trend_bar": float}。
"""


def _long(r):
    """
    排序一律用**純技術**長線分（horizon_tech），不是混合分。

    ⚠️ 這兩個是不同數字（台積電：純技術 94 vs 混合 81）。回測與分數門檻分析
    用的是純技術分——基本面/目標價/新聞沒有歷史快照，無法納入回測。若改用
    混合分排序，等於把「未經驗證的 30% 目標價 + 45% 基本面」偷渡進一個
    宣稱有實證支持的策略裡，實證數字就不再適用。
    """
    ht = r.get("horizon_tech")
    if isinstance(ht, dict) and "long" in ht:
        return ht["long"]
    # 舊快取沒有 horizon_tech 時退回混合分（會有偏差，但不至於壞掉）
    return (r.get("horizon") or {}).get("long", {}).get("score", 0)


def _tiebreak(r):
    """破平手用的連續值：距季線幅度。缺值排最後，不要讓 None 參與比較。"""
    v = r.get("above_ma120")
    return v if v is not None else -999


# ── 篩選條件（單一來源）──────────────────────────────────────────────────────
# 每個條件寫成 (說明, 判斷函式)。select() 與 explain() **共用同一份**，
# 所以「為什麼沒選到」的解釋不可能與實際篩選結果不一致。
# 先前只有 select()，使用者看到自己持股沒出現在選股結果時完全無從得知原因
# （例：萬海長線分 94 很高，卻因量價轉弱被「長線+量能確認」濾掉）。

def _f_hot_sector(r, ctx):
    hot = ctx.get("hot_sectors") or set()
    ind = ctx.get("industry_of") or {}
    name = (ind.get(r.get("stock_id")) or {}).get("name")
    return name in hot, f"屬於動能前5強族群（本檔：{name or '未分類'}）"


# ── 超低本益比：相對同業，不是絕對倍數 ──────────────────────────────────────
# 門檻選項 —— **唯一定義**，策略與加掛門檻共用這一張表。
# 單位是「相對同業中位數的 %」，負值＝比同業便宜。
# 界線取自全市場實際分位（1525 檔可算相對值：p10=−49、p25=−28、p50=+2）。
PE_BANDS = [(-50, "低於同業 50% 以上"), (-30, "低於同業 30% 以上"),
            (-20, "低於同業 20% 以上"), (0, "低於同業")]

# `lowpe` 策略自己的門檻，取 PE_BANDS 裡的一段（≈比同業便宜的那四分之一）。
# 寫成從表裡取，才不會哪天調了選項卻忘了調策略。
PE_DISCOUNT_PCT = PE_BANDS[1][0]


def _f_pe_vs_peer(r, ctx):
    """
    本益比要**比同業便宜**，不是絕對數字低。

    ⚠️ 為什麼改：絕對 3–12 倍這條規則量的其實是「產業」不是「便宜」。
       實測它選出的 339 檔裡建材營造 41、金融保險 17、紡織 16——
       那些產業的本益比本來就低，等於每一期都在買同一批傳產，
       而真正「在自己產業裡被低估」的半導體/電子零組件一檔都選不到
       （那兩個產業的中位數是 28.8 / 28.5，再便宜也到不了 12 倍）。
       改成相對同業之後，同一天選出的 350 檔分散在各產業。
    """
    return _pe_below_peer(r, PE_DISCOUNT_PCT)


def _f_pe_floor(r, ctx):
    """絕對 <3 倍不算 —— 多半是業外一次性收益灌大 EPS 的假低估（價值陷阱）。"""
    pe = r.get("pe_ratio")
    ok = pe is not None and pe >= 3
    return ok, f"絕對本益比 ≥3 倍（本檔：{f'{pe:.1f}' if pe else '無'}）"


def _pe_below_peer(r, bar):
    """
    「本益比低於同業 N%」的**唯一判斷**——策略與加掛門檻共用，
    所以兩邊的定義與說明文字不可能不一致。

    ⚠️ 算不出相對同業時一律**不通過**，理由要講清楚是哪一種：
       虧損股沒有本益比、或同業檔數不足 `PEER_MIN_N`。
       這與 `_f_health_bar` 對「查無財報」的處理是同一個原則——
       缺資料不能當成合格放行。
    """
    rel = r.get("pe_rel_pct")
    if rel is None:
        pe = r.get("pe_ratio")
        why = ("本檔無本益比（虧損或無資料）" if not pe
               else "同業檔數不足，算不出同業中位數")
        return False, f"算不出相對同業——{why}"
    peer = (r.get("pe_peer") or {}).get("median")
    peer_txt = (f"（本檔 {r['pe_ratio']:.1f}　同業中位 {peer:.1f}）"
                if peer and r.get("pe_ratio") else "")
    return rel <= bar, \
        f"本益比相對同業 {rel:+.0f}% ≤ {bar:+.0f}%{peer_txt}"


def _f_pe_bar(r, ctx):
    """使用者加選的估值門檻。界線來自 ctx['pe_bar']（PE_BANDS 的其中一段）。"""
    return _pe_below_peer(r, ctx.get("pe_bar"))


def _f_is_limitup(r, ctx):
    return bool(r.get("is_limit_up")), "近期有連日漲停紀錄"


def _f_lowbase_45(r, ctx):
    v = (r.get("potential") or {}).get("low_base", 0)
    return v >= 45, f"低基期分 {v} ≥ 45（尚未過熱）"


def _f_pot_45(r, ctx):
    v = (r.get("potential") or {}).get("total", 0)
    return v >= 45, f"潛力分 {v} ≥ 45"


# ── 使用者加選的「體質門檻」──────────────────────────────────────────────────
# 這是**加掛在任一策略上**的額外條件，不是一個新策略。為什麼不做成策略：
#
#   `strategy_comparison.py` 回測時每一列的基本面都無法還原——財報沒有
#   point-in-time 快照（納入會造成前視偏誤），所以任何以基本面為條件的策略
#   都**量不出成績**。做成策略只會讓實證面板印出看起來很權威的假數字。
#
# 做成加掛條件，責任就清楚了：排序仍由有回測背書的訊號負責，
# 體質門檻是使用者自己疊上去的風險偏好，畫面必須講明它沒有實證支持。
#
# ⚠️ 用的是 **fund_score（基本面分）**，不是綜合評分。綜合評分有 35% 是技術分
#    （與趨勢結構分重複計算同一件事）、15% 新聞、15% 分析師目標價，
#    拿它當「體質」名實不符——使用者要的是「直接從營收之類的基本面看」。

def _f_health_bar(r, ctx):
    bar = ctx.get("health_bar")
    v = r.get("fund_score", 0)
    # 沒有真的財報時一律不通過。`calculate_fundamental_score` 缺項就不加減分，
    # 於是查無資料的股票會停在中性 50——「查無資料」跟「體質中等」分數長得一樣。
    # 不擋掉的話，門檻 ≤50 會把整批沒資料的當成合格放行。
    #
    # ⚠️ 理由字串不要再寫「粗掃算不出體質」：2026-09-15 改用批次財報之後
    #    全市場約 99% 都算得出來，走到這裡代表**官方批次財報查無這一檔**。
    if not r.get("has_financials"):
        return False, "官方批次財報查無這一檔，算不出體質"
    return v >= bar, f"基本面分 {v} ≥ 體質門檻 {bar:.0f}"


def filters_for(sdef, ctx):
    """
    該策略實際要套用的條件 = 策略自己的 filters（+ 使用者加選的體質門檻）。

    `select()` 與 `explain()` **共用這一份**，所以「為什麼沒選到」的解釋
    不可能與實際結果不一致——這是本專案的既有規矩，加掛條件也要遵守。
    """
    fs = list(sdef["filters"])
    if ctx.get("health_bar"):
        fs.append(("基本面達體質門檻", _f_health_bar))
    # ⚠️ 一定要用 `is not None`：0 是合法門檻（「低於同業」＝ rel ≤ 0%），
    #    寫成 `if ctx.get("pe_bar"):` 會讓那一檔選項靜靜失效。
    if ctx.get("pe_bar") is not None:
        fs.append(("本益比低於同業", _f_pe_bar))
    return fs


def prepare_ctx(results, ctx):
    """族群排名等「需要全體才能算」的資訊，先算好放進 ctx 供各條件使用。"""
    ctx = dict(ctx)
    if "hot_sectors" not in ctx:
        try:
            # industry_map()：研究腳本凍結了產業分類時用快照版本，App 照舊即時抓
            from services.sector import analyse_sectors, industry_map
            secs = analyse_sectors(results, min_members=3)
            ctx["hot_sectors"] = {s["name"] for s in secs[:5]}
            ctx["industry_of"] = industry_map()
        except Exception:
            ctx["hot_sectors"], ctx["industry_of"] = set(), {}
    return ctx


def bar_note(sdef, ctx=None) -> str:
    """
    「門檻：…」說明文字 —— **由 filters 的標籤生成**，不是另外手寫一份。

    ⚠️ 手寫版本已經出過錯：`contrarian` 的 bar_note 寫「低基期且潛力分達標，
    **或**體質不弱且風報比 ≥1.5」，但它的 filters 只有低基期與潛力分兩條，
    那個「或…」的分支在整併時就被刪了，說明卻留著。本專案的規矩是
    「篩選條件即說明」（select 與 explain 共用同一份），bar_note 也該進來。

    `note` 是可選的補充說明（例如買進線的意義、為什麼排除某個區間）。
    """
    labels = "，且".join(label for label, _ in filters_for(sdef, ctx or {}))
    extra = sdef.get("note")
    return f"門檻：{labels}" + (f"（{extra}）" if extra else "")


def select(sdef, results, ctx):
    """套用該策略的所有條件並排序。"""
    ctx = prepare_ctx(results, ctx)
    view = [r for r in results
            if all(f(r, ctx)[0] for _, f in filters_for(sdef, ctx))]
    view.sort(key=lambda r: sdef["sort_key"](r, ctx), reverse=sdef.get("desc", True))
    return view


def explain(sdef, r, results, ctx):
    """這一檔為何入選／未入選——與 select() 用同一份條件，不會不一致。"""
    ctx = prepare_ctx(results, ctx)
    out = []
    for label, f in filters_for(sdef, ctx):
        ok, detail = f(r, ctx)
        out.append({"ok": ok, "label": label, "detail": detail})
    return out


from services.scoring import BUY_BAR


def _trend(r):
    """
    連續趨勢結構分（0~100 百分位）—— **全站排序的主訊號**。

    實證一律讀實證檔（strategy_comparison.json、trend_score_thresholds.json），不要把數字寫在這裡。
    ⚠️ 這裡原本寫「139 期回測、+60日超額 +7.18%(t=5.52、勝率66%)」，是修正前的舊算法；
       官方快照（2005 起、每天進場）重跑後 3 個月 +2.78%、t 2.34，未達顯著（見 CLAUDE.md）。

    舊列（快取或舊版掃描）沒有 trend_score 時退回離散長線分——會偏差但不至於壞掉。
    """
    v = r.get("trend_score")
    return v if v is not None else _long(r)


def _f_trend_bar(r, ctx):
    bar = ctx.get("trend_bar", BUY_BAR)
    return _trend(r) >= bar, f"趨勢結構分 {_trend(r):.0f} ≥ 買進線 {bar:.0f}"


# ⚠️ **`prelim_key` 必須和 `sort_key` 量的是同一件事。**
# 它決定「哪些股票會被補齊新聞與目標價」（每檔約 5 秒，只做前數十名），
# 挑錯就等於畫面上排最前面的那幾檔反而沒有被深度分析。
#
# 這裡曾經三個策略都指向 `prelim_bestproven`，而那個值來自
# `generate_timeframe_recommendations()` 的 long 分——掃描時目標價為 None、
# 權重重新正規化之後，它實際上是 **64% 基本面分 + 29% 純技術長線分**，
# 趨勢結構分佔 0%。實測：純技術 94／基本面 30 得 50 分，
# 純技術 50／基本面 80 卻得 69 分，排序幾乎是反過來的。
# 這三個策略的 `sort_key` 都是 `_trend`，所以初篩鍵一律用 `trend_score`。
STRATEGIES = [
    {
        "key": "trend", "label": "📈 趨勢結構分（主力）",
        # 措辭刻意避開「贏過全市場 N%」這個句型——`check_consistency.py` 就是靠它
        # 從畫面文字挖出各頁的趨勢分來比對，說明文字裡再出現一次會混進去。
        "note": (f"分數就是百分位，{BUY_BAR:.0f} 分代表趨勢強度"
                 f"排在全市場前 {100 - BUY_BAR:.0f}%"),
        "sort_desc": "**連續趨勢結構分**（距季線／均線排列／季線斜率的橫斷面百分位）",
        "prelim_key": "trend_score", "color": "#66bb6a",
        # 趨勢結構分沒有對應的 backtest_research 模型（T1 在因子研究裡，沒有分盤勢表）
        "evidence_model": None,
        "metric": _trend,
        "filters": [("趨勢結構分達買進線", _f_trend_bar)],
        "sort_key": lambda r, c: _trend(r),
    },
    {
        "key": "sectorhot", "label": "🏭 強勢族群＋趨勢分",
        "sort_desc": "**趨勢結構分**（限動能前5強族群）",
        "prelim_key": "trend_score", "color": "#26a69a",
        "evidence_model": "強勢族群+長線分",
        "metric": _trend,
        "filters": [("屬於前5強族群", _f_hot_sector),
                    ("趨勢結構分達買進線", _f_trend_bar)],
        "sort_key": lambda r, c: _trend(r),
    },
    {
        "key": "lowpe", "label": "💎 相對同業便宜",
        "note": ("比的是**同業中位數**，不是絕對倍數——絕對規則量到的其實是"
                 "「哪些產業本來就便宜」。排除 <3 倍者：多半是業外一次性收益"
                 "灌大 EPS 的假低估"),
        "sort_desc": "**本益比相對同業的折價幅度**（折價最多的排前面）",
        "prelim_key": "prelim_lowpe", "color": "#ffd54f",
        "evidence_model": None,
        "metric": lambda r: r.get("pe_rel_pct") or 0,
        "filters": [(f"本益比比同業低 {abs(PE_DISCOUNT_PCT):.0f}% 以上", _f_pe_vs_peer),
                    ("絕對本益比 ≥3 倍", _f_pe_floor)],
        "sort_key": lambda r, c: -(r.get("pe_rel_pct") if r.get("pe_rel_pct")
                                   is not None else 9999),
    },
    {
        "key": "limitup", "label": "🔥 漲停動能",
        "sort_desc": "**連續漲停天數 → 趨勢結構分**",
        # 初篩鍵決定「哪些股票會被補齊新聞/財報」。用 total_score 與漲停毫無關係，
        # 改用趨勢分初篩鍵，至少讓被深度分析的是趨勢也不差的漲停股。
        "prelim_key": "trend_score", "color": None,
        "evidence_model": None,
        "metric": _trend,
        "filters": [("近期連日漲停", _f_is_limitup)],
        "sort_key": lambda r, c: (r.get("max_streak", 0), _trend(r)),
    },
    {
        "key": "contrarian", "label": "🌱 逆勢潛伏（低基期）",
        # 「題材」（buzz）2026-09-16 已移出潛力分的計分（見 potential.WEIGHTS），
        # 排序說明不可以再寫它——這一行是選股頁「排序依據：」直接印出去的字。
        "sort_desc": "**潛力分**（低基期 40% × 前瞻 30% × 上漲空間 30%）",
        "prelim_key": "prelim_sleeper", "color": "#7986cb",
        "evidence_model": "潛力潛伏",
        "metric": lambda r: (r.get("potential") or {}).get("total", 0),
        "filters": [("低基期 ≥45", _f_lowbase_45), ("潛力分 ≥45", _f_pot_45)],
        "sort_key": lambda r, c: ((r.get("potential") or {}).get("total", 0),
                                  _tiebreak(r)),
    },
]

# `bar_note` 已改為由 filters 生成（見 bar_note()），`uses_horizon` 在策略
# 整併為 5 個之後全為 False、選單也移除了，兩個欄位都不再是必填。
# `caption` 與 `evidence_run`（第 8 步刪除）：沒有任何地方讀，內容卻還寫著「1個月最強」「同次回測不如純趨勢分」
# 這類過時的結論與已刪除的 run（factor_3y）。選單說明由 `ui.strategy_caption()` 從實證檔生成。
_REQUIRED = ("key", "label", "sort_desc", "prelim_key",
             "color", "evidence_model",
             "metric", "filters", "sort_key")


def validate():
    """啟動時就檢查每個策略欄位齊全 —— 漏填要在這裡爆，而不是使用者點到才爆。"""
    seen = set()
    for s in STRATEGIES:
        missing = [f for f in _REQUIRED if f not in s]
        if missing:
            raise ValueError(f"策略 {s.get('key', '?')} 缺少欄位: {missing}")
        if s["key"] in seen:
            raise ValueError(f"策略 key 重複: {s['key']}")
        seen.add(s["key"])
    return True


validate()

BY_KEY = {s["key"]: s for s in STRATEGIES}
BY_LABEL = {s["label"]: s for s in STRATEGIES}
LABELS = [s["label"] for s in STRATEGIES]


def get(key_or_label):
    return BY_KEY.get(key_or_label) or BY_LABEL.get(key_or_label)
