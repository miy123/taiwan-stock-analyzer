"""
證交所官方逐日行情與公司行動 —— 含已下市公司，用來修掉生存者偏誤。

Yahoo 只有今天仍掛牌的公司：2005~2015 年官方成交金額前 400 名裡，每年有 9%~18%
不在價格快照裡（多半是後來下市的），而且 2005~2007 年有不少股票的成交量大了 1000 倍。
這裡改向證交所逐日要「每日收盤行情」（MI_INDEX，所有上市證券的原始開高低收、成交股數、
成交金額），再用證交所自己算的參考價做還原：

  除權息（TWT49U，2004 起）     減除股利參考價 ÷ 除權息前收盤價
  減資（TWTAUU，2011 起）       恢復買賣參考價 ÷ 停止買賣前收盤價
  變更面額（TWTB8U）            恢復買賣參考價 ÷ 停止買賣前收盤價
  ETF 分割（TWTCAU）            恢復買賣參考價 ÷ 停止買賣前收盤價（例如 0050 在 2025 年 1 拆 4）

⚠️ 現金增資的「除權」不還原 —— 報酬是「不參與現金增資」的持有人實際拿到的：
   除權息表的「除權息參考價」把現金增資的認購權也算進去，但證交所的開盤競價基準不跟著調
   （開盤基準一律等於「減除股利參考價」），而是把當天的漲跌幅放寬成
   〔理論參考價 × (1 − 限制), 前收盤 × (1 + 限制)〕，讓市場決定認購權值多少：
   6225 在 2026-08-18 理論參考價 30.04，實際開在 44.4 的漲停 48.80；1805 在 2012-12-13
   理論參考價 13.50、開 14.0（跌停 12.60 ＝ 13.50 × 0.93）。不認購的人，認購權的價值是真的損失，
   所以用「減除股利參考價」還原（只扣現金股利與股票股利，沒有跳動單位的捨入誤差）。
   減資同時現金增資時，減資表的「除權參考價」同理不用（開盤競價基準＝恢復買賣參考價）。

證交所在這些日子的漲跌欄標 X（不比價），沒辦法從行情本身反推參考價，所以一定要另外抓。
2011 年以前的減資證交所網站上查不到，只能從「開盤價超出漲跌幅限制」的跳動找出來再估
（見 `find_jumps`）。下市日期取自證交所的終止上市公司清單（2001 年起每一家）。

原始回應存在 .twsecache/（不進版控，可隨時中斷、重跑續抓）。月份與公司行動的檔案記著抓取時間：
期間還沒結束就抓的（例如月中抓的當月交易日曆）每次重跑都會再抓，抓取日 − 1 ≥ 期間最後一天才算完整
（`is_stale`、`incomplete_for`）—— 否則月中抓過一次的月份會永遠缺後半個月，日曆有洞卻看不出來：
  month/YYYYMM.json          市場成交資訊（FMTQIK）：交易日曆與加權指數收盤
  daily/YYYY/YYYYMMDD.json.gz 每日收盤行情的個股表，欄位與字串原樣保存
  twt49u/YYYYMM.json         除權除息計算結果表（每月一份，避免單次回應有筆數上限）
  twtauu/YYYY.json           減資恢復買賣參考價格
  twtb8u/YYYY.json           變更面額恢復買賣參考價格
  twtcau/YYYY.json           ETF 分割（反分割）恢復買賣參考價格
  delisted.json              終止上市公司清單（每次重抓）
  industry/YYYYMMDD.json     那一天各產業別（01~38）的成分股 —— 替已下市的公司補產業別
                             （⚠️ 證交所拿**現行**分類回答舊日期：早年就下市的公司查不到，
                             建快照時改用代號前兩碼，見 price_snapshot.CODE_PREFIX_INDUSTRY）
"""

import datetime as dt
import fcntl
import gzip
import json
import math
import os
import random
import re
import time
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parent.parent
CACHE = ROOT / ".twsecache"

FIRST_DAY = dt.date(2004, 2, 11)       # 每日收盤行情最早能查的日子（「查詢日期小於93年2月11日」）
TWTAUU_FIRST_YEAR = 2011               # 減資表最早能查到民國 100 年
TWTB8U_FIRST_YEAR = 2011               # 變更面額 2014 年才開放，從 2011 查起只是保險
TWTCAU_FIRST_YEAR = 2011               # ETF 分割

_BASE = "https://www.twse.com.tw/rwd/zh"
URLS = {
    "daily": _BASE + "/afterTrading/MI_INDEX?date={d}&type=ALLBUT0999&response=json",
    "month": _BASE + "/afterTrading/FMTQIK?date={d}&response=json",
    "twt49u": _BASE + "/exRight/TWT49U?startDate={a}&endDate={b}&response=json",
    "twtauu": _BASE + "/reducation/TWTAUU?startDate={a}&endDate={b}&response=json",
    "twtb8u": _BASE + "/change/TWTB8U?startDate={a}&endDate={b}&response=json",
    "twtcau": _BASE + "/split/TWTCAU?startDate={a}&endDate={b}&response=json",
    "delisted": "https://www.twse.com.tw/company/suspendListingCsvAndHtml?lang=zh&type=html",
    "industry": _BASE + "/afterTrading/MI_INDEX?date={d}&type={t}&response=json",
}
# 證交所的產業別代碼（MI_INDEX 的 type）。13（電子工業）是舊分類，2007-07 起拆成 24~31，
# 之後仍是它們的總類；07（化學生技醫療）同年拆成 21、22。
INDUSTRY_TYPES = tuple(f"{i:02d}" for i in range(1, 39))
OLD_INDUSTRY_NAMES = {"07": "化學生技醫療", "13": "電子工業", "19": "綜合", "34": "電子商務"}
PARENT_TYPES = ("07", "13")            # 證交所把 21~22、24~31 的成員同時列在這兩個總類底下
NO_DATA = "很抱歉，沒有符合條件的資料!"
STOCK_TABLE_FIRST_FIELD = "證券代號"


# ── 路徑 ────────────────────────────────────────────────────────────────────
def month_path(ym, cache=CACHE):
    return Path(cache) / "month" / f"{ym}.json"


def daily_path(day, cache=CACHE):
    return Path(cache) / "daily" / f"{day:%Y}" / f"{day:%Y%m%d}.json.gz"


def action_path(kind, key, cache=CACHE):
    return Path(cache) / kind / f"{key}.json"


def _write_atomic(path, payload, compress=False):
    """先寫暫存檔再改名：中途被砍掉也不會留下半個檔案。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name("." + path.name + ".tmp")
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    with open(tmp, "wb") as fh:
        fh.write(gzip.compress(data, mtime=0) if compress else data)
    os.replace(tmp, path)


def read_json(path):
    path = Path(path)
    raw = path.read_bytes()
    if path.suffix == ".gz":
        raw = gzip.decompress(raw)
    return json.loads(raw.decode("utf-8"))


def _now():
    return dt.datetime.now().isoformat(timespec="seconds")


# ── 交易日曆 ────────────────────────────────────────────────────────────────
def months(start, end):
    """start~end 之間每個月的 'YYYYMM'。"""
    out, y, m = [], start.year, start.month
    while (y, m) <= (end.year, end.month):
        out.append(f"{y}{m:02d}")
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    return out


def roc_date(s):
    """' 93/02/02'、'93年01月13日'、'100/01/25' → date。"""
    s = s.strip().replace("年", "/").replace("月", "/").replace("日", "")
    y, m, d = (int(x) for x in s.split("/"))
    return dt.date(y + 1911, m, d)


def trading_days(start, end, cache=CACHE):
    """
    FMTQIK 列出的交易日（含補行上班的週六），只讀快取。
    回傳 (days, missing_months)：月份檔還沒抓到的，呼叫端要知道日曆不完整。
    """
    days, missing = [], []
    for ym in months(start, end):
        p = month_path(ym, cache)
        if not p.exists():
            missing.append(ym)
            continue
        for row in read_json(p).get("data") or []:
            d = roc_date(row[0])
            if start <= d <= end:
                days.append(d)
    return sorted(set(days)), missing


# ── 下載 ────────────────────────────────────────────────────────────────────
class Fetcher:
    """
    一次只發一個請求，兩次之間至少隔 pause + 0~jitter 秒（從上一次回應結束起算）。
    證交所限流時回 HTML 或斷線，就依 backoff 等更久再試；全部失敗回 None，由呼叫端記下、下次重跑再補。
    """

    def __init__(self, pause=3.5, jitter=1.0, backoff=(30, 60, 120, 300, 600, 900), log=print):
        self.pause, self.jitter, self.backoff, self.log = pause, jitter, tuple(backoff), log
        self.session = requests.Session()
        self.session.headers.update({"User-Agent": "Mozilla/5.0"})
        self._last = 0.0
        self.n_requests = 0

    def _wait(self):
        delay = self._last + self.pause + random.uniform(0, self.jitter) - time.monotonic()
        if delay > 0:
            time.sleep(delay)

    def get_json(self, url):
        for attempt in range(len(self.backoff) + 1):
            self._wait()
            err = None
            try:
                r = self.session.get(url, timeout=60)
                if r.status_code == 200:
                    j = r.json()
                    if isinstance(j, dict):
                        return j
                    err = "回應不是 JSON 物件"
                else:
                    err = f"HTTP {r.status_code}"
            except ValueError:
                err = "回應不是 JSON（可能被限流）"
            except requests.RequestException as e:
                err = type(e).__name__
            finally:
                self._last = time.monotonic()
                self.n_requests += 1
            if attempt < len(self.backoff):
                self.log(f"  ⚠️ {err}；{self.backoff[attempt]} 秒後重試　{url}")
                time.sleep(self.backoff[attempt])
            else:
                self.log(f"  ❌ {err}；放棄（下次重跑再補）　{url}")
        return None


def stock_table(j):
    """每日收盤行情裡的個股表（第一欄是「證券代號」的那張）。"""
    for t in j.get("tables") or []:
        f = t.get("fields") or []
        if f and f[0] == STOCK_TABLE_FIRST_FIELD:
            return t
    return None


def _period_end(key):
    """檔名 YYYYMM → 當月最後一天；YYYY → 12-31。"""
    if len(key) == 6:
        y, m = int(key[:4]), int(key[4:])
        return dt.date(y + (m == 12), m % 12 + 1, 1) - dt.timedelta(days=1)
    return dt.date(int(key), 12, 31)


def trusted_through(path):
    """
    這個月份／公司行動檔可以信到哪一天：抓取日的前一天（抓取當天的資料可能還沒更新完）。
    沒有 fetched_at（舊格式）或讀不出來就回 None（當作不可信）。
    """
    try:
        ts = read_json(path).get("fetched_at")
        return dt.date.fromisoformat(ts[:10]) - dt.timedelta(days=1) if ts else None
    except Exception:
        return None


def is_stale(path, key):
    """期間還沒結束就抓的檔案（或沒有抓取時間的）：之後會多出資料，要重抓。"""
    path = Path(path)
    if not path.exists():
        return True
    t = trusted_through(path)
    return t is None or t < _period_end(key)


def fetch_month(fetcher, ym, cache=CACHE, refresh=False):
    p = month_path(ym, cache)
    if p.exists() and not refresh and not is_stale(p, ym):
        return "cached"
    j = fetcher.get_json(URLS["month"].format(d=ym + "01"))
    if j is None:
        return "failed"
    if j.get("stat") != "OK":
        fetcher.log(f"  ⚠️ {ym} 市場成交資訊：{j.get('stat')}")
        return "nodata"
    _write_atomic(p, {"ym": ym, "stat": j["stat"], "fields": j.get("fields"),
                      "data": j.get("data"), "fetched_at": _now()})
    return "ok"


def fetch_day(fetcher, day, cache=CACHE):
    p = daily_path(day, cache)
    if p.exists():
        return "cached"
    if day >= dt.date.today():
        fetcher.log(f"  ⚠️ {day} 還沒收盤（或是未來），今天不抓")
        return "nodata"
    j = fetcher.get_json(URLS["daily"].format(d=f"{day:%Y%m%d}"))
    if j is None:
        return "failed"
    t = stock_table(j)
    if j.get("stat") != "OK" or t is None:
        # 日曆說有交易、行情卻沒有：不落地，下次重跑再試，建置時會列為缺日
        fetcher.log(f"  ⚠️ {day} 交易日卻查無個股行情：{j.get('stat')}")
        return "nodata"
    _write_atomic(p, {"date": day.isoformat(), "stat": j["stat"], "title": t.get("title"),
                      "fields": t["fields"], "data": t.get("data") or [], "notes": t.get("notes"),
                      "fetched_at": _now()}, compress=True)
    return "ok"


def fetch_action(fetcher, kind, key, start, end, cache=CACHE, refresh=False):
    """公司行動表：key 是檔名（YYYY 或 YYYYMM），start/end 是查詢區間。"""
    p = action_path(kind, key, cache)
    if p.exists() and not refresh and not is_stale(p, key):
        return "cached"
    j = fetcher.get_json(URLS[kind].format(a=f"{start:%Y%m%d}", b=f"{end:%Y%m%d}"))
    if j is None:
        return "failed"
    stat = j.get("stat")
    if stat != "OK" and stat != NO_DATA:
        fetcher.log(f"  ⚠️ {kind} {key}：{stat}")
        return "nodata"
    _write_atomic(p, {"kind": kind, "start": start.isoformat(), "end": end.isoformat(),
                      "stat": stat, "fields": j.get("fields"), "data": j.get("data") or [],
                      "fetched_at": _now()})
    return "ok"


def action_plan(start, end):
    """(kind, key, 區間起, 區間迄)：除權息每月一份，減資與變更面額每年一份。"""
    plan = []
    for ym in months(start, end):
        y, m = int(ym[:4]), int(ym[4:])
        first = dt.date(y, m, 1)
        last = (dt.date(y + (m == 12), m % 12 + 1, 1) - dt.timedelta(days=1))
        plan.append(("twt49u", ym, first, last))
    for kind, y0 in (("twtauu", TWTAUU_FIRST_YEAR), ("twtb8u", TWTB8U_FIRST_YEAR),
                     ("twtcau", TWTCAU_FIRST_YEAR)):
        for y in range(max(y0, start.year), end.year + 1):
            plan.append((kind, str(y), dt.date(y, 1, 1), dt.date(y, 12, 31)))
    return plan


def incomplete_for(asof, cache=CACHE):
    """
    建快照前的檢查：截止日 asof 以前的每個月份檔與公司行動檔，都要「可信到 min(期間最後一天, asof)」。
    回傳 [(kind/key, 可信到哪天)]，空清單＝都完整。月中抓過一次、之後沒再抓的月份就會列在這裡。
    """
    bad = []
    for ym in months(FIRST_DAY, asof):
        need = min(_period_end(ym), asof)
        t = trusted_through(month_path(ym, cache)) if month_path(ym, cache).exists() else None
        if t is None or t < need:
            bad.append((f"month/{ym}", t.isoformat() if t else None))
    for kind, key, a, b in action_plan(FIRST_DAY, asof):
        need = min(b, asof)
        p = action_path(kind, key, cache)
        t = trusted_through(p) if p.exists() else None
        if t is None or t < need:
            bad.append((f"{kind}/{key}", t.isoformat() if t else None))
    return bad


def delisted_path(cache=CACHE):
    return Path(cache) / "delisted.json"


def fetch_delisted(fetcher, cache=CACHE):
    """終止上市公司清單（HTML 表格）→ [{date, name, code}]。清單只會變長，每次都重抓。"""
    fetcher._wait()
    try:
        r = fetcher.session.get(URLS["delisted"], timeout=60)
        r.raise_for_status()
        html = r.content.decode("utf-8", "replace")
    except requests.RequestException as e:
        fetcher.log(f"  ⚠️ 終止上市清單抓不到：{type(e).__name__}")
        return "failed"
    finally:
        fetcher._last = time.monotonic()
        fetcher.n_requests += 1
    rows = []
    for tr in re.findall(r"<tr[^>]*>(.*?)</tr>", html, flags=re.S):
        cells = [re.sub(r"<[^>]+>", "", c).strip()
                 for c in re.findall(r"<t[dh][^>]*>(.*?)</t[dh]>", tr, flags=re.S)]
        if len(cells) == 3 and re.match(r"\d", cells[0]):
            rows.append({"date": roc_date(cells[0]).isoformat(), "name": cells[1], "code": cells[2]})
    if len(rows) < 200:            # 2001 年起已有 265 家；太少代表頁面改版或只回了一部分
        fetcher.log(f"  ⚠️ 終止上市清單只解析出 {len(rows)} 筆，不覆蓋舊檔")
        return "nodata"
    _write_atomic(delisted_path(cache), {"rows": rows, "fetched_at": _now()})
    return "ok"


def industry_path(day, cache=CACHE):
    return Path(cache) / "industry" / f"{day:%Y%m%d}.json"


def industry_dates(start, end, cache=CACHE):
    """抽樣日：資料第一天，以及每年 7 月的第一個交易日（只讀交易日曆快取）。"""
    days, _ = trading_days(start, end, cache)
    out = [days[0]] if days else []
    for y in range(start.year, end.year + 1):
        d = next((d for d in days if d >= dt.date(y, 7, 1)), None)
        if d and d not in out:
            out.append(d)
    return out


def fetch_industry_day(fetcher, day, cache=CACHE):
    """那一天每個產業別的成分股 → {type: [代號]}（沒有那個產業別的回空清單）。"""
    p = industry_path(day, cache)
    if p.exists():
        return "cached"
    types = {}
    for t in INDUSTRY_TYPES:
        j = fetcher.get_json(URLS["industry"].format(d=f"{day:%Y%m%d}", t=t))
        if j is None:
            return "failed"                  # 整天重來，不留半套
        tab = stock_table(j)
        types[t] = [str(r[0]).strip() for r in (tab.get("data") or [])] if tab else []
    _write_atomic(p, {"date": day.isoformat(), "types": types, "fetched_at": _now()})
    return "ok"


def industry_history(cache=CACHE, names=None, before=None):
    """
    已下市公司用：每個代號**最後一次**出現時的產業別 → {代號: {'code', 'name'}}
    （與 sector.get_industry_map 同格式）。同一天同時在總類（13 電子工業、07 化學生技醫療）與
    細分類（24~31、21~22）的，取細分類。
    names：{產業別代碼: 名稱}，沒給的用 OLD_INDUSTRY_NAMES，再沒有就用代碼。
    before：只看這一天以前的抽樣（代號被重新使用時，舊公司要用它下市以前的分類）。
    """
    names = {**OLD_INDUSTRY_NAMES, **(names or {})}
    out = {}
    for p in sorted((Path(cache) / "industry").glob("*.json")):
        if before is not None and dt.date(int(p.stem[:4]), int(p.stem[4:6]), int(p.stem[6:8])) >= before:
            continue
        types = read_json(p).get("types") or {}
        seen = {}
        for t, codes in types.items():
            for c in codes:
                if c not in seen or seen[c] in PARENT_TYPES:
                    seen[c] = t
        for c, t in seen.items():
            out[c] = {"code": t, "name": names.get(t, t)}
    return out


class Busy(RuntimeError):
    pass


def lock(cache=CACHE):
    """同一個快取只准一個下載程式在跑。回傳要一直握著的檔案物件。"""
    Path(cache).mkdir(parents=True, exist_ok=True)
    fh = open(Path(cache) / ".lock", "w")
    try:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        fh.close()
        raise Busy(f"已經有另一個下載程式在用 {cache}")
    return fh


def fetch_all(start, end, cache=CACHE, fetcher=None, log=print):
    """
    依序：交易日曆 → 公司行動 → 逐日行情 → 下市清單 → 產業別抽樣。抓過的跳過；
    期間還沒結束就抓的月份與年份檔（`is_stale`）每次重抓。回傳各階段的結果計數與失敗清單。
    """
    fetcher = fetcher or Fetcher(log=log)
    report = {"month": {}, "action": {}, "daily": {}, "industry": {}, "failed": []}

    def tally(stage, status, item):
        report[stage][status] = report[stage].get(status, 0) + 1
        if status in ("failed", "nodata"):
            report["failed"].append((stage, item, status))

    for ym in months(start, end):
        tally("month", fetch_month(fetcher, ym, cache), ym)
    days, missing = trading_days(start, end, cache)
    log(f"交易日曆：{len(days)} 個交易日（{start} ~ {end}）" +
        (f"；⚠️ 缺 {len(missing)} 個月份：{missing[:6]}" if missing else ""))

    plan = action_plan(start, end)
    for i, (kind, key, a, b) in enumerate(plan, 1):
        tally("action", fetch_action(fetcher, kind, key, a, b, cache), f"{kind}/{key}")
        if i % 50 == 0:
            log(f"公司行動 {i}/{len(plan)}")

    tally("action", fetch_delisted(fetcher, cache), "delisted")

    todo = [d for d in days if not daily_path(d, cache).exists()]
    log(f"逐日行情：{len(days) - len(todo)} 天已在快取，要抓 {len(todo)} 天")
    t0 = time.monotonic()
    for i, d in enumerate(todo, 1):
        tally("daily", fetch_day(fetcher, d, cache), d.isoformat())
        if i % 25 == 0 or i == len(todo):
            rate = (time.monotonic() - t0) / i
            log(f"{d}　{i}/{len(todo)}　每天約 {rate:.1f} 秒　預估還要 {rate * (len(todo) - i) / 3600:.1f} 小時")

    sample = industry_dates(start, end, cache)
    todo = [d for d in sample if not industry_path(d, cache).exists()]
    if todo:
        log(f"產業別：{len(todo)} 個抽樣日 × {len(INDUSTRY_TYPES)} 個產業別")
    for d in todo:
        tally("industry", fetch_industry_day(fetcher, d, cache), d.isoformat())
        log(f"產業別 {d} 完成")
    report["n_requests"] = fetcher.n_requests
    return report


def status(start, end, cache=CACHE):
    """快取完整度：月份、公司行動、逐日行情各缺多少。"""
    ms = months(start, end)
    have_m = [ym for ym in ms if month_path(ym, cache).exists()]
    days, missing = trading_days(start, end, cache)
    have_d = [d for d in days if daily_path(d, cache).exists()]
    plan = action_plan(start, end)
    have_a = [(k, key) for k, key, _, _ in plan if action_path(k, key, cache).exists()]
    sample = industry_dates(start, end, cache)
    have_i = [d for d in sample if industry_path(d, cache).exists()]
    return {"months": (len(have_m), len(ms)), "days": (len(have_d), len(days)),
            "actions": (len(have_a), len(plan)), "industry": (len(have_i), len(sample)),
            "delisted": delisted_path(cache).exists(), "calendar_incomplete": missing,
            "incomplete_for_end": incomplete_for(end, cache),
            "first_missing_day": next((d.isoformat() for d in days
                                       if not daily_path(d, cache).exists()), None)}


# ════════════════════════════════════════════════════════════════════════
# 解析（只讀快取）
# ════════════════════════════════════════════════════════════════════════

# 與 universe.get_listed_snapshot 同一個規則：4 位數字、不以 0 開頭（含 91xx 存託憑證）
STOCK_CODE = re.compile(r"[1-9]\d{3}")
_DAILY_COLS = {"證券代號": "code", "證券名稱": "name", "成交股數": "volume", "成交筆數": "trades",
               "成交金額": "value", "開盤價": "open", "最高價": "high", "最低價": "low",
               "收盤價": "close", "漲跌(+/-)": "sign", "漲跌價差": "change", "本益比": "pe",
               "最後揭示買價": "bid", "最後揭示賣價": "ask"}
_NUMERIC = ("volume", "trades", "value", "open", "high", "low", "close", "change", "pe", "bid", "ask")


def _num(s):
    """'1,234.50' → 1234.5；'--'、空字串 → nan。"""
    s = str(s).replace(",", "").strip()
    if not s or s.startswith("--"):
        return float("nan")
    try:
        return float(s)
    except ValueError:
        return float("nan")


def day_frame(rec, code_re=STOCK_CODE):
    """
    一天的個股表 → DataFrame[code, name, open, high, low, close, volume, value, trades, sign, change, pe, bid, ask]。
    價格沒有成交是 nan；成交量、筆數、金額沒有就是 0；bid／ask 是最後揭示買價／賣價（沒有掛單就是 nan）。
    欄位不齊直接報錯，不默默少欄。
    """
    import pandas as pd
    fields = rec.get("fields") or []
    idx = {_DAILY_COLS[f]: i for i, f in enumerate(fields) if f in _DAILY_COLS}
    missing = set(_DAILY_COLS.values()) - set(idx)
    if missing:
        raise ValueError(f"{rec.get('date')} 的欄位少了 {sorted(missing)}：{fields}")
    cols = ["code", "name", "open", "high", "low", "close", "volume", "value", "trades",
            "sign", "change", "pe", "bid", "ask"]
    data = rec.get("data") or []
    if not data:
        return pd.DataFrame(columns=cols)
    t = pd.DataFrame(data, dtype=str)
    code = t[idx["code"]].str.strip()
    keep = code.str.fullmatch(code_re.pattern) if code_re is not None else pd.Series(True, index=t.index)
    t, code = t[keep.fillna(False).to_numpy()], code[keep.fillna(False).to_numpy()]
    out = pd.DataFrame({"code": code.to_numpy(), "name": t[idx["name"]].str.strip().to_numpy()})
    for k in _NUMERIC:
        out[k] = pd.to_numeric(t[idx[k]].str.replace(",", "", regex=False).str.strip(),
                               errors="coerce").to_numpy()
    # 漲跌欄是一小段 HTML（'<p style= color:red>+</p>'）；X 是不比價（除權息、減資恢復買賣…）
    out["sign"] = t[idx["sign"]].str.replace(r"<[^>]+>", "", regex=True).str.strip().to_numpy()
    for k in ("volume", "value", "trades"):
        out[k] = out[k].fillna(0.0)
    return out[cols]


def parse_day(rec, code_re=STOCK_CODE):
    """`day_frame` 的 list-of-dict 版（測試與單日檢查用）。"""
    return day_frame(rec, code_re).to_dict("records")


def load_quotes(start, end, cache=CACHE, code_re=STOCK_CODE, log=None):
    """
    start~end 每個交易日的官方行情（長表，原樣：沒有成交的那天價格是 nan）。
    回傳 (DataFrame[date, code, name, open, high, low, close, volume, value, trades, sign, change, pe, bid, ask],
          快取裡還沒有的交易日)。代號、名稱、漲跌符號存成 category 省記憶體。
    """
    import pandas as pd
    days, missing_months = trading_days(start, end, cache)
    if missing_months:
        raise FileNotFoundError(f"交易日曆缺 {len(missing_months)} 個月（{missing_months[:5]}…），"
                                f"先跑 fetch_twse_history.py")
    frames, absent = [], []
    for i, d in enumerate(days, 1):
        p = daily_path(d, cache)
        if not p.exists():
            absent.append(d)
            continue
        f = day_frame(read_json(p), code_re)
        f.insert(0, "date", pd.Timestamp(d))
        frames.append(f)
        if log and i % 500 == 0:
            log(f"  解析 {d}（{i}/{len(days)}）")
    if not frames:
        return pd.DataFrame(columns=["date", "code", "name", "open", "high", "low", "close", "volume",
                                     "value", "trades", "sign", "change", "pe", "bid", "ask"]), absent
    df = pd.concat(frames, ignore_index=True)
    for k in ("code", "name", "sign"):
        df[k] = df[k].astype("category")
    return df, absent


# ── 公司行動 ────────────────────────────────────────────────────────────────
# 每種表：(日期欄, 代號欄, 前收盤欄, 參考價欄（依序取第一個有值的）, 理論參考價欄（含現金增資）, 說明欄)
_ACTION_COLS = {
    "twt49u": ("資料日期", "股票代號", "除權息前收盤價", ("減除股利參考價", "除權息參考價"), "除權息參考價",
               "權/息"),
    "twtauu": ("恢復買賣日期", "股票代號", "停止買賣前收盤價格", ("恢復買賣參考價",), "除權參考價", "減資原因"),
    "twtb8u": ("恢復買賣日期", "股票代號", "停止買賣前收盤價格", ("恢復買賣參考價",), None, None),
    "twtcau": ("恢復買賣日期", "ETF代號", "停止買賣前收盤價格", ("恢復買賣參考價",), None, "分割(反分割)"),
}


def load_actions(cache=CACHE, kinds=tuple(_ACTION_COLS)):
    """
    證交所公布的公司行動 → DataFrame[code, date, kind, pre_close, ref, factor, factor_theory, note]。
    factor ＝ 參考價 ÷ 前收盤：事件日之前的價格乘上它，報酬才會連續（股利、減資退還的股款都算進報酬）。
    除權息用「減除股利參考價」（現金增資不還原，見模組說明）。factor_theory 是含現金增資的理論參考價
    ÷ 前收盤（沒有就等於 factor）—— 只拿來放寬找跳動時的漲跌幅框，不拿來還原。
    同一份資料重複列的只留一筆。減資表會先列出已公告、還沒停止買賣的案子（價格全是 '-'）：
    這種列不進表，放在回傳值的 `.attrs["skipped"]`（建快照時截止日以前有這種列就不建）。
    """
    import pandas as pd
    out, skipped = [], []
    for kind in kinds:
        dcol, ccol, pcol, rcols, tcol, ncol = _ACTION_COLS[kind]
        for p in sorted((Path(cache) / kind).glob("*.json")):
            j = read_json(p)
            fields = j.get("fields") or []
            if not j.get("data"):
                continue
            need = [c for c in (dcol, ccol, pcol) if c not in fields]
            if need or not any(c in fields for c in rcols):
                raise ValueError(f"{p} 缺欄位 {need or rcols}：{fields}")
            for r in j["data"]:
                rec = dict(zip(fields, r))
                pre = _num(rec[pcol])
                ref = next((v for v in (_num(rec.get(c, "--")) for c in rcols) if v == v and v > 0),
                           float("nan"))
                theory = _num(rec.get(tcol, "--")) if tcol else float("nan")
                if not (pre == pre and pre > 0 and ref == ref and ref > 0):
                    skipped.append({"code": str(rec[ccol]).strip(), "date": pd.Timestamp(roc_date(rec[dcol])),
                                    "kind": kind, "file": p.name})
                    continue
                out.append({"code": str(rec[ccol]).strip(), "date": pd.Timestamp(roc_date(rec[dcol])),
                            "kind": kind, "pre_close": pre, "ref": ref,
                            "ref_theory": theory if theory == theory and theory > 0 else ref,
                            "note": str(rec.get(ncol, "")).strip() if ncol else ""})
    df = pd.DataFrame(out, columns=["code", "date", "kind", "pre_close", "ref", "ref_theory", "note"])
    df = df.drop_duplicates(subset=["code", "date", "kind", "pre_close", "ref"]).reset_index(drop=True)
    df["factor"] = df["ref"] / df["pre_close"]
    df["factor_theory"] = df["ref_theory"] / df["pre_close"]
    df.attrs["skipped"] = pd.DataFrame(skipped, columns=["code", "date", "kind", "file"])
    return df


def pending_actions(actions):
    """`load_actions` 跳過的佔位列（已公告、還沒有價格的減資）。"""
    import pandas as pd
    return actions.attrs.get("skipped", pd.DataFrame(columns=["code", "date", "kind", "file"]))


# ════════════════════════════════════════════════════════════════════════
# 還原權值
# ════════════════════════════════════════════════════════════════════════

# 漲跌幅限制：2015-06-01 起由 7% 放寬為 10%。開盤價離參考價超過限制（加上跳動單位的捨入誤差），
# 中間就一定有沒被記到的公司行動。
# ⚠️ 參考價不一定是上一次成交的收盤：行情表上有列、但當天沒有成交時，證交所用最後揭示的買賣價
#    調整隔天的參考價，所以連續跌停（或漲停）沒人買的冷門股，參考價每天還會再移動一個漲跌幅
#    （實例：2348 在 2011-03-07 收 5.92，之後兩天沒有一般盤成交，03-10 開 5.13 ＝ 5.92 × 0.93²）。
#    停止買賣的日子整列不在行情表上，參考價不動（減資、變更面額都是這樣停的）。
LIMIT_WIDEN_DATE = "2015-06-01"
JUMP_TOL = 0.005
# 新上市的前 5 個交易日不設漲跌幅限制，不拿來找跳動
NEW_LISTING_FREE_DAYS = 5


def _limit(date):
    import pandas as pd
    return 0.07 if date < pd.Timestamp(LIMIT_WIDEN_DATE) else 0.10


def _tick(price):
    """
    升降單位（取 2005-03-01 前後兩套規則裡較大的那個，拿來當「差不到一檔」的容許誤差）：
    舊制 <5:0.01、<15:0.05、<50:0.1、<150:0.5、<1000:1；新制 <10:0.01、<50:0.05、<100:0.1、<500:0.5、<1000:1；
    1000 以上都是 5。
    """
    old = 0.01 if price < 5 else 0.05 if price < 15 else 0.1 if price < 50 else 0.5 if price < 150 \
        else 1.0 if price < 1000 else 5.0
    new = 0.01 if price < 10 else 0.05 if price < 50 else 0.1 if price < 100 else 0.5 if price < 500 \
        else 1.0 if price < 1000 else 5.0
    return max(old, new)


def combine_actions(actions):
    """
    同一檔、同一天、多張表的事件合成一筆（因子相乘）。2004~2026 的資料裡沒有這種重疊；
    同一張表同一天出現兩筆**不同**數字就報錯 —— 那多半是更正，乘兩次會讓還原價錯一整段。
    回傳 DataFrame[code, date, factor, kinds, pre_close, ref]。
    """
    import pandas as pd
    if actions["factor"].isna().any():
        raise ValueError(f"有公司行動沒有因子（價格還是 '-' 的佔位列？）：{actions[actions['factor'].isna()].head()}")
    clash = actions.groupby(["code", "date", "kind"]).size()
    if (clash > 1).any():
        raise ValueError(f"同一檔同一天同一張表有兩筆不同的公司行動：{list(clash[clash > 1].index[:5])}")
    if "factor_theory" not in actions:
        actions = actions.assign(factor_theory=actions["factor"])
    rows = []
    for (code, date), g in actions.groupby(["code", "date"], sort=True):
        rows.append((code, date, float(g["factor"].prod()), float(g["factor_theory"].prod()),
                     "+".join(sorted(g["kind"])), float(g["pre_close"].iloc[0]), float(g["ref"].iloc[-1])))
    return pd.DataFrame(rows, columns=["code", "date", "factor", "factor_theory", "kinds", "pre_close", "ref"])


def adjust(quotes, actions, calendar, first_day=FIRST_DAY, until=None):
    """
    官方原始行情＋公司行動 → 每檔一張日線。

    · 每檔從第一個**有一般盤成交**的交易日（`close` 有值）到 until[代號]（含；沒給就到最後一個有成交的
      交易日）。建快照時，已下市的給終止上市日的前一天、其餘給資料截止日 —— 下市前的停止買賣期間、
      截止日當時仍在停牌的，都是量為 0 的平盤 K 棒，回測引擎看得出那幾天不能交易。
      成交量大於 0 但沒有收盤價的日子只有零股或鉅額交易，當作沒有成交。
    · 沒有成交的日子（含停止買賣期間）補一根平盤 K 棒：還原價沿用前一天、量為 0 ——
      和 Yahoo 的停牌表示法相同，回測引擎就認得出那天不能交易。原始價則是還原價 ÷ 當天的累積因子，
      所以除權息、減資之後還沒成交的日子顯示的是參考價。
    · 公司行動：證交所的參考價 ÷ 前收盤（`combine_actions`）。表上沒有的事件（2011 年以前的減資、
      颱風停市那幾天的除權息…）從價格本身找：
        - 漲跌欄是 +／−／平盤：證交所是拿當天的參考價算漲跌，參考價＝收盤 − 漲跌價差，是精確的。
          兩次成交之間沒有「有列但沒成交」的日子、而這個參考價和「前收盤 × 已知因子」差超過一檔，
          就是漏掉的事件，因子＝參考價 ÷（前收盤 × 已知因子）。
        - 漲跌欄是 X（不比價）：沒有參考價可用。開盤價超出漲跌幅框，就估那天的參考價：
          · 一價到底（開＝高＝低）而且只剩單邊掛單，就是鎖在漲停或跌停：參考價 ＝ 漲停價 ÷ (1 + 限制)
            （只剩買單）或 跌停價 ÷ (1 − 限制)（只剩賣單），誤差不到一檔；
          · 否則以開盤價為準，夾進「最高價 ÷ (1 + 限制) ~ 最低價 ÷ (1 − 限制)」這個參考價一定落在裡面的區間。
          拿 2011 年以後有官方參考價的減資驗證（數字見 CLAUDE.md）。框的寬度：兩次成交之間每一個「有列但沒成交、
          還有掛單」的日子，參考價可以再移動一個漲跌幅（見 LIMIT_WIDEN_DATE 上方的說明；沒有任何掛單的日子
          參考價動不了）；現金增資除權那天下限放寬到理論參考價。
          另外，前一天有正常成交、今天就標 X、中間沒有停牌或沒成交的日子、表上又沒有事件：
          證交所說參考價不是昨收，那就一定漏了一個事件，開盤在框裡也照估（22 年只有 2004-08-26 颱風那 3 筆）。
    · adj_close ＝ 收盤 × 事件日在它之後的所有因子的乘積（最後一天＝原始價，與 Yahoo 相同）。

    回傳 (long, applied, jumps)：
      long     DataFrame[code, date, open, high, low, close, adj_close, volume, value, pe]
      applied  實際套用的事件（含估計的，kinds="estimated"）
      jumps    估計的那些跳動的細節（前收盤、開盤、超出幅度）
    """
    import numpy as np
    import pandas as pd
    cal = pd.DatetimeIndex(sorted(pd.to_datetime(calendar)))
    acts = combine_actions(actions) if len(actions) else actions.assign(kinds=[], factor_theory=[])
    by_code = {c: g.sort_values("date") for c, g in acts.groupby("code")} if len(acts) else {}
    first_day = pd.Timestamp(first_day)
    parts, applied, jumps = [], [], []
    until = {str(k): pd.Timestamp(v) for k, v in (until or {}).items()}
    for code, g in quotes.groupby("code", sort=True, observed=True):
        code = str(code)
        g = g.sort_values("date").drop_duplicates("date", keep="last")
        traded_rows = g[g["close"].notna()]
        if traded_rows.empty:
            continue
        first, last = traded_rows["date"].iloc[0], traded_rows["date"].iloc[-1]
        last = max(last, until.get(code, last))
        days = cal[(cal >= first) & (cal <= last)]
        gg = g.set_index("date").reindex(days)
        close = gg["close"].to_numpy(dtype=float)
        opn = gg["open"].to_numpy(dtype=float)
        high = gg["high"].to_numpy(dtype=float)
        low = gg["low"].to_numpy(dtype=float)
        traded = ~np.isnan(close)
        quoted = gg["volume"].notna().to_numpy()      # 行情表上有這一列（停止買賣的日子整列不在）
        sign = gg["sign"].astype(object).to_numpy()
        chg = gg["change"].to_numpy(dtype=float)
        bid = gg["bid"].to_numpy(dtype=float) if "bid" in gg.columns else np.full(len(days), np.nan)
        ask = gg["ask"].to_numpy(dtype=float) if "ask" in gg.columns else np.full(len(days), np.nan)
        has_bid, has_ask = ~np.isnan(bid), ~np.isnan(ask)
        booked = quoted & (has_bid | has_ask)        # 有掛單的日子，參考價才會跟著最後揭示價移動
        ev = by_code.get(code)
        ev = ev[(ev["date"] > first) & (ev["date"] <= last)] if ev is not None else None
        ev_dates = list(ev["date"]) if ev is not None else []
        ev_f = list(ev["factor"]) if ev is not None else []
        ev_ft = list(ev["factor_theory"]) if ev is not None else []
        ev_kind = list(ev["kinds"]) if ev is not None else []

        # 已知事件的累積 log 因子：cum[i] ＝ 日期 ≤ days[i] 的事件
        def cum_at(dates, factors):
            out = np.zeros(len(days))
            for d, f in zip(dates, factors):
                out[days.searchsorted(d)] += math.log(f)
            return np.cumsum(out)

        cum = cum_at(ev_dates, ev_f)
        cum_t = cum_at(ev_dates, ev_ft)
        tpos = np.flatnonzero(traded)
        is_new = first > first_day
        for k in range(1, len(tpos)):
            a, b = tpos[k - 1], tpos[k]
            if is_new and k < NEW_LISTING_FREE_DAYS:
                continue
            known = math.exp(cum[b] - cum[a])
            base = close[a] * known
            lim = _limit(days[b])
            # 有列但沒成交、還有掛單的日子，參考價每天可以再移動一個漲跌幅；沒有掛單或停止買賣的日子不動
            drift = int(booked[a + 1:b].sum())
            o = opn[b] if opn[b] == opn[b] and opn[b] > 0 else close[b]
            s_ = sign[b]
            info = {"code": code, "prev_date": days[a], "date": days[b], "prev_close": close[a],
                    "open": o, "close": close[b], "known_factor": known, "limit": lim, "sign": s_,
                    "halt_days": int(b - a - 1), "quoted_days": drift}
            if s_ in ("+", "-", "") and chg[b] == chg[b]:
                # 證交所拿當天的參考價算漲跌：參考價＝收盤 − 漲跌價差（精確）
                ref_b = close[b] - (chg[b] if s_ == "+" else -chg[b] if s_ == "-" else 0.0)
                if drift or ref_b <= 0 or abs(ref_b - base) <= _tick(base) * 1.0001:
                    continue
                f_est, how = ref_b / base, "exchange_reference"
            else:
                theory = math.exp(cum_t[b] - cum_t[a]) / known   # 現金增資除權：下限放寬到理論參考價
                hi = max(1.0, theory) * (1 + lim) ** (drift + 1) * (1 + JUMP_TOL)
                lo = min(1.0, theory) * (1 - lim) ** (drift + 1) * (1 - JUMP_TOL)
                # 前一天有成交、今天就 X、中間沒有任何日子、表上又沒有事件：參考價不是昨收，一定漏了事件
                unexplained = (s_ == "X" and b - a == 1
                               and not any(days[a] < d <= days[b] for d in ev_dates))
                if lo <= o / base <= hi and not unexplained:
                    continue
                one_price = high[b] == low[b] == o
                if one_price and has_bid[b] and not has_ask[b]:
                    ref_est, how = high[b] / (1 + lim), "locked_limit_up"      # 鎖漲停：只剩買單
                elif one_price and has_ask[b] and not has_bid[b]:
                    ref_est, how = low[b] / (1 - lim), "locked_limit_down"     # 鎖跌停：只剩賣單
                else:
                    # 參考價一定在〔最高價 ÷ (1 + 限制), 最低價 ÷ (1 − 限制)〕裡面；以開盤價為準夾進去
                    ref_lo, ref_hi = high[b] / (1 + lim), low[b] / (1 - lim)
                    ref_est = min(max(o, ref_lo), ref_hi) if ref_lo <= ref_hi else o
                    how = "open_clamped"
                f_est = ref_est / base
            jumps.append({**info, "gap": f_est, "method": how})
            ev_dates.append(days[b])
            ev_f.append(f_est)
            ev_ft.append(f_est)
            ev_kind.append("estimated")
        cum = cum_at(ev_dates, ev_f)
        logF = cum[-1] - cum          # 事件日在 days[i] 之後的因子乘積（log）
        adj = close * np.exp(logF)
        adj = pd.Series(adj).ffill().to_numpy()
        raw = np.where(traded, close, adj / np.exp(logF))
        part = pd.DataFrame({
            "code": code, "date": days,
            "open": np.where(traded, opn, raw), "high": np.where(traded, gg["high"].to_numpy(dtype=float), raw),
            "low": np.where(traded, gg["low"].to_numpy(dtype=float), raw), "close": raw, "adj_close": adj,
            "volume": np.where(traded, gg["volume"].fillna(0).to_numpy(dtype=float), 0.0),
            "value": np.where(traded, gg["value"].fillna(0).to_numpy(dtype=float), 0.0),
            "pe": np.where(traded, gg["pe"].to_numpy(dtype=float), np.nan)})
        parts.append(part)
        for d, f, kd in zip(ev_dates, ev_f, ev_kind):
            applied.append({"code": code, "date": d, "factor": f, "kinds": kd})
    long = pd.concat(parts, ignore_index=True) if parts else pd.DataFrame()
    return long, pd.DataFrame(applied), pd.DataFrame(jumps)
