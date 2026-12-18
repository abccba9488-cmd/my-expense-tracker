"""Backfill daily prices for the 5-digit ETFs added on 2026-12-17.

backfill.py --prices skips any date that already has rows, so it can't fill
newly added codes. This walks the trading dates already in daily_prices
(taken from 0050), re-fetches TWSE MI_INDEX + TPEX quotes for each, and
writes only rows of 5-digit codes that are missing OR have change IS NULL
(INSERT OR REPLACE). The latter are rows the separate "Soaring Stocks"
project (scripts/step43_update_prices.py, yfinance) inserts into this DB for
any code without history: they are dividend-ADJUSTED closes (00878
2026-04-20: 22.32 vs the real 24.51) with no change, so they get replaced.
No crawler_logs are written. Resumable: dates already complete are skipped.

    python backfill_etf_prices.py [--from 2025-01-01]
"""
import argparse
import logging
import sys
from datetime import date

from sqlalchemy import text

from crawler import _crawl_twse_prices, _crawl_tpex_prices, _jitter
from database import SessionLocal, DailyPrice, Stock

logging.basicConfig(level=logging.WARNING)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--from', dest='start', default='2025-01-01')
    args = ap.parse_args()

    db = SessionLocal()
    try:
        targets = {c for (c,) in db.query(Stock.code).filter(Stock.industry == 'ETF').all() if len(c) == 5}
        markets = dict(db.query(Stock.code, Stock.market).filter(Stock.code.in_(targets)).all())
        dates = [d for (d,) in db.execute(text(
            "SELECT date FROM daily_prices WHERE stock_code='0050' AND date >= :s ORDER BY date"),
            {'s': args.start})]
    finally:
        db.close()
    if not targets:
        sys.exit('no 5-digit ETFs in stocks — run crawl_stock_list first')
    print(f'{len(targets)} ETFs, {len(dates)} trading dates from {args.start}', flush=True)

    total = 0
    for i, ds in enumerate(dates, 1):
        d = date.fromisoformat(str(ds)[:10])
        db = SessionLocal()
        try:
            have = {c for (c,) in db.execute(text(
                "SELECT stock_code FROM daily_prices WHERE date = :d AND length(stock_code) = 5"
                " AND change IS NOT NULL"), {'d': str(ds)[:10]})}
            need_twse = any(markets.get(c) == 'TWSE' for c in targets - have)
            need_tpex = any(markets.get(c) == 'TPEX' for c in targets - have)
            if not (need_twse or need_tpex):
                continue
            date_str = d.strftime('%Y%m%d')
            recs = []
            if need_twse:
                recs += _crawl_twse_prices(date_str, d)
                _jitter(0.8)
            if need_tpex:
                recs += _crawl_tpex_prices(date_str, d)
                _jitter(0.8)
            recs = [r for r in recs if r['stock_code'] in targets and r['stock_code'] not in have]
            if recs:
                db.execute(DailyPrice.__table__.insert().prefix_with('OR REPLACE'), recs)
                db.commit()
            total += len(recs)
            if i % 20 == 0 or i == len(dates):
                print(f'{i}/{len(dates)} {d} +{len(recs)} (total {total})', flush=True)
        finally:
            db.close()
    print(f'done: {total} rows', flush=True)


if __name__ == '__main__':
    main()
