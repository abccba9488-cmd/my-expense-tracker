"""Fill monthly_revenue gaps for stocks missing a given month (2026-12-16).

Found while building checklist.py: 2025/05 had 100 rows, 2025/10 500 and
2026/01 1800 (normal ~1970). backfill.py skips any month with >100 rows and
crawl_monthly_revenue() re-crawls every stock AND writes a 'monthly_revenue'
success log, which would make tonight's _monthly_revenue_watchdog think
today's crawl already ran. This script only queries the missing stocks and
writes no crawler_logs.

Inserted rows: start_price NULL (it means "close on first crawl" and is only
used for the latest month — today's price would be wrong for a past month),
turnaround_signal 0. Also fills the next month's revenue_mom where it was NULL
because this month was missing.

Usage:  python backfill_revenue_gaps.py 2025-05 2025-10 2026-01
"""
import logging
import sys
from datetime import datetime
from zoneinfo import ZoneInfo

from sqlalchemy import text

import crawler
from database import SessionLocal, MonthlyRevenue

logging.basicConfig(level=logging.INFO, format='%(asctime)s %(message)s')
logger = logging.getLogger('revenue_gaps')
_TZ = ZoneInfo('Asia/Taipei')


def _mom(cur, prev):
    return round((cur - prev) / prev * 100, 2) if cur is not None and prev else None


def fill(year, month):
    db = SessionLocal()
    try:
        missing = [c for (c,) in db.execute(text('''
            SELECT code FROM stocks WHERE code NOT IN
              (SELECT stock_code FROM monthly_revenue WHERE year=:y AND month=:m)
        '''), {'y': year, 'm': month})]
        logger.info('%d/%02d: %d stocks missing', year, month, len(missing))
        pm, py = (month - 1, year) if month > 1 else (12, year - 1)
        nm, ny = (month + 1, year) if month < 12 else (1, year + 1)
        added = none = 0
        for i, code in enumerate(missing, 1):
            try:
                rev, yoy = crawler._mops_revenue_one(code, year - 1911, month)
            except Exception as e:
                logger.warning('%s: %s', code, e)
                rev = None
            if rev is None:
                none += 1
            else:
                prev = db.query(MonthlyRevenue).filter_by(stock_code=code, year=py, month=pm).first()
                db.add(MonthlyRevenue(stock_code=code, year=year, month=month, revenue=rev,
                                      revenue_yoy=yoy, revenue_mom=_mom(rev, prev.revenue if prev else None),
                                      start_price=None, turnaround_signal=0,
                                      updated_at=datetime.now(_TZ)))
                nxt = db.query(MonthlyRevenue).filter_by(stock_code=code, year=ny, month=nm).first()
                if nxt and nxt.revenue_mom is None:
                    nxt.revenue_mom = _mom(nxt.revenue, rev)
                added += 1
            if i % 50 == 0:
                db.commit()
                logger.info('%d/%02d: %d/%d checked, %d added', year, month, i, len(missing), added)
            crawler._jitter(0.25)
        db.commit()
        logger.info('%d/%02d done: %d added, %d with no MOPS data', year, month, added, none)
    finally:
        db.close()


if __name__ == '__main__':
    for arg in sys.argv[1:]:
        y, m = (int(x) for x in arg.split('-'))
        fill(y, m)
