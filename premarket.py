"""開盤前 4 步檢查（2026-12-16 新增）。

Checklist the user wanted from a short video, run before the 09:00 open:
  1. 美股：Nasdaq / Dow previous close direction  -> 台股偏開高 / 開低
  2. VIX（CBOE）: > 20 = 波動大, <= 20 = 穩定
  3. 試撮：TWSE+TPEX pre-open (08:30-09:00) advancing vs declining counts
  4. 台指期夜盤：near-month TX after-hours session close vs day settle

Sources (all free, no token):
  - Yahoo Finance chart API (^IXIC/^DJI/^VIX) — unofficial but stable
  - TWSE MIS getStatis.jsp (real-time market statistics, needs MIS session cookie)
  - TAIFEX futDataDown (official daily CSV incl. 盤後 session)

Nothing is written to the DB: the result is a live snapshot, cached in memory
for _CACHE_TTL seconds so the panel and the 08:45 notification share it.
"""
import logging
import subprocess
import threading
import time
from datetime import datetime

import requests
from zoneinfo import ZoneInfo

from crawler import _get, _post

logger = logging.getLogger(__name__)

_TZ = ZoneInfo('Asia/Taipei')
_CACHE_TTL = 60
_cache = {'ts': 0.0, 'data': None}
_lock = threading.Lock()

VIX_THRESHOLD = 20.0


# ── 1+2. US indices & VIX ────────────────────────────────────────────────────

# US closes don't move during the Taiwan morning; cache them longer than the
# whole snapshot so the 60s panel refresh doesn't hammer Yahoo (it answers
# HTTP 429 after a handful of rapid requests).
_US_TTL = 600
_us_cache = {'ts': 0.0, 'data': None}
_YAHOO_SYMBOLS = ('^IXIC', '^DJI', '^VIX')
_yahoo_session = requests.Session()
_yahoo_session.headers.update({
    'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) '
                  'Chrome/136.0 Safari/537.36',
    'Accept-Encoding': 'gzip, deflate',
})


def _yahoo_spark():
    """One spark request for all symbols -> {symbol: {date, close, change_pct}}
    from the last two daily closes. (The per-symbol chart endpoint needs 3
    requests and got rate-limited in testing; meta.chartPreviousClose is the
    close before the whole range, not the previous day, so it's not used.)"""
    with _lock:
        if _us_cache['data'] and time.time() - _us_cache['ts'] < _US_TTL:
            return _us_cache['data']
    syms = ','.join(s.replace('^', '%5E') for s in _YAHOO_SYMBOLS)
    # Plain session on purpose, NOT crawler._get(): that wrapper's browser-style
    # headers (Sec-Fetch-*, Upgrade-Insecure-Requests) made Yahoo answer HTTP 429
    # every time in testing, while a bare UA works. The _get()/_post() rule is
    # about TWSE/TPEX/MOPS anti-bot handling (same exception as finmind_client).
    resp = _yahoo_session.get(f'https://query2.finance.yahoo.com/v8/finance/spark?symbols={syms}'
                              '&range=5d&interval=1d', timeout=20)
    resp.raise_for_status()
    raw = resp.json()
    out = {}
    for sym in _YAHOO_SYMBOLS:
        r = raw.get(sym) or {}
        pts = [(t, c) for t, c in zip(r.get('timestamp') or [], r.get('close') or []) if c is not None]
        if len(pts) < 2:
            continue
        (_, prev), (ts, last) = pts[-2], pts[-1]
        d = datetime.fromtimestamp(ts, ZoneInfo('America/New_York'))
        out[sym] = {'date': d.date().isoformat(), 'close': round(last, 2),
                    'change_pct': round((last - prev) / prev * 100, 2)}
    if len(out) == len(_YAHOO_SYMBOLS):  # don't pin a partial result for 10 min
        with _lock:
            _us_cache.update(ts=time.time(), data=out)
    return out


def _yahoo_last_two(symbol):
    return _yahoo_spark().get(symbol)


def _us_markets():
    nas, dow = _yahoo_last_two('^IXIC'), _yahoo_last_two('^DJI')
    if not nas or not dow:
        return {'status': 'unknown', 'text': '美股資料取得失敗'}
    up = (nas['change_pct'] > 0) + (dow['change_pct'] > 0)
    status = 'bull' if up == 2 else 'bear' if up == 0 else 'neutral'
    hint = {'bull': '台股偏向開高', 'bear': '台股容易開低', 'neutral': '一漲一跌，方向不明'}[status]
    return {'status': status, 'nasdaq': nas, 'dow': dow, 'hint': hint,
            'text': f"那斯達克 {nas['change_pct']:+.2f}%　道瓊 {dow['change_pct']:+.2f}%"}


def _vix():
    v = _yahoo_last_two('^VIX')
    if not v:
        return {'status': 'unknown', 'text': 'VIX 資料取得失敗'}
    high = v['close'] > VIX_THRESHOLD
    return {'status': 'volatile' if high else 'calm', **v,
            'hint': '今天波動會比較大' if high else '盤勢相對穩定',
            'text': f"VIX {v['close']:.2f}（{'>' if high else '≤'} {VIX_THRESHOLD:g}）"}


# ── 3. 試撮 (TWSE MIS) ───────────────────────────────────────────────────────

_MIS = 'https://mis.twse.com.tw/stock'
_MIS_BATCH = 100


def _mis_quotes(channels):
    """Yield MIS getStockInfo rows for 'tse_2330.tw'-style channels, in batches.
    MIS needs its session cookie, so index.jsp is hit once first.
    getStatis.jsp (market up/down counts) stays empty during 08:30-09:00 —
    verified live 2026-12-16 — so counts are computed per stock instead."""
    _get(f'{_MIS}/index.jsp', timeout=20)
    for i in range(0, len(channels), _MIS_BATCH):
        chunk = '|'.join(channels[i:i + _MIS_BATCH])
        resp = _get(f'{_MIS}/api/getStockInfo.jsp?ex_ch={chunk}&json=1&delay=0&_={int(time.time() * 1000)}',
                    headers={'Referer': f'{_MIS}/index.jsp', 'Accept': 'application/json'}, timeout=20)
        for r in (resp.json().get('msgArray') or []):
            yield r
        time.sleep(0.3)


def _f(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


_last_trial = {'date': None, 'data': None}


def _trial_match(now):
    """Pre-open trial matching (試撮, 08:30-09:00): compare each stock's trial
    price `pz` (present while `ts`=='1') with yesterday's close `y`.
    Outside 08:30-09:00 MIS is not queried at all: after the open the trial
    data is meaningless and ~18 batched requests time out under trading load
    (seen 2026-12-16 09:06) — the day's last trial snapshot is reused instead."""
    hm = now.hour * 60 + now.minute
    if hm < 8 * 60 + 30:
        return {'status': 'unknown', 'text': '08:30 才開始試撮'}
    if hm >= 9 * 60:
        last = _last_trial['data'] if _last_trial['date'] == now.date() else None
        if last:
            return {**last, 'text': last['text'] + f"（{last['at']} 最後試撮）"}
        return {'status': 'unknown', 'text': '已開盤，今日無試撮紀錄'}
    from database import SessionLocal, Stock
    db = SessionLocal()
    try:
        stocks = db.query(Stock.code, Stock.market).all()
    finally:
        db.close()
    channels = [f"{'tse' if m == 'TWSE' else 'otc'}_{c}.tw" for c, m in stocks]
    up = down = flat = none = 0
    for r in _mis_quotes(channels):
        y = _f(r.get('y'))
        p = _f(r.get('pz')) if r.get('ts') == '1' else None
        if not y or p is None:
            none += 1
        elif p > y:
            up += 1
        elif p < y:
            down += 1
        else:
            flat += 1
    if up + down + flat == 0:
        return {'status': 'unknown', 'text': '尚無試撮成交價'}
    status = 'bull' if up > down else 'bear' if down > up else 'neutral'
    res = {'status': status, 'up': up, 'down': down, 'flat': flat, 'no_price': none,
           'at': now.strftime('%H:%M'),
           'hint': {'bull': '市場氣氛偏多', 'bear': '市場氣氛偏空', 'neutral': '多空相當'}[status],
           'text': f'試撮 上漲 {up}／下跌 {down}／平盤 {flat}'}
    with _lock:
        _last_trial.update(date=now.date(), data=res)
    return res


# ── 4. 台指期夜盤 (TAIFEX) ────────────────────────────────────────────────────

def _night_session(today):
    """Near-month TX 盤後 row whose 交易日期 is today (the night session that
    started yesterday 15:00 belongs to today's trade date). 漲跌 is vs the
    previous day-session settlement price."""
    slash = today.strftime('%Y/%m/%d')
    resp = _post('https://www.taifex.com.tw/cht/3/futDataDown',
                 data={'down_type': '1', 'commodity_id': 'TX',
                       'queryStartDate': slash, 'queryEndDate': slash}, timeout=30)
    lines = resp.content.decode('cp950', errors='replace').splitlines()
    rows = []
    for ln in lines[1:]:
        p = [c.strip() for c in ln.split(',')]
        # cols: 0 date, 1 contract, 2 month, 6 close, 7 chg, 8 chg%, 9 volume, 17 session
        if len(p) > 17 and p[1] == 'TX' and p[17] == '盤後' and '/' not in p[2] \
                and p[2].isdigit() and p[6] not in ('-', ''):
            rows.append(p)
    if not rows:
        return {'status': 'unknown', 'text': '查無今日夜盤資料'}
    p = min(rows, key=lambda r: r[2])  # nearest month
    chg = float(p[7])
    status = 'bull' if chg > 0 else 'bear' if chg < 0 else 'neutral'
    return {'status': status, 'contract': p[2], 'close': float(p[6]), 'change': chg,
            'change_pct': p[8], 'hint': {'bull': '夜盤收紅', 'bear': '夜盤收黑', 'neutral': '夜盤平盤'}[status],
            'text': f"夜盤 {float(p[6]):,.0f}（{chg:+.0f}，{p[8]}）"}


# ── Assemble ─────────────────────────────────────────────────────────────────

def _safe(fn, *args):
    try:
        return fn(*args)
    except Exception as e:
        logger.warning('premarket %s failed: %s', fn.__name__, e)
        return {'status': 'unknown', 'text': f'取得失敗：{e.__class__.__name__}'}


def _summary(items):
    dirs = [items[k]['status'] for k in ('us', 'trial', 'night')]
    bull, bear = dirs.count('bull'), dirs.count('bear')
    known = sum(d in ('bull', 'bear', 'neutral') for d in dirs)
    if known == 0:
        verdict = '資料不足'
    elif bull > bear:
        verdict = '偏多，預期開高'
    elif bear > bull:
        verdict = '偏空，預期開低'
    else:
        verdict = '多空分歧'
    vol = items['vix']['status']
    if vol == 'volatile':
        verdict += '；VIX 偏高，留意波動'
    return {'bull': bull, 'bear': bear, 'known': known, 'verdict': verdict}


def build(force=False):
    """Return the 4-step snapshot; cached _CACHE_TTL seconds."""
    with _lock:
        if not force and _cache['data'] and time.time() - _cache['ts'] < _CACHE_TTL:
            return _cache['data']
    now = datetime.now(_TZ)
    items = {
        'us':    _safe(_us_markets),
        'vix':   _safe(_vix),
        'trial': _safe(_trial_match, now),
        'night': _safe(_night_session, now.date()),
    }
    data = {'generated_at': now.strftime('%Y-%m-%d %H:%M:%S'), 'items': items, 'summary': _summary(items)}
    with _lock:
        _cache.update(ts=time.time(), data=data)
    return data


# ── Desktop notification ─────────────────────────────────────────────────────

_TOAST_PS = r'''
[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] > $null
[Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime] > $null
$t = [Security.SecurityElement]::Escape($env:TOAST_TITLE)
$b = [Security.SecurityElement]::Escape($env:TOAST_BODY)
$xml = New-Object Windows.Data.Xml.Dom.XmlDocument
$xml.LoadXml("<toast><visual><binding template='ToastGeneric'><text>$t</text><text>$b</text></binding></visual></toast>")
$app = '{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\WindowsPowerShell\v1.0\powershell.exe'
[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier($app).Show([Windows.UI.Notifications.ToastNotification]::new($xml))
'''


def notify_desktop(title, body):
    """Windows toast via PowerShell WinRT (no extra package). Text goes through
    env vars, never interpolated into the script, so quotes can't break it."""
    import os
    env = {**os.environ, 'TOAST_TITLE': title, 'TOAST_BODY': body}
    subprocess.run(['powershell', '-NoProfile', '-NonInteractive', '-Command', _TOAST_PS],
                   env=env, timeout=30, check=False, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))


_ICON = {'bull': '🔴', 'bear': '🟢', 'neutral': '⚪', 'calm': '⚪', 'volatile': '⚠️', 'unknown': '❔'}


def notify_text(data):
    it = data['items']
    lines = [f"{_ICON[it[k]['status']]} {it[k]['text']}" for k in ('us', 'vix', 'trial', 'night')]
    return '開盤前檢查：' + data['summary']['verdict'], '\n'.join(lines)


# ── Telegram push ────────────────────────────────────────────────────────────
# Bot token + chat id come from user env vars (setx), never from source/DB.
# Unset -> silently skipped, so the feature works with desktop toast only.

def _telegram_cfg():
    import os
    # strip(): a trailing space slipped into the token when it was first set
    return ((os.environ.get('TELEGRAM_BOT_TOKEN') or '').strip() or None,
            (os.environ.get('TELEGRAM_CHAT_ID') or '').strip() or None)


def notify_telegram(title, body):
    token, chat_id = _telegram_cfg()
    if not token or not chat_id:
        return False
    try:
        r = requests.post(f'https://api.telegram.org/bot{token}/sendMessage',
                          json={'chat_id': chat_id, 'text': f'{title}\n{body}'}, timeout=20)
        if not r.ok:
            # Don't log the URL/exception text: it contains the bot token.
            logger.warning('Telegram send failed: HTTP %s %s', r.status_code, r.text[:200])
        return r.ok
    except requests.RequestException as e:
        logger.warning('Telegram send failed: %s', e.__class__.__name__)
        return False
