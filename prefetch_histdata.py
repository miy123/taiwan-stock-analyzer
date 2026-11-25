"""
預抓回測要用的歷史資券／估值，落地到 .histcache/。

一次抓好，之後所有回測都直接讀快取，不再打證交所 API——
這樣才不會像上次那樣被限流擋掉一半日期、還把「抓不到」誤判成「因子無效」。

用法：
    python3 prefetch_histdata.py --years 4          # 估值(每月) + 資券(每5交易日)
"""

import argparse
import sys
from datetime import date, timedelta

from services.histdata import (
    valuation_snapshot, margin_snapshot, cache_stats, cached_dates,
)


def month_ends(years):
    """每月一個起點：該月 3 號（避開月初休假）。那天沒有交易就往後找，見 `fetch_month_valuation`。"""
    out, today = [], date.today()
    d = date(today.year - int(years), today.month, 1)
    while d < today:
        out.append(d.strftime("%Y%m%d"))
        d = date(d.year + (d.month == 12), (d.month % 12) + 1, 3)
    return out


def fetch_month_valuation(first, max_days=7, fetch=None, have=None):
    """
    從 first（YYYYMMDD）起往後找第一個抓得到估值快照的交易日（同一個月、最多 max_days 天、跳過週末）。
    回傳 (日期, 快照)；都抓不到回 (None, None)。快取裡這段已經有一份就直接用，不再連網。

    ⚠️ 原本只抓 3 號：那天不是交易日（週末、假日、颱風）就整個月沒有估值快照，而且下次執行還是一樣。
       2022-09 ~ 2026-09 的 49 個月裡有 17 個月這樣缺掉，EPS 時間軸缺的本益比約有一半是它造成的
       （見 CLAUDE.md「🧾 EPS 時間軸修正」）。
       ⚠️ 不要把起點挪到財報期限的隔天：-KY 公司與金融業比一般期限晚公布，那時的快照裡還是舊的 EPS。
    """
    fetch = fetch or valuation_snapshot
    have = set(cached_dates("val") if have is None else have)
    d0 = date(int(first[:4]), int(first[4:6]), int(first[6:8]))
    days = [d0 + timedelta(days=k) for k in range(max_days)]
    days = [d.strftime("%Y%m%d") for d in days if d.month == d0.month and d.weekday() < 5]
    for ds in days:                      # 先看快取：這段已經有一份就不必再打 API
        if ds in have:
            snap = fetch(ds)
            if snap:
                return ds, snap
    for ds in days:
        snap = fetch(ds)
        if snap:
            return ds, snap
    return None, None


def business_days(years, every):
    out, today = [], date.today()
    d = today - timedelta(days=int(years * 365))
    while d < today:
        if d.weekday() < 5:
            out.append(d.strftime("%Y%m%d"))
        d += timedelta(days=every)
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--years", type=float, default=4.0)
    ap.add_argument("--every", type=int, default=7, help="資券每隔幾個日曆日抓一次")
    ap.add_argument("--skip-valuation", action="store_true")
    ap.add_argument("--skip-margin", action="store_true")
    args = ap.parse_args()

    if not args.skip_valuation:
        dates = month_ends(args.years)
        print(f"① 估值快照（每月，共 {len(dates)} 個月）—— 證交所限流嚴，需慢慢來")
        ok = 0
        for i, d in enumerate(dates):
            got, snap = fetch_month_valuation(d)
            if snap:
                ok += 1
            print(f"   {i+1}/{len(dates)} {d[:6]}: "
                  f"{'✅ ' + got + ' ' + str(len(snap)) + ' 檔' if snap else '— 這個月抓不到（無資料/被擋）'}",
                  flush=True)
        print(f"   估值成功 {ok}/{len(dates)}\n")

    if not args.skip_margin:
        dates = business_days(args.years, args.every)
        print(f"② 資券快照（共 {len(dates)} 個日期）")
        ok = 0
        for i, d in enumerate(dates):
            snap = margin_snapshot(d)
            if snap:
                ok += 1
            if i % 20 == 0 or snap:
                print(f"   {i+1}/{len(dates)} {d}: "
                      f"{'✅ ' + str(len(snap)) + ' 檔' if snap else '— 假日/無資料'}",
                      flush=True)
        print(f"   資券成功 {ok}/{len(dates)}\n")

    print("快取現況:", cache_stats())


if __name__ == "__main__":
    sys.exit(main())
