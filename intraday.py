"""盤中兩段檢查（2026-12-16 新增，來自兩支短影片）。

開盤 15 分鐘（09:00-09:15 先不下單，只看）:
  1. 開盤樣子：TAIEX open vs previous close (開高/開低) + the first 5-minute
     candle (收紅/收黑) -> 買方追 / 小心開高走低 ...
  2. 量：cumulative trade value so far vs the previous trading day at the same
     clock time -> 預估全日量 (prev-day total x ratio). 比昨天大 = 有人氣.
  3. 位置：high / low of 09:00-09:15; after 09:15 the latest index vs them
     -> 站上 / 跌破 / 區間內.

收盤（13:25 起只能掛限價單、13:30 一次撮合，中間跳動是模擬價）:
  1. 尾盤集合競價：13:25 index vs the 13:30 close (index is frozen in between)
  2. 收盤位置：close within the day's high-low range (>=75% 高點附近 / <=25% 低點附近)
  3. 三大法人：TWSE BFI82U + TPEX insti/summary, buy-sell in 億元

Sources (TWSE/TPEX, free, no token):
  - MI_5MINS_INDEX: TAIEX every 5s; the 09:00:00 row is the previous close
  - MI_5MINS: cumulative order/trade stats every 5s; col 7 = 累積成交金額(百萬)
    Both are published only AFTER the close; intraday the same rows are built
    from TWSE MIS 1-minute data (_mis_rows), so 15-minute high/low use minute
    closes plus the open (intra-minute extremes are missed).
  - BFI82U / tpex insti/summary: published ~15:00 / ~15:30
Nothing is written to the DB; cached in memory for _CACHE_TTL seconds.
"""
import logging
import threading
import time
from datetime import datetime, timedelta

from zoneinfo import ZoneInfo

from crawler import _get

logger = logging.getLogger(__name__)

_TZ = ZoneInfo('Asia/Taipei')
_CACHE_TTL = 30
_cache = {}  # kind -> {'ts', 'data'}
_prev_cache = {}  # date -> (prev_date, {HH:MM:SS: cum_value})
_lock = threading.Lock()

_TWSE = 'https://www.twse.com.tw/rwd/zh'


def _num(s):
    try:
        return float(str(s).replace(',', ''))
    except (TypeError, ValueError):
        return None


def _rows(path, d):
    resp = _get(f"{_TWSE}/{path}?date={d.strftime('%Y%m%d')}&response=json", timeout=30)
    j = resp.json()
    return j.get('data') or [] if j.get('stat') == 'OK' else []


def _index_rows(d):
    """[(HH:MM:SS, TAIEX)] for day d."""
    return [(r[0], _num(r[1])) for r in _rows('TAIEX/MI_5MINS_INDEX', d) if _num(r[1])]


def _value_rows(d):
    """{HH:MM:SS: 累積成交金額 (百萬元)} for day d."""
    return {r[0]: _num(r[7]) for r in _rows('afterTrading/MI_5MINS', d) if _num(r[7]) is not None}


# MI_5MINS_INDEX / MI_5MINS are only published after the close ("沒有符合條件
# 的資料" during trading — the 09:16 job on 2026-12-17 skipped as a holiday
# because of it). Intraday, TWSE MIS is used instead: getStockInfo for the
# real open/prev close, getChartOhlcStatis for 1-minute closes `c` and
# per-minute trade value `s` (百萬元, same unit as MI_5MINS col 7).
_MIS = 'https://mis.twse.com.tw/stock'


def _mis_rows(d):
    """(index_rows, value_rows) in the MI_5MINS_* shapes from MIS, minute
    granularity; ([], {}) if MIS has no data for day d (holiday)."""
    hdr = {'Referer': f'{_MIS}/index.jsp', 'Accept': 'application/json'}
    _get(f'{_MIS}/index.jsp', timeout=20)
    ts = int(time.time() * 1000)
    info = (_get(f'{_MIS}/api/getStockInfo.jsp?ex_ch=tse_t00.tw&json=1&delay=0&_={ts}',
                 headers=hdr, timeout=20).json().get('msgArray') or [{}])[0]
    if info.get('d') != d.strftime('%Y%m%d') or not _num(info.get('o')):
        return [], {}
    chart = _get(f'{_MIS}/api/getChartOhlcStatis.jsp?ex=tse&ch=t00.tw&fqy=1&_={ts}',
                 headers=hdr, timeout=20).json().get('ohlcArray') or []
    idx = [('09:00:00', _num(info['y'])), ('09:00:01', _num(info['o']))]
    vals, cum = {'09:00:00': 0.0}, 0.0
    for r in chart:
        t = f"{r['ts'][:2]}:{r['ts'][2:4]}:{r['ts'][4:6]}"
        c, v = _num(r.get('c')), _num(r.get('s'))
        if c:
            idx.append((t, c))
        cum += v or 0
        vals[t] = cum
    return idx, vals


def _prev_day_values(today):
    """Cumulative values of the previous trading day (walks back past holidays)."""
    if today in _prev_cache:
        return _prev_cache[today]
    d = today
    for _ in range(10):
        d -= timedelta(days=1)
        if d.weekday() >= 5:
            continue
        vals = _value_rows(d)
        if vals:
            _prev_cache.clear()
            _prev_cache[today] = (d, vals)
            return d, vals
        time.sleep(0.5)
    return None, {}


def _pct(a, b):
    return (a - b) / b * 100


# ── 1. 開盤樣子 ───────────────────────────────────────────────────────────────

def _open_shape(idx):
    prev_close = idx[0][1]           # 09:00:00 row = previous close
    trades = [r for r in idx if r[0] > '09:00:00']
    if not trades:
        return {'status': 'unknown', 'text': '尚未開盤'}
    open_ = trades[0][1]
    gap = _pct(open_, prev_close)
    side = '開高' if open_ > prev_close else '開低' if open_ < prev_close else '開平'
    k5 = [r for r in trades if r[0] <= '09:05:00']
    res = {'prev_close': prev_close, 'open': open_, 'gap_pct': round(gap, 2)}
    if trades[-1][0] < '09:05:00':
        return {**res, 'status': 'unknown',
                'text': f'{side} {gap:+.2f}%，第一根 5 分 K 未完成', 'hint': '一早' + ('買方較急' if gap > 0 else '賣方較急')}
    c5 = k5[-1][1]
    red = c5 > open_
    k = '收紅' if red else '收黑' if c5 < open_ else '收平'
    if side == '開高':
        status, hint = ('bull', '開高收紅，買方有接著追') if red else ('volatile', '開高收黑，小心開高走低')
    elif side == '開低':
        status, hint = ('bull', '開低收紅，低接買盤進場') if red else ('bear', '開低收黑，賣壓延續')
    else:
        status, hint = ('bull', '開平收紅') if red else ('bear', '開平收黑')
    return {**res, 'k5_close': c5, 'status': status, 'hint': hint,
            'text': f'{side} {gap:+.2f}%，第一根 5 分 K {k}'}


# ── 2. 量 ────────────────────────────────────────────────────────────────────

def _volume(today, vals_today):
    if not vals_today:
        return {'status': 'unknown', 'text': '尚無成交量資料'}
    t = max(k for k, v in vals_today.items() if v is not None)
    cum = vals_today[t]
    if not cum:
        return {'status': 'unknown', 'text': '尚未成交'}
    prev_d, prev = _prev_day_values(today)
    prev_cum = prev.get(t)
    prev_total = prev.get(max(prev)) if prev else None
    if not prev_cum or not prev_total:
        return {'status': 'unknown', 'text': f'累積 {cum / 100:,.0f} 億（無前一交易日可比）'}
    ratio = cum / prev_cum
    est = prev_total * ratio
    status = 'bull' if ratio >= 1 else 'calm'
    return {'status': status, 'at': t[:5], 'cum': cum, 'prev_cum': prev_cum, 'ratio': round(ratio, 2),
            'estimate': round(est), 'prev_total': prev_total, 'prev_date': prev_d.isoformat(),
            'hint': '量比昨天大，今天市場有人氣' if ratio >= 1 else '量比昨天小，漲跌都先打個折看',
            'text': f'預估 {est / 100:,.0f} 億（昨 {prev_total / 100:,.0f} 億，{ratio:.0%}）'}


# ── 3. 前 15 分鐘高低點 ──────────────────────────────────────────────────────

def _range15(idx):
    first = [r for r in idx if '09:00:00' < r[0] <= '09:15:00']
    if not first:
        return {'status': 'unknown', 'text': '尚未開盤'}
    hi, lo = max(v for _, v in first), min(v for _, v in first)
    last_t, last = idx[-1]
    res = {'high': hi, 'low': lo, 'last': last, 'at': last_t[:5]}
    if last_t < '09:15:00':
        return {**res, 'status': 'unknown', 'text': f'高 {hi:,.0f}／低 {lo:,.0f}（統計中）',
                'hint': '09:15 後看站上或跌破'}
    if last > hi:
        status, hint = 'bull', f'{last_t[:5]} 站上 15 分高點，方向偏多'
    elif last < lo:
        status, hint = 'bear', f'{last_t[:5]} 跌破 15 分低點，方向偏空'
    else:
        status, hint = 'neutral', f'{last_t[:5]} 仍在區間內，方向未明'
    return {**res, 'status': status, 'hint': hint, 'text': f'高 {hi:,.0f}／低 {lo:,.0f}，現 {last:,.0f}'}


# ── 收盤 ──────────────────────────────────────────────────────────────────

def _last5(idx, now_hm):
    if now_hm < '13:25':
        return {'status': 'unknown', 'text': '13:25 起進入尾盤集合競價'}
    # The 13:25:00 row can be a one-tick spike (seen 2026-12-16: 36,947 vs the
    # frozen 36,873), so use the frozen value just before the 13:30 match.
    last_t, last = idx[-1]
    pre = [v for t, v in idx if '13:25:00' <= t < '13:30:00']
    at1325 = pre[-1] if pre else None
    if last_t < '13:30:00':
        return {'status': 'volatile', 'text': '集合競價中，只能掛限價單',
                'hint': '跳動價格是模擬的，看到急拉急殺先別慌'}
    if at1325 is None:
        return {'status': 'unknown', 'text': '無 13:25 資料'}
    d = last - at1325
    status = 'bull' if d > 0 else 'bear' if d < 0 else 'neutral'
    return {'status': status, 'at1325': at1325, 'close': last, 'change': round(d, 2),
            'text': f'13:25 {at1325:,.0f} → 收盤 {last:,.0f}（{d:+.0f}）',
            'hint': '尾盤一次撮合' + ('拉高' if d > 0 else '壓低' if d < 0 else '持平')}


def _close_position(idx):
    last_t, close = idx[-1]
    if last_t < '13:30:00':
        return {'status': 'unknown', 'text': '13:30 收盤後判斷'}
    # continuous session + the close; 13:25-13:30 rows are simulated prices
    trades = [v for t, v in idx if '09:00:00' < t < '13:25:00'] + [close]
    hi, lo = max(trades), min(trades)
    pos = (close - lo) / (hi - lo) if hi > lo else 0.5
    if pos >= 0.75:
        status, hint = 'bull', '收在高點附近，買方撐到最後'
    elif pos <= 0.25:
        status, hint = 'bear', '收在低點附近，賣壓到尾盤都沒停'
    else:
        status, hint = 'neutral', '收在中段'
    return {'status': status, 'high': hi, 'low': lo, 'close': close, 'position': round(pos, 2),
            'hint': hint, 'text': f'高 {hi:,.0f}／低 {lo:,.0f}，收 {close:,.0f}（位置 {pos:.0%}）'}


def _institutional(today):
    """Market-wide 三大法人 net buy (億元), TWSE + TPEX."""
    net = {'外資': 0.0, '投信': 0.0, '自營商': 0.0}
    got = []
    j = _get(f"{_TWSE}/fund/BFI82U?type=day&dayDate={today.strftime('%Y%m%d')}&response=json", timeout=30).json()
    if j.get('stat') == 'OK' and j.get('data'):
        for r in j['data']:
            k = '外資' if r[0].startswith('外資及陸資') else '投信' if r[0] == '投信' else \
                '自營商' if r[0].startswith('自營商') else None
            if k:
                net[k] += _num(r[3]) or 0
        got.append('上市')
    j = _get(f"https://www.tpex.org.tw/www/zh-tw/insti/summary?type=Daily&date={today.strftime('%Y/%m/%d')}"
             f"&response=json", timeout=30).json()
    tables = j.get('tables') or []
    if tables and tables[0].get('data') and tables[0].get('date', '').endswith(
            f'{today.month:02d}/{today.day:02d}'):
        for r in tables[0]['data']:
            name = r[0].strip().replace('　', '')
            k = {'外資及陸資合計': '外資', '投信': '投信', '自營商合計': '自營商'}.get(name)
            if k:
                net[k] += _num(r[3]) or 0
        got.append('上櫃')
    if not got:
        return {'status': 'unknown', 'text': '三大法人尚未公布（約 15:00）'}
    total = sum(net.values())
    status = 'bull' if total > 0 else 'bear' if total < 0 else 'neutral'
    parts = '／'.join(f"{k} {v / 1e8:+,.0f}" for k, v in net.items())
    return {'status': status, 'markets': got, 'total': round(total / 1e8, 1),
            **{k: round(v / 1e8, 1) for k, v in net.items()},
            'hint': ('買超' if total > 0 else '賣超') + '，明天開盤前參考' + ('' if len(got) == 2 else f"（僅{got[0]}）"),
            'text': f"{'+'.join(got)}合計 {total / 1e8:+,.0f} 億（{parts}）"}


# ── Assemble ─────────────────────────────────────────────────────────────────

def _safe(fn, *args):
    try:
        return fn(*args)
    except Exception as e:
        logger.warning('opening %s failed: %s', fn.__name__, e)
        return {'status': 'unknown', 'text': f'取得失敗：{e.__class__.__name__}'}


def _summary_open(items):
    shape, rng, vol = items['shape']['status'], items['range']['status'], items['volume']['status']
    if shape == 'unknown' and rng == 'unknown':
        return {'verdict': '開盤資料累積中'}
    if rng == 'unknown':
        verdict = {'bull': '開盤偏多', 'bear': '開盤偏空', 'volatile': '開高走弱，小心追高'}.get(shape, '開盤多空未明')
        verdict += '，等 09:15 高低點'
    else:
        verdict = {'bull': '站上 15 分高點，偏多', 'bear': '跌破 15 分低點，偏空'}.get(rng, '區間整理，方向未明')
    if vol == 'calm':
        verdict += '；量縮，訊號打折'
    return {'verdict': verdict}


def _summary_close(items):
    pos, inst = items['position']['status'], items['inst']['status']
    if items['last5']['status'] == 'volatile':
        return {'verdict': '尾盤集合競價中，別跟著慌'}
    if pos == 'unknown':
        return {'verdict': '尚未收盤'}
    verdict = {'bull': '收在高點，買方撐到最後', 'bear': '收在低點，賣壓未止'}.get(pos, '收在中段')
    if inst != 'unknown':
        verdict += '；法人' + ('買超' if inst == 'bull' else '賣超')
    return {'verdict': verdict}


_NA = {'status': 'unknown', 'text': '今日未開盤'}
OPEN_KEYS = ('shape', 'volume', 'range')
CLOSE_KEYS = ('last5', 'position', 'inst')


def build(kind='open', force=False):
    """kind 'open' (開盤 15 分鐘) or 'close' (收盤) snapshot for today."""
    with _lock:
        c = _cache.get(kind)
        if not force and c and time.time() - c['ts'] < _CACHE_TTL:
            return c['data']
    now = datetime.now(_TZ)
    today = now.date()
    idx, vals, source = [], {}, 'twse'
    try:
        idx = _index_rows(today)
    except Exception as e:
        logger.warning('intraday index fetch failed: %s', e)
    if len(idx) <= 1:
        source = 'mis'
        try:
            idx, vals = _mis_rows(today)
        except Exception as e:
            logger.warning('intraday MIS fetch failed: %s', e)
            idx, vals = [], {}
    trading = len(idx) > 1
    if kind == 'open':
        if trading and source == 'twse':
            vals = _safe(_value_rows, today)
            if 'status' in vals:  # _safe error dict
                vals = {}
        items = {
            'shape':  _safe(_open_shape, idx) if trading else _NA,
            'volume': _safe(_volume, today, vals) if trading else _NA,
            'range':  _safe(_range15, idx) if trading else _NA,
        }
        summary = _summary_open(items)
    else:
        items = {
            'last5':    _safe(_last5, idx, now.strftime('%H:%M')) if trading else _NA,
            'position': _safe(_close_position, idx) if trading else _NA,
            'inst':     _safe(_institutional, today) if trading else _NA,
        }
        summary = _summary_close(items)
    data = {'kind': kind, 'generated_at': now.strftime('%Y-%m-%d %H:%M:%S'), 'trading': trading, 'source': source,
            'items': items, 'summary': summary}
    with _lock:
        _cache[kind] = {'ts': time.time(), 'data': data}
    return data


_ICON = {'bull': '🔴', 'bear': '🟢', 'neutral': '⚪', 'calm': '⚪', 'volatile': '⚠️', 'unknown': '❔'}


def notify_text(data):
    keys = OPEN_KEYS if data['kind'] == 'open' else CLOSE_KEYS
    lines = []
    for k in keys:
        x = data['items'][k]
        lines.append(f"{_ICON.get(x['status'], '❔')} {x['text']}" + (f"｜{x['hint']}" if x.get('hint') else ''))
    title = '開盤15分鐘' if data['kind'] == 'open' else '收盤檢查'
    return f"{title}：{data['summary']['verdict']}", '\n'.join(lines)
