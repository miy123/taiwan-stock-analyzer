"""
下載證交所官方逐日收盤行情與公司行動到 .twsecache/（說明見 services/twse_history.py）。

    python3 fetch_twse_history.py                    # 2004-02-11 抓到昨天；抓過的跳過，可隨時中斷、重跑續抓
    python3 fetch_twse_history.py --end 2026-10-21
    python3 fetch_twse_history.py --status           # 只看快取完整度，不連網

全部約 7,100 次請求（行情 5,700、公司行動 330、交易日曆 270、產業別抽樣 900）。
每次間隔 3.5~4.5 秒（證交所會擋太密的請求），約 8~9 小時。
被擋時會等 30 秒 ~ 15 分鐘再試；仍失敗的項目留到下次重跑。
月份與公司行動檔案在期間結束前抓的（例如月中抓當月），每次重跑都會再抓一次，
抓取日的前一天到了期間最後一天才算完整 —— 建快照時截止日以前有「只可信到一半」的檔案就不建。
"""

import argparse
import datetime as dt
import sys

from services import twse_history as th


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--start", default=th.FIRST_DAY.isoformat())
    ap.add_argument("--end", default=(dt.date.today() - dt.timedelta(days=1)).isoformat(),
                    help="最後一天（預設昨天：當天的行情收盤後才完整）")
    ap.add_argument("--pause", type=float, default=3.5, help="兩次請求之間至少幾秒")
    ap.add_argument("--status", action="store_true", help="只看快取完整度")
    args = ap.parse_args()
    start = max(dt.date.fromisoformat(args.start), th.FIRST_DAY)
    end = dt.date.fromisoformat(args.end)

    if args.status:
        s = th.status(start, end)
        print(f"月份 {s['months'][0]}/{s['months'][1]}　公司行動 {s['actions'][0]}/{s['actions'][1]}　"
              f"逐日行情 {s['days'][0]}/{s['days'][1]}　產業別抽樣日 {s['industry'][0]}/{s['industry'][1]}　"
              f"下市清單 {'有' if s['delisted'] else '沒有'}" +
              (f"　第一個缺的交易日 {s['first_missing_day']}" if s["first_missing_day"] else ""))
        if s["calendar_incomplete"]:
            print(f"⚠️ 交易日曆缺 {len(s['calendar_incomplete'])} 個月，逐日行情的分母還不完整")
        if s["incomplete_for_end"]:
            inc = s["incomplete_for_end"]
            print(f"⚠️ {len(inc)} 個月份／公司行動檔只可信到一半（期間還沒結束就抓的；重跑會再抓）："
                  f"{inc[:6]}" + (" …" if len(inc) > 6 else ""))
        return 0

    try:
        held = th.lock()
    except th.Busy as e:
        print(f"❌ {e}")
        return 1
    with held:
        rep = th.fetch_all(start, end, fetcher=th.Fetcher(pause=args.pause, log=lambda m: print(m, flush=True)),
                           log=lambda m: print(m, flush=True))
    print(f"\n完成：{rep['n_requests']} 次請求　月份 {rep['month']}　公司行動 {rep['action']}　"
          f"逐日 {rep['daily']}　產業別 {rep['industry']}")
    if rep["failed"]:
        print(f"⚠️ {len(rep['failed'])} 項沒抓到（重跑會再試）：{rep['failed'][:10]}")
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
