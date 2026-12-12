"""Free official-source replacements for four FinMind datasets (TWSE / TPEX /
TDCC public endpoints, no token needed). Written 2026-12-12 after the FinMind
subscription lapsed: FinMind's bulk mode (no data_id) needs a paid plan, and
the free per-stock mode is far too slow for the whole market.

Each function writes to the SAME table the FinMind version did, with the same
units, so experts.py and the frontend need no changes:

  crawl_institutional  -> institutional_trades   (TWSE T86 + TPEX insti/dailyTrade, shares)
  crawl_margin         -> margin_trades          (TWSE MI_MARGN + TPEX margin/balance, lots)
  crawl_valuation      -> daily_prices.per/pbr/dividend_yield (TWSE BWIBBU_d + TPEX peQryDate)
  crawl_holding        -> holding_concentration  (TDCC OpenData 1-5, latest week ONLY)

All requests go through crawler._get() (UA rotation / retry), per project rule.
The FinMind versions in crawler.py are kept untouched for a future switch-back.
"""
import logging
from datetime import datetime, timedelta

from sqlalchemy import text

import crawler
from crawler import _get, _jitter, _log
from database import SessionLocal, InstitutionalTrade, MarginTrade, HoldingConcentration

logger = logging.getLogger(__name__)

_TWSE = 'https://www.twse.com.tw/rwd/zh'
_TPEX = 'https://www.tpex.org.tw/www/zh-tw'


def _num(v):
    """'1,234' -> 1234.0; '', '-', '--', 'N/A' -> None."""
    if v is None:
        return None
    s = str(v).strip().replace(',', '')
    if s in ('', '-', '--', '---', 'N/A'):
        return None
    try:
        return float(s)
    except ValueError:
        return None


def _int(v):
    n = _num(v)
    return int(n) if n is not None else None


def _tables(resp):
    """Normalize TWSE/TPEX JSON into a list of {'title','fields','data'}.
    Non-trading days come back with stat != OK or empty data -> []."""
    try:
        d = resp.json()
    except ValueError:
        logger.warning('Non-JSON response from %s (HTTP %s, %d bytes)',
                       resp.url, resp.status_code, len(resp.content))
        return []
    if str(d.get('stat', '')).upper() != 'OK':
        return []
    if d.get('tables'):
        return [t for t in d['tables'] if t.get('data')]
    if d.get('data'):
        return [{'title': d.get('title'), 'fields': d.get('fields'), 'data': d['data']}]
    return []


def _twse(path, date_str, extra=''):
    return _tables(_get(f'{_TWSE}/{path}?date={date_str}{extra}&response=json'))


def _tpex(path, date_str, extra=''):
    slash = f'{date_str[0:4]}/{date_str[4:6]}/{date_str[6:8]}'
    return _tables(_get(f'{_TPEX}/{path}?date={slash}{extra}&response=json'))


def _valid_codes(db):
    return crawler._finmind_valid_codes(db)


def _to_date(date_str):
    return datetime.strptime(date_str, '%Y%m%d').date()


# ── 三大法人買賣超 ────────────────────────────────────────────────────────────

def crawl_institutional(date_str: str):
    """三大法人買賣超（日資料，單位：股）。date_str: YYYYMMDD。
    Foreign = 外資(不含外資自營商) + 外資自營商；dealer = 自行買賣 + 避險，
    same aggregation as crawl_finmind_institutional."""
    _log('institutional', 'running', date_str)
    db = SessionLocal()
    try:
        valid = _valid_codes(db)
        d = _to_date(date_str)
        recs = {}

        # TWSE T86: 2/3 外資, 5/6 外資自營商, 8/9 投信, 12/13 自營(自行), 15/16 自營(避險)
        for t in _twse('fund/T86', date_str, '&selectType=ALLBUT0999'):
            for r in t['data']:
                code = r[0].strip()
                if code not in valid:
                    continue
                recs[code] = {
                    'foreign_buy':  (_int(r[2]) or 0) + (_int(r[5]) or 0),
                    'foreign_sell': (_int(r[3]) or 0) + (_int(r[6]) or 0),
                    'trust_buy':    _int(r[8]) or 0,
                    'trust_sell':   _int(r[9]) or 0,
                    'dealer_buy':   (_int(r[12]) or 0) + (_int(r[15]) or 0),
                    'dealer_sell':  (_int(r[13]) or 0) + (_int(r[16]) or 0),
                }
        _jitter(1.5)

        # TPEX dailyTrade (24 cols): 8/9 外資合計, 11/12 投信, 20/21 自營商合計
        for t in _tpex('insti/dailyTrade', date_str, '&type=Daily&sect=EW'):
            for r in t['data']:
                code = r[0].strip()
                if code not in valid or len(r) < 24:
                    continue
                recs[code] = {
                    'foreign_buy':  _int(r[8]) or 0,
                    'foreign_sell': _int(r[9]) or 0,
                    'trust_buy':    _int(r[11]) or 0,
                    'trust_sell':   _int(r[12]) or 0,
                    'dealer_buy':   _int(r[20]) or 0,
                    'dealer_sell':  _int(r[21]) or 0,
                }

        records = [{'stock_code': c, 'date': d, **v} for c, v in recs.items()]
        if records:
            db.execute(InstitutionalTrade.__table__.insert().prefix_with('OR REPLACE'), records)
            db.commit()
        _log('institutional', 'success', f'{date_str}: {len(records)} records')
        return len(records)
    except Exception as e:
        db.rollback()
        _log('institutional', 'failed', f'{date_str}: {e}')
        logger.exception('crawl_institutional failed for %s', date_str)
        raise
    finally:
        db.close()


# ── 融資融券 ──────────────────────────────────────────────────────────────────

def crawl_margin(date_str: str):
    """融資融券餘額（日資料，單位：張）。date_str: YYYYMMDD。"""
    _log('margin', 'running', date_str)
    db = SessionLocal()
    try:
        valid = _valid_codes(db)
        d = _to_date(date_str)
        recs = {}

        # TWSE MI_MARGN: pick the per-stock table (the first one is a market summary).
        # cols: 0 code, 6 融資今日餘額, 7 融資限額, 12 融券今日餘額
        for t in _twse('marginTrading/MI_MARGN', date_str, '&selectType=ALL'):
            if '彙總' not in (t.get('title') or ''):
                continue
            for r in t['data']:
                code = r[0].strip()
                if code in valid:
                    recs[code] = (_int(r[6]), _int(r[7]), _int(r[12]))
        _jitter(1.5)

        # TPEX margin/balance: 0 code, 6 資餘額, 9 資限額, 14 券餘額
        for t in _tpex('margin/balance', date_str):
            for r in t['data']:
                code = r[0].strip()
                if code in valid and len(r) > 14:
                    recs[code] = (_int(r[6]), _int(r[9]), _int(r[14]))

        records = [{'stock_code': c, 'date': d, 'margin_balance': m, 'margin_limit': lim,
                    'short_balance': s} for c, (m, lim, s) in recs.items()]
        if records:
            db.execute(MarginTrade.__table__.insert().prefix_with('OR REPLACE'), records)
            db.commit()
        _log('margin', 'success', f'{date_str}: {len(records)} records')
        return len(records)
    except Exception as e:
        db.rollback()
        _log('margin', 'failed', f'{date_str}: {e}')
        logger.exception('crawl_margin failed for %s', date_str)
        raise
    finally:
        db.close()


# ── 本益比 / 殖利率 / 股價淨值比 ──────────────────────────────────────────────

def _valuation_rows(date_str, valid):
    out = []
    iso = f'{date_str[0:4]}-{date_str[4:6]}-{date_str[6:8]}'
    # TWSE BWIBBU_d: 0 code, 3 殖利率, 5 本益比, 6 股價淨值比
    for t in _twse('afterTrading/BWIBBU_d', date_str, '&selectType=ALL'):
        for r in t['data']:
            code = str(r[0]).strip()
            if code in valid:
                out.append({'stock_code': code, 'date': iso,
                            'per': _num(r[5]), 'pbr': _num(r[6]), 'dividend_yield': _num(r[3])})
    _jitter(1.5)
    # TPEX peQryDate: 0 code, 2 本益比, 5 殖利率, 6 股價淨值比
    for t in _tpex('afterTrading/peQryDate', date_str):
        for r in t['data']:
            code = str(r[0]).strip()
            if code in valid:
                out.append({'stock_code': code, 'date': iso,
                            'per': _num(r[2]), 'pbr': _num(r[6]), 'dividend_yield': _num(r[5])})
    return out


def crawl_valuation(date_str: str, lookback_days: int = 3):
    """PER/PBR/殖利率寫回 daily_prices（UPDATE-only，不動 OHLCV）。回看
    lookback_days 天，理由同 crawl_finmind_valuation：當天股價列還沒寫入時
    UPDATE 會影響 0 筆，之後幾次執行自動補上。date_str: YYYYMMDD。"""
    _log('valuation', 'running', date_str)
    db = SessionLocal()
    try:
        valid = _valid_codes(db)
        end = _to_date(date_str)
        records = []
        for delta in range(lookback_days + 1):
            d = end - timedelta(days=delta)
            if d.weekday() >= 5:
                continue
            records += _valuation_rows(d.strftime('%Y%m%d'), valid)
            _jitter(1.5)
        if records:
            db.execute(text('''
                UPDATE daily_prices SET per=:per, pbr=:pbr, dividend_yield=:dividend_yield
                WHERE stock_code=:stock_code AND date=:date
            '''), records)
            db.commit()
        _log('valuation', 'success', f'{date_str}: {len(records)} records')
        return len(records)
    except Exception as e:
        db.rollback()
        _log('valuation', 'failed', f'{date_str}: {e}')
        logger.exception('crawl_valuation failed for %s', date_str)
        raise
    finally:
        db.close()


# ── 股權分散表（集保） ────────────────────────────────────────────────────────

# TDCC 持股分級 1..15 -> same buckets as crawler._HOLDING_LEVEL_BUCKETS.
# 11 (200,001-400,000) counts toward neither; 16 = 差異數調整, 17 = 合計 (skipped).
_TDCC_LEVEL_BUCKETS = {
    15: ('pct_1000up', 'pct_800up', 'pct_600up', 'pct_400up'),
    14: ('pct_800up', 'pct_600up', 'pct_400up'),
    13: ('pct_600up', 'pct_400up'),
    12: ('pct_400up',),
    10: ('pct_200down',),
    **{lv: ('pct_200down', 'pct_100down') for lv in range(1, 10)},
}


def crawl_holding(date_str: str = None):
    """股權分散表（週資料）。集保 OpenData 只提供「最新一週」全市場快照，
    不能查歷史日期——date_str 只用於 log 訊息，實際資料日期以 CSV 第一欄為準。
    每天跑一次即可，同一週重跑是 OR REPLACE 冪等。"""
    date_str = date_str or datetime.now().strftime('%Y%m%d')
    _log('holding', 'running', date_str)
    db = SessionLocal()
    try:
        valid = _valid_codes(db)
        resp = _get(crawler._TDCC_DIST_URL, timeout=90)
        resp.encoding = 'utf-8-sig'
        agg, data_date = {}, None
        for line in resp.text.splitlines()[1:]:
            p = line.split(',')
            if len(p) < 6:
                continue
            code = p[1].strip()
            if code not in valid:
                continue
            buckets = _TDCC_LEVEL_BUCKETS.get(_int(p[2]))
            if not buckets:
                continue
            data_date = data_date or datetime.strptime(p[0].strip(), '%Y%m%d').date()
            a = agg.setdefault(code, {'pct_1000up': 0.0, 'pct_800up': 0.0, 'pct_600up': 0.0,
                                      'pct_400up': 0.0, 'pct_200down': 0.0, 'pct_100down': 0.0})
            pct = _num(p[5]) or 0.0
            for b in buckets:
                a[b] += pct

        records = [{'stock_code': c, 'date': data_date, **{k: round(v, 2) for k, v in vals.items()}}
                   for c, vals in agg.items()]
        if records:
            db.execute(HoldingConcentration.__table__.insert().prefix_with('OR REPLACE'), records)
            db.commit()
        _log('holding', 'success', f'{date_str}: {len(records)} records (data date {data_date})')
        return len(records)
    except Exception as e:
        db.rollback()
        _log('holding', 'failed', f'{date_str}: {e}')
        logger.exception('crawl_holding failed for %s', date_str)
        raise
    finally:
        db.close()
