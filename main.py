"""
FOREX EMPIRE | SENTINEL — Web Dashboard Backend
FastAPI server that proxies OANDA data to the public frontend.
Polls every 15 seconds and caches — API token never exposed to browser.
"""

import os
import threading
import time
from datetime import datetime, timezone

import v20
from fastapi import FastAPI
from fastapi.responses import HTMLResponse, JSONResponse

app = FastAPI()

API_TOKEN  = os.environ.get("OANDA_TOKEN",   "b61ec6d25bd2b20e1e1d256caaadd475-9270f3572f66268e1b920b0c8f72ec0b")
ACCOUNT_ID = os.environ.get("OANDA_ACCOUNT", "101-001-38218980-001")
HOSTNAME   = os.environ.get("OANDA_HOST",    "api-fxpractice.oanda.com")
BOT_STATE  = os.environ.get("BOT_STATE",     r"C:\Users\pacep\Documents\ForexEmpire\bot_state.json")

PAIRS = [
    'EURUSD', 'GBPUSD', 'USDJPY', 'USDCAD', 'AUDUSD', 'NZDUSD', 'USDCHF',
    'EURJPY', 'GBPJPY', 'EURCAD', 'EURNZD', 'GBPNZD', 'CADJPY', 'AUDJPY',
]

_cache = {'error': 'Initializing...', 'last_updated': None}
_lock  = threading.Lock()


def _api():
    return v20.Context(hostname=HOSTNAME, token=API_TOKEN, port=443)

def pair_to_instrument(p): return p[:3] + '_' + p[3:]
def instrument_to_pair(i): return i.replace('_', '')


def fetch():
    try:
        api = _api()

        # ── Account ──────────────────────────────────────────────────────────
        resp = api.account.get(ACCOUNT_ID)
        acct = resp.body['account']
        nav     = float(acct.NAV)
        balance = float(acct.balance)
        upl     = float(acct.unrealizedPL)

        # ── Peak NAV / drawdown (from bot_state if available) ─────────────────
        peak_nav = nav
        try:
            import json
            with open(BOT_STATE) as f:
                state = json.load(f)
            peak_nav = max(float(state.get('peak_nav', nav)), nav)
        except Exception:
            pass
        drawdown_pct = (peak_nav - nav) / peak_nav * 100 if peak_nav > 0 else 0.0

        # ── Open trades ───────────────────────────────────────────────────────
        resp2  = api.trade.list_open(ACCOUNT_ID)
        trades = resp2.body.get('trades', [])
        open_trades = []

        # Fetch current prices for all open instruments at once
        price_map = {}
        if trades:
            instruments = ','.join(t.instrument for t in trades)
            try:
                pr = api.pricing.get(ACCOUNT_ID, instruments=instruments)
                for p in pr.body.get('prices', []):
                    mid = (float(p.bids[0].price) + float(p.asks[0].price)) / 2
                    price_map[p.instrument] = mid
            except Exception:
                pass

        for t in trades:
            pair    = instrument_to_pair(t.instrument)
            units   = int(t.currentUnits)
            entry   = float(t.price)
            current = price_map.get(t.instrument, entry)
            upl_t   = float(t.unrealizedPL)
            sl      = float(t.stopLossOrder.price) if hasattr(t, 'stopLossOrder') and t.stopLossOrder else 0.0

            try:
                days = (datetime.now(timezone.utc) - datetime.fromisoformat(
                    t.openTime.replace('Z', '+00:00'))).days
            except Exception:
                days = 0

            # Risk calculations
            pip_sz       = 0.01 if 'JPY' in pair else 0.0001
            pips_to_stop = abs(current - sl) / pip_sz if sl else 0
            price_move   = current - entry
            risk_usd     = 0.0
            r_mult       = 0.0
            if sl and abs(price_move) > 1e-8:
                rate      = upl_t / price_move
                risk_usd  = abs(current - sl) * abs(rate)
                init_risk = abs(entry - sl) * abs(rate)
                r_mult    = upl_t / init_risk if init_risk > 0.01 else 0.0

            open_trades.append({
                'pair':         pair,
                'direction':    'LONG' if units > 0 else 'SHORT',
                'entry':        round(entry,   3 if 'JPY' in pair else 5),
                'current':      round(current, 3 if 'JPY' in pair else 5),
                'stop':         round(sl,      3 if 'JPY' in pair else 5) if sl else None,
                'upl':          round(upl_t, 2),
                'days':         days,
                'pips_to_stop': round(pips_to_stop, 1),
                'risk_usd':     round(risk_usd, 2),
                'pct_nav':      round(risk_usd / nav * 100, 2) if nav > 0 else 0,
                'r_mult':       round(r_mult, 2),
            })

        # ── Momentum (H4) ─────────────────────────────────────────────────────
        momentum = []
        for pair in PAIRS[:12]:
            try:
                resp3 = api.instrument.candles(
                    instrument=pair_to_instrument(pair),
                    granularity='H4', count=13, price='M'
                )
                closes = [float(c.mid.c) for c in resp3.body['candles'] if c.complete]
                if len(closes) >= 11:
                    start = closes[-11]
                    end   = closes[-1]
                    mom   = (end - start) / start * 100 if start > 0 else 0
                    if abs(mom) > 0.05:
                        momentum.append({
                            'pair':      pair,
                            'momentum':  round(mom, 4),
                            'direction': 'LONG' if mom > 0 else 'SHORT',
                            'strength':  'STRONG' if abs(mom) > 0.3 else ('MODERATE' if abs(mom) > 0.1 else 'WEAK'),
                        })
            except Exception:
                continue
        momentum.sort(key=lambda x: abs(x['momentum']), reverse=True)

        with _lock:
            _cache.update({
                'nav':            round(nav, 2),
                'balance':        round(balance, 2),
                'unrealized_pl':  round(upl, 2),
                'drawdown_pct':   round(drawdown_pct, 2),
                'position_count': len(open_trades),
                'total_risk_usd': round(sum(t['risk_usd'] for t in open_trades), 2),
                'total_risk_pct': round(sum(t['pct_nav']  for t in open_trades), 2),
                'open_trades':    open_trades,
                'momentum':       momentum,
                'last_updated':   datetime.utcnow().isoformat() + 'Z',
                'error':          None,
            })

    except Exception as e:
        with _lock:
            _cache['error']        = str(e)
            _cache['last_updated'] = datetime.utcnow().isoformat() + 'Z'


def _poll():
    while True:
        fetch()
        time.sleep(15)

threading.Thread(target=_poll, daemon=True).start()


@app.get('/api/data')
def api_data():
    with _lock:
        return JSONResponse(dict(_cache))


@app.get('/', response_class=HTMLResponse)
def index():
    with open(os.path.join(os.path.dirname(__file__), 'index.html')) as f:
        return HTMLResponse(f.read())
