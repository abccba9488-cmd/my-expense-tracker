"""注意股投資檢查表（2026-12-16 新增，個股詳情頁）。

100-point checklist the user brought from a ChatGPT conversation ("台股注意交易
公告投資檢查表"), automated from this site's own DB. Sections and weights:

  A 營收 15 / B EPS 15 / C 現金流 15 / D 負債 15 / E 業外與處分 10 /
  F 股價異常 20 / G 後續追蹤 10   ->  85+ 🔴 / 70+ 🟠 / 50+ 🟡 / else 🟢

Thresholds are the source's own "reference values"; the source says itself
they're a self-made research screen, not an official TWSE standard.

Design rules:
  - A check whose data is missing is marked 'na' and excluded from BOTH the
    earned and the possible points; the final score is earned / available
    * 100 and `coverage` says how many of the 100 points were scoreable.
    Missing data must never read as "bad" (e.g. 48 stocks have NULL 2026Q3
    cash flow after the fix_cf_q3_subtrahend repair).
  - Section D is skipped for 金融保險業 (the source notes banks/insurers need
    different debt thresholds).
  - Section E has no asset-disposal data source; it uses 業外損益占稅前淨利
    (pretax - operating income) as a proxy and says so in the label.
  - 一票否決: only 淨值為負 is detectable here; the rest (auditor going-concern
    opinion, fraud, default) are returned as manual reminders.

Units: quarterly_financials / financial_extra are 千元 (see CLAUDE.md);
quarterly_financials rows are single-quarter values. Known Q4/EPS caveats in
docs/known-issues.md apply to the EPS checks.
"""
from datetime import datetime, timedelta
from statistics import median
from zoneinfo import ZoneInfo

from sqlalchemy import text

_TZ = ZoneInfo('Asia/Taipei')

RATING_BANDS = ((85, '🔴 強烈買進'), (70, '🟠 建議買進'), (50, '🟡 一般觀望'), (0, '🟢 需要小心'))

MANUAL_VETO = [
    '會計師出具繼續經營重大疑慮或否定意見',
    '有重大財報不實疑慮',
    '發生重大資金缺口或債務違約',
    '處分主要營運資產後，本業可能失去持續獲利能力',
]


class _Section:
    def __init__(self, key, title, max_points, note=None):
        self.key, self.title, self.max, self.note = key, title, max_points, note
        self.checks = []

    def add(self, label, value, points, max_points, detail=''):
        """points=None -> data missing (na)."""
        if points is None:
            status = 'na'
        elif points >= max_points:
            status = 'ok'
        elif points > 0:
            status = 'warn'
        else:
            status = 'bad'
        self.checks.append({'label': label, 'value': value, 'points': points,
                            'max': max_points, 'status': status, 'detail': detail})

    def skip(self, reason):
        self.checks = []
        self.note = reason

    def as_dict(self):
        avail = sum(c['max'] for c in self.checks if c['points'] is not None)
        earned = sum(c['points'] for c in self.checks if c['points'] is not None)
        return {'key': self.key, 'title': self.title, 'max': self.max, 'available': avail,
                'earned': round(earned, 1), 'note': self.note, 'checks': self.checks}


def _pct(a, b):
    """(a-b)/|b| * 100, None if not computable."""
    if a is None or b is None or b == 0:
        return None
    return (a - b) / abs(b) * 100


def _fmt(v, suffix='', nd=1):
    return '—' if v is None else f'{v:,.{nd}f}{suffix}'


def _tiered(v, tiers, max_points):
    """tiers: [(predicate, points), ...] evaluated in order; v None -> None."""
    if v is None:
        return None
    for pred, pts in tiers:
        if pred(v):
            return pts
    return 0


def _load(db, code):
    stock = db.execute(text('SELECT code, name, industry FROM stocks WHERE code=:c'), {'c': code}).mappings().first()
    rev = [dict(r) for r in db.execute(text('''
        SELECT year, month, revenue, revenue_yoy FROM monthly_revenue
        WHERE stock_code=:c ORDER BY year DESC, month DESC LIMIT 26'''), {'c': code}).mappings()]
    qf = {(r['year'], r['quarter']): dict(r) for r in db.execute(text('''
        SELECT year, quarter, revenue, operating_income, net_income, eps
        FROM quarterly_financials WHERE stock_code=:c'''), {'c': code}).mappings()}
    fe = {(r['year'], r['quarter']): dict(r) for r in db.execute(text('''
        SELECT year, quarter, inventories, accounts_receivable, current_assets, current_liabilities,
               liabilities, equity, total_assets, gross_profit, pretax_income,
               operating_cash_flow, interest_expense, capex
        FROM financial_extra WHERE stock_code=:c'''), {'c': code}).mappings()}
    since = (datetime.now(_TZ).date() - timedelta(days=400)).isoformat()
    px = [dict(r) for r in db.execute(text('''
        SELECT date, close, volume, per FROM daily_prices
        WHERE stock_code=:c AND date>=:s ORDER BY date'''), {'c': code, 's': since}).mappings()]
    mi = [dict(r) for r in db.execute(text('''
        SELECT date, close FROM market_index ORDER BY date DESC LIMIT 15''')).mappings()][::-1]
    mg = [dict(r) for r in db.execute(text('''
        SELECT date, margin_balance, short_balance FROM margin_trades
        WHERE stock_code=:c ORDER BY date DESC LIMIT 25'''), {'c': code}).mappings()][::-1]
    return stock, rev, qf, fe, px, mi, mg


def _prev_q(y, q, n=1):
    idx = y * 4 + (q - 1) - n
    return idx // 4, idx % 4 + 1


def compute(db, code):
    stock, rev, qf, fe, px, mi, mg = _load(db, code)
    if not stock:
        return None
    vetoes = []

    # ── A 營收 ──
    A = _Section('revenue', '營收成長', 15)
    latest = rev[0] if rev else None
    yoy0 = latest['revenue_yoy'] if latest else None
    A.add('單月營收年增率', _fmt(yoy0, '%'),
          _tiered(yoy0, [(lambda v: v > 20, 5), (lambda v: v > 0, 3)], 5),
          5, f"{latest['year']}/{latest['month']:02d}" if latest else '')
    last3 = [r['revenue_yoy'] for r in rev[:3]]
    if len(last3) == 3 and None not in last3:
        pos = sum(v > 0 for v in last3)
        A.add('近 3 個月年增率', '、'.join(_fmt(v, '%') for v in last3), {3: 5, 2: 3}.get(pos, 0), 5,
              f'{pos}/3 個月正成長')
    else:
        A.add('近 3 個月年增率', '—', None, 5)
    if latest:
        y, m = latest['year'], latest['month']
        by = {(r['year'], r['month']): r for r in rev}

        def last_year(k):
            # Some prior-year months are missing from monthly_revenue (e.g.
            # 2330 2025/05); back them out of this year's revenue and YoY.
            r_ly = by.get((y - 1, k))
            if r_ly and r_ly['revenue'] is not None:
                return r_ly['revenue']
            r_cy = by.get((y, k))
            if r_cy and r_cy['revenue'] is not None and r_cy['revenue_yoy'] not in (None, -100):
                return r_cy['revenue'] / (1 + r_cy['revenue_yoy'] / 100)
            return None

        cur = [(by.get((y, k)) or {}).get('revenue') for k in range(1, m + 1)]
        prv = [last_year(k) for k in range(1, m + 1)]
        ytd = _pct(sum(cur), sum(prv)) if None not in cur + prv else None
    else:
        ytd = None
    A.add('累計營收年增率', _fmt(ytd, '%'), _tiered(ytd, [(lambda v: v > 0, 5)], 5), 5,
          '今年累計 vs 去年同期')

    # ── B EPS ──
    B = _Section('eps', 'EPS 獲利', 15)
    lq = max(qf) if qf else None
    cur_q = qf.get(lq) if lq else None
    ly = qf.get((lq[0] - 1, lq[1])) if lq else None
    eps, eps_ly = (cur_q or {}).get('eps'), (ly or {}).get('eps')
    qlabel = f'{lq[0]}Q{lq[1]}' if lq else ''
    if eps is None:
        B.add('單季 EPS', '—', None, 4)
    else:
        turned_loss = eps < 0 and eps_ly is not None and eps_ly > 0
        B.add('單季 EPS', _fmt(eps, ' 元', 2), 4 if eps > 0 else 0, 4,
              qlabel + ('（由盈轉虧）' if turned_loss else ''))
    eps_yoy = _pct(eps, eps_ly)
    B.add('EPS 年增率', _fmt(eps_yoy, '%'), _tiered(eps_yoy, [(lambda v: v > 0, 4)], 4), 4,
          f'去年同季 {_fmt(eps_ly, " 元", 2)}')
    gm = gm_ly = None
    if lq:
        f0, f1 = fe.get(lq, {}), fe.get((lq[0] - 1, lq[1]), {})
        if f0.get('gross_profit') is not None and (cur_q or {}).get('revenue'):
            gm = f0['gross_profit'] / cur_q['revenue'] * 100
        if f1.get('gross_profit') is not None and (ly or {}).get('revenue'):
            gm_ly = f1['gross_profit'] / ly['revenue'] * 100
    gm_chg = None if gm is None or gm_ly is None else gm - gm_ly
    B.add('毛利率年變化', f'{_fmt(gm, "%")}（{_fmt(gm_chg, " pp", 1)}）' if gm is not None else '—',
          _tiered(gm_chg, [(lambda v: v >= 0, 4), (lambda v: v > -3, 2)], 4), 4, '毛利率較去年同季')
    oi_yoy = _pct((cur_q or {}).get('operating_income'), (ly or {}).get('operating_income'))
    B.add('營業利益年增率', _fmt(oi_yoy, '%'), _tiered(oi_yoy, [(lambda v: v > 0, 3)], 3), 3, '本業獲利')

    # Trailing 4 quarters helper (only if all 4 exist)
    def ttm(src, field, n=4):
        if not lq:
            return None
        vals = [src.get(_prev_q(*lq, i), {}).get(field) for i in range(n)]
        return None if None in vals else sum(vals)

    # ── C 現金流 ──
    C = _Section('cashflow', '現金流', 15)
    ocf = ttm(fe, 'operating_cash_flow')
    capex = ttm(fe, 'capex')
    C.add('營業現金流（近四季）', _fmt(ocf / 1e5 if ocf is not None else None, ' 億', 1),
          _tiered(ocf, [(lambda v: v > 0, 5)], 5), 5)
    fcf = None if ocf is None or capex is None else ocf + capex  # capex stored as outflow (negative)
    C.add('自由現金流（近四季）', _fmt(fcf / 1e5 if fcf is not None else None, ' 億', 1),
          _tiered(fcf, [(lambda v: v > 0, 5)], 5), 5, '營業現金流 − 資本支出')
    ar_yoy = rev_q_yoy = None
    if lq:
        ar_yoy = _pct(fe.get(lq, {}).get('accounts_receivable'), fe.get((lq[0] - 1, lq[1]), {}).get('accounts_receivable'))
        rev_q_yoy = _pct((cur_q or {}).get('revenue'), (ly or {}).get('revenue'))
    gap = None if ar_yoy is None or rev_q_yoy is None else ar_yoy - rev_q_yoy
    C.add('應收帳款 vs 營收成長', f'應收 {_fmt(ar_yoy, "%")}／營收 {_fmt(rev_q_yoy, "%")}',
          _tiered(gap, [(lambda v: v <= 10, 5), (lambda v: v <= 30, 2)], 5), 5,
          '應收增速遠高於營收＝收款風險')

    # ── D 負債 ──
    D = _Section('debt', '負債與財務體質', 15)
    bs = fe.get(lq, {}) if lq else {}
    if (stock['industry'] or '') == '金融保險業':
        D.skip('金融保險業負債結構不同，不適用一般門檻，本項不計分')
    else:
        dr = (bs['liabilities'] / bs['total_assets'] * 100
              if bs.get('liabilities') is not None and bs.get('total_assets') else None)
        D.add('負債比率', _fmt(dr, '%'),
              _tiered(dr, [(lambda v: v < 50, 4), (lambda v: v <= 60, 2)], 4), 4, '< 50% 健康、> 60% 注意')
        cr = (bs['current_assets'] / bs['current_liabilities'] * 100
              if bs.get('current_assets') is not None and bs.get('current_liabilities') else None)
        D.add('流動比率', _fmt(cr, '%'),
              _tiered(cr, [(lambda v: v > 150, 4), (lambda v: v >= 100, 2)], 4), 4, '> 150% 健康、< 100% 注意')
        qr = ((bs['current_assets'] - (bs.get('inventories') or 0)) / bs['current_liabilities'] * 100
              if bs.get('current_assets') is not None and bs.get('current_liabilities') else None)
        D.add('速動比率', _fmt(qr, '%'),
              _tiered(qr, [(lambda v: v > 100, 3), (lambda v: v >= 80, 1.5)], 3), 3, '> 100% 健康、< 80% 注意')
        pre, intr = ttm(fe, 'pretax_income'), ttm(fe, 'interest_expense')
        if pre is None or intr is None:
            icr, icr_pts = None, None
        elif intr == 0:
            icr, icr_pts = None, 4  # no interest-bearing debt
        else:
            icr = (pre + abs(intr)) / abs(intr)
            icr_pts = _tiered(icr, [(lambda v: v > 5, 4), (lambda v: v >= 2, 2)], 4)
        D.add('利息保障倍數', '無利息支出' if intr == 0 and pre is not None else _fmt(icr, ' 倍'),
              icr_pts, 4, '> 5 倍健康、< 2 倍注意')
        if bs.get('equity') is not None and bs['equity'] < 0:
            vetoes.append('淨值為負')

    # ── E 業外與處分 ──
    E = _Section('nonop', '業外與資產處分', 10,
                 '本站沒有處分資產明細，用「業外損益占稅前淨利比重」代理：比重高代表獲利靠業外（含處分利益）')
    oi_t, pre_t = ttm(qf, 'operating_income'), ttm(fe, 'pretax_income')
    if oi_t is None or pre_t is None:
        E.add('業外占稅前比重（近四季）', '—', None, 10)
    elif pre_t <= 0:
        E.add('業外占稅前比重（近四季）', '稅前虧損', 0 if oi_t > 0 else None, 10,
              '本業獲利但稅前虧損＝業外大額損失' if oi_t > 0 else '本業與稅前皆虧損，不適用')
    else:
        share = (pre_t - oi_t) / pre_t * 100
        E.add('業外占稅前比重（近四季）', _fmt(share, '%'),
              _tiered(share, [(lambda v: v < 20, 10), (lambda v: v < 50, 5)], 10),
              10, '< 20% 本業為主、> 50% 依賴業外')

    # ── F 股價異常 ──
    F = _Section('price', '股價異常', 20, '週轉率、當沖比例、主力集中度本站無資料，未計入')
    closes = [r['close'] for r in px if r['close'] is not None]

    def chg(n, arr):
        return _pct(arr[-1], arr[-1 - n]) if len(arr) > n else None

    r5, r10 = chg(5, closes), chg(10, closes)
    m5 = chg(5, [r['close'] for r in mi if r['close'] is not None])
    excess = None if r5 is None or m5 is None else r5 - m5
    F.add('5 日漲幅（相對大盤）', f'{_fmt(r5, "%")}（大盤 {_fmt(m5, "%")}）',
          _tiered(excess, [(lambda v: v <= 10, 4), (lambda v: v <= 20, 2)], 4), 4, '超越大盤 > 10pp 視為急漲')
    F.add('10 日漲幅', _fmt(r10, '%'), _tiered(r10, [(lambda v: v <= 20, 3), (lambda v: v <= 35, 1)], 3), 3)
    vols = [r['volume'] for r in px if r['volume']]
    vratio = (vols[-1] / (sum(vols[-21:-1]) / 20)) if len(vols) >= 21 and sum(vols[-21:-1]) else None
    F.add('成交量 / 20 日均量', _fmt(vratio, ' 倍', 2),
          _tiered(vratio, [(lambda v: v < 3, 4), (lambda v: v < 5, 2)], 4), 4, '放大 3 倍以上視為異常')
    mb = [r['margin_balance'] for r in mg if r['margin_balance'] is not None]
    m_chg = _pct(mb[-1], mb[-6]) if len(mb) >= 6 and mb[-6] else None
    F.add('融資餘額 5 日變化', _fmt(m_chg, '%'),
          _tiered(m_chg, [(lambda v: v < 20, 3), (lambda v: v < 40, 1)], 3), 3)
    last_m = mg[-1] if mg else None
    sm = (last_m['short_balance'] / last_m['margin_balance'] * 100
          if last_m and last_m['margin_balance'] and last_m['short_balance'] is not None else None)
    F.add('券資比', _fmt(sm, '%'), _tiered(sm, [(lambda v: v < 30, 2), (lambda v: v < 50, 1)], 2), 2)
    ma20 = sum(closes[-20:]) / 20 if len(closes) >= 20 else None
    bias = _pct(closes[-1], ma20) if ma20 else None
    F.add('月線乖離', _fmt(bias, '%'),
          _tiered(abs(bias) if bias is not None else None, [(lambda v: v < 15, 2), (lambda v: v < 25, 1)], 2), 2)
    pers = [r['per'] for r in px if r['per']]
    pe_ratio = pers[-1] / median(pers) if len(pers) >= 60 and median(pers) else None
    F.add('本益比 / 近一年中位數', _fmt(pe_ratio, ' 倍', 2),
          _tiered(pe_ratio, [(lambda v: v <= 1.5, 2), (lambda v: v <= 2, 1)], 2), 2,
          f'目前 {_fmt(pers[-1] if pers else None, " 倍")}')

    # ── G 後續追蹤 ──
    G = _Section('follow', '後續追蹤', 10)
    y2 = [r['revenue_yoy'] for r in rev[:2]]
    if len(y2) == 2 and None not in y2:
        both_neg = y2[0] < 0 and y2[1] < 0
        G.add('營收未連續兩個月衰退', '連續衰退' if both_neg else '正常', 0 if both_neg else 4, 4,
              '連續兩月年減 → 重新評估成長性')
    else:
        G.add('營收未連續兩個月衰退', '—', None, 4)
    oc2 = [fe.get(_prev_q(*lq, i), {}).get('operating_cash_flow') for i in range(2)] if lq else [None, None]
    if None in oc2:
        G.add('營業現金流未連續兩季為負', '—', None, 3)
    else:
        bad = oc2[0] < 0 and oc2[1] < 0
        G.add('營業現金流未連續兩季為負', '連續為負' if bad else '正常', 0 if bad else 3, 3,
              '連續兩季為負 → 重新評估財務體質')
    v5 = sum(vols[-5:]) / 5 if len(vols) >= 25 else None
    v20 = sum(vols[-25:-5]) / 20 if len(vols) >= 25 else None
    vnorm = v5 / v20 if v5 and v20 else None
    G.add('量能回到正常', _fmt(vnorm, ' 倍', 2),
          _tiered(vnorm, [(lambda v: v < 2, 3), (lambda v: v < 3, 1)], 3), 3, '近 5 日均量 / 先前 20 日均量')

    sections = [s.as_dict() for s in (A, B, C, D, E, F, G)]
    available = sum(s['available'] for s in sections)
    earned = sum(s['earned'] for s in sections)
    score = round(earned / available * 100) if available else None
    rating = next(label for floor, label in RATING_BANDS if score >= floor) if score is not None else None
    if vetoes and rating in ('🔴 強烈買進', '🟠 建議買進'):
        rating = '🟡 一般觀望'
    return {
        'code': code, 'name': stock['name'],
        'score': score, 'rating': rating, 'earned': round(earned, 1), 'coverage': available,
        'vetoes': vetoes, 'manual_vetoes': MANUAL_VETO,
        'as_of': {'revenue': f"{latest['year']}/{latest['month']:02d}" if latest else None,
                  'quarter': qlabel or None, 'price': str(px[-1]['date']) if px else None},
        'sections': sections,
    }
