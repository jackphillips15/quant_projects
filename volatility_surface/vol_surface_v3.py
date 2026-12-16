"""SPY Volatility Surface - Version 3

Same chart as Version 2 (strikes on the x-axis, +/-6%). What changed:
  - the 25-delta risk reversal is now call minus put, the way desks quote it
  - labeled "delayed" instead of "live"
  - options under 1 delta are ignored, because they are worth pennies and their IV is noise
  - the longest expiry gets a few wider strikes, so its risk reversal is not blank
"""
import os
import threading
import time
from datetime import datetime
from zoneinfo import ZoneInfo
import pandas as pd
import numpy as np
import matplotlib.pyplot as plt
from mpl_toolkits.mplot3d import Axes3D  # noqa: F401  (registers the 3d projection)
from matplotlib.widgets import Button
from ibapi.client import EClient
from ibapi.wrapper import EWrapper
from ibapi.contract import Contract

plt.style.use('dark_background')

# ---------------------------------------------------------------- settings ---
SYMBOL = "SPY"
PORT = 7497
CLIENT_ID = 35
TARGET_DTES = [1, 7, 14, 30, 60]  # expiries to track, in calendar days (nearest available is used)
BENCHMARK_DTE = 30                # expiry used for the headline numbers
STRIKE_RANGE = 0.06               # strikes within +/-6% of spot (also what the 3D chart shows)
LONG_DTE = 45                     # expiries past this many days also get a few wider strikes...
LONG_STRIKE_RANGE = 0.10          # ...out to +/-10%, because their 25-delta options sit past 6%
MIN_DELTA = 0.01                  # ignore options under 1 delta
STRIKE_STEP = 5                   # only use strikes on this grid ($5 for SPY)
MAX_LINES = 95                    # IB allows ~100 simultaneous market data lines by default
RV_WINDOW = 20                    # realized vol lookback, in trading days
SNAPSHOT_EVERY = 60               # seconds between CSV snapshots

LOG_DIR = os.path.dirname(os.path.abspath(__file__))
METRICS_CSV = os.path.join(LOG_DIR, "vol_metrics_v3.csv")       # one row per expiry per snapshot
SURFACE_CSV = os.path.join(LOG_DIR, "vol_surface_raw_v3.csv")   # every contract per snapshot

ET = ZoneInfo("America/New_York")


class LiveSurfaceApp(EClient, EWrapper):

    def __init__(self, symbol=SYMBOL):
        EClient.__init__(self, self)
        self.symbol = symbol
        self.iv_dict = {}
        self.delta_dict = {}
        self.id_map = {}        # reqId -> (expiry, strike, right)
        self.exp_dte = {}       # expiry -> calendar days to expiry
        self.expirations = []
        self.strikes = []
        self.chart_range = (0, float('inf'))  # lowest and highest strike on the 3D chart
        self.spot_price = 0
        self.rv = np.nan
        self.underlying_conId = 0
        self.resolved = threading.Event()
        self.chain_resolved = threading.Event()
        self.hist_bars = {}
        self.hist_done = {}

    def connectAck(self):
        print("TWS Acknowledged Connection")

    def error(self, reqId, *args):
        # ibapi changed this signature between versions (newer ones add an
        # errorTime argument), so pull out the code and message by position.
        i = next(i for i, a in enumerate(args) if isinstance(a, str))
        errorCode, errorString = args[i - 1], args[i]
        # 2104/2106/2158 = "data farm OK" notices, 2188 = harmless historical-data notice,
        # 10167 / 10091 = "not subscribed, using delayed data" (expected without a live subscription)
        if errorCode not in [2104, 2106, 2158, 2188, 10091, 10167]:
            print(reqId, errorCode, errorString)

    def historicalData(self, reqId, bar):
        self.hist_bars.setdefault(reqId, []).append(bar.close)

    def historicalDataEnd(self, reqId, start, end):
        if reqId in self.hist_done:
            self.hist_done[reqId].set()

    def daily_closes(self, req_id, contract, duration):
        """Blocking helper: daily closing prices, oldest first."""
        self.hist_bars[req_id] = []
        self.hist_done[req_id] = threading.Event()
        self.reqHistoricalData(req_id, contract, "", duration, "1 day", "TRADES", 1, 1, False, [])
        self.hist_done[req_id].wait(timeout=15)
        return self.hist_bars[req_id]

    def contractDetails(self, reqId, contractDetails):
        self.underlying_conId = contractDetails.contract.conId
        self.resolved.set()

    def tickPrice(self, reqId, tickType, price, attrib):
        # 4 = last, 9 = close; 68 / 75 are the delayed-data equivalents
        if reqId == 999 and tickType in [4, 9, 68, 75] and price > 0:
            self.spot_price = price

    def securityDefinitionOptionParameter(self, reqId, exchange, underlyingConId, tradingClass, multiplier, expirations, strikes):
        # IB sends one chain per trading class; only keep the standard one (e.g. "SPY")
        if exchange == 'SMART' and tradingClass == self.symbol:
            self.expirations = sorted(list(expirations))
            self.strikes = sorted(list(strikes))
            self.chain_resolved.set()

    # NOTE: the method name is singular. With an "s" on the end, ibapi never calls it.
    def tickOptionComputation(self, reqId, tickType, tickAttrib, impliedVol, delta, optPrice, pvDividend, gamma, vega, theta, undPrice):
        # 13 = model option computation, 83 = delayed model option computation
        if tickType in [13, 83]:
            if impliedVol is not None and 0 < impliedVol < 5:
                self.iv_dict[reqId] = impliedVol
            if delta is not None and -1 <= delta <= 1:
                self.delta_dict[reqId] = delta


# ----------------------------------------------------------------- metrics ---

def realized_vol(closes, window=RV_WINDOW):
    """Annualized close-to-close realized volatility over the last `window` trading days."""
    if len(closes) < window + 1:
        return np.nan
    returns = np.diff(np.log(np.asarray(closes[-(window + 1):], dtype=float)))
    return float(np.std(returns, ddof=1) * np.sqrt(252))


def interp_at(x, y, x0):
    """Linear interpolation of y at x0; NaN if x0 is outside the data."""
    x = np.asarray(x, dtype=float)
    y = np.asarray(y, dtype=float)
    if len(x) < 2 or not (x.min() <= x0 <= x.max()):
        return np.nan
    order = np.argsort(x)
    return float(np.interp(x0, x[order], y[order]))


def surface_frame(app):
    """Current option data as a DataFrame: Expiry, DTE, Strike, Right, IV, Delta."""
    rows = []
    for rid, iv in list(app.iv_dict.items()):
        exp, strike, right = app.id_map[rid]
        rows.append({'Expiry': exp, 'DTE': app.exp_dte[exp], 'Strike': strike, 'Right': right,
                     'IV': iv, 'Delta': app.delta_dict.get(rid, np.nan)})
    return pd.DataFrame(rows, columns=['Expiry', 'DTE', 'Strike', 'Right', 'IV', 'Delta'])


def drop_pennies(df):
    """Remove options under MIN_DELTA. They're worth pennies, so their IV is noise, not a market view."""
    return df[df['Delta'].isna() | (df['Delta'].abs() >= MIN_DELTA)]


def expiry_metrics(df, spot):
    """Per-expiry ATM IV, 25-delta put/call IV, risk reversal and butterfly."""
    out = []
    for exp, g in df.groupby('Expiry'):
        atm = interp_at(g['Strike'], g['IV'], spot)
        puts = g[(g['Right'] == 'P') & g['Delta'].notna()]
        calls = g[(g['Right'] == 'C') & g['Delta'].notna()]
        p25 = interp_at(puts['Delta'], puts['IV'], -0.25)
        c25 = interp_at(calls['Delta'], calls['IV'], 0.25)
        out.append({'Expiry': exp, 'DTE': int(g['DTE'].iloc[0]), 'ATM_IV': atm,
                    'IV_25P': p25, 'IV_25C': c25,
                    'RR25': c25 - p25,                 # call minus put: < 0 means puts are richer than calls
                    'FLY25': (p25 + c25) / 2 - atm,    # > 0 means the wings are richer than ATM
                    'N': len(g)})
    return pd.DataFrame(out).sort_values('DTE').reset_index(drop=True)


def summary_metrics(em, rv):
    """Headline numbers from the expiry closest to BENCHMARK_DTE, plus term-structure slope."""
    valid = em.dropna(subset=['ATM_IV'])
    if valid.empty:
        return None
    bench = valid.iloc[(valid['DTE'] - BENCHMARK_DTE).abs().argmin()]
    # Term slope: longest-dated ATM IV minus the first expiry at least a week out
    # (1-day options are too noisy). > 0 is normal (contango), < 0 is stress (backwardation).
    term = valid[valid['DTE'] >= 7]
    slope = term['ATM_IV'].iloc[-1] - term['ATM_IV'].iloc[0] if len(term) >= 2 else np.nan
    return {'bench_exp': bench['Expiry'], 'bench_dte': int(bench['DTE']),
            'atm_iv': bench['ATM_IV'], 'rr25': bench['RR25'], 'fly25': bench['FLY25'],
            'rv': rv, 'iv_minus_rv': bench['ATM_IV'] - rv, 'term_slope': slope}


def market_open(now):
    return now.weekday() < 5 and (9, 30) <= (now.hour, now.minute) < (16, 0)


def append_csv(path, df):
    df.to_csv(path, mode='a', header=not os.path.exists(path), index=False)


def log_snapshot(df, em, app):
    now = datetime.now(ET)
    stamp = {'Timestamp': now.strftime('%Y-%m-%d %H:%M:%S'), 'MarketOpen': market_open(now),
             'Spot': app.spot_price}
    append_csv(METRICS_CSV, em.assign(**stamp, RV=app.rv)[list(stamp) + ['RV'] + list(em.columns)])
    append_csv(SURFACE_CSV, df.assign(**stamp)[list(stamp) + list(df.columns)])


# ------------------------------------------------------------------- setup ---

def run_loop(app):
    app.run()


def days_to(exp, today):
    return (datetime.strptime(exp, "%Y%m%d").date() - today).days


def start_app(symbol=SYMBOL):
    app = LiveSurfaceApp(symbol)
    app.connect('127.0.0.1', PORT, clientId=CLIENT_ID)

    api_thread = threading.Thread(target=run_loop, args=(app,), daemon=True)
    api_thread.start()
    time.sleep(1)

    # 4 = "delayed-frozen": live data if you have the subscription, otherwise delayed;
    # once the market closes, the last values instead of nothing. (Plain delayed, 3,
    # stops sending option IVs late in the evening.)
    app.reqMarketDataType(4)

    underlying = Contract()
    underlying.symbol = symbol
    underlying.secType = 'STK'
    underlying.exchange = 'SMART'
    underlying.currency = 'USD'

    app.reqContractDetails(1, underlying)
    if not app.resolved.wait(timeout=5):
        raise RuntimeError(f"Could not resolve contract details for {symbol}. Is TWS running with the API enabled on port {PORT}?")

    app.reqMktData(999, underlying, "", False, False, [])
    deadline = time.time() + 10
    while app.spot_price == 0 and time.time() < deadline:
        time.sleep(.1)

    # Daily closes: used for realized vol, and as the spot price if no tick arrived
    closes = app.daily_closes(3, underlying, "3 M")
    if app.spot_price == 0:
        # Outside market hours delayed data sends nothing, so use the last daily close instead
        if not closes:
            raise RuntimeError(f"No price received for {symbol}. Check your market data permissions in TWS.")
        print(f"No live/delayed tick for {symbol} (market closed?). Using last daily close.")
        app.spot_price = closes[-1]
    spot = app.spot_price
    app.rv = realized_vol(closes)
    print(f"{symbol} spot: {spot}   {RV_WINDOW}-day realized vol: {app.rv:.1%}")

    # The chain comes from IB's servers, not TWS, and can take several seconds
    # (especially overnight), so allow up to 30s
    print(f"Loading {symbol} option chain...")
    app.reqSecDefOptParams(2, symbol, "", "STK", app.underlying_conId)
    if not app.chain_resolved.wait(timeout=30):
        raise RuntimeError(f"Could not load the option chain for {symbol} (no reply from IB within 30s).")

    # Expiries: the nearest available to each target DTE. 0-day expiries are skipped
    # because their IVs blow up near the close and swamp the rest of the surface.
    today = datetime.now(ET).date()
    available = {e: days_to(e, today) for e in app.expirations if days_to(e, today) >= 1}
    target_exps = sorted({min(available, key=lambda e: abs(available[e] - t)) for t in TARGET_DTES})
    app.exp_dte = {e: available[e] for e in target_exps}

    # Strikes: evenly spaced across +/-STRIKE_RANGE, thinned to stay under the line limit
    lo, hi = spot * (1 - STRIKE_RANGE), spot * (1 + STRIKE_RANGE)
    target_strikes = [s for s in app.strikes if lo <= s <= hi and s % STRIKE_STEP == 0]
    # Wider strikes for the long-dated expiry only, on a $10 grid (see LONG_DTE above)
    far_lo, far_hi = spot * (1 - LONG_STRIKE_RANGE), spot * (1 + LONG_STRIKE_RANGE)
    far_strikes = [s for s in app.strikes
                   if (far_lo <= s < lo or hi < s <= far_hi) and s % (2 * STRIKE_STEP) == 0]
    long_exps = [e for e in target_exps if app.exp_dte[e] > LONG_DTE]
    per_exp = (MAX_LINES - len(far_strikes) * len(long_exps)) // len(target_exps)
    if len(target_strikes) > per_exp:
        keep = sorted(set(np.linspace(0, len(target_strikes) - 1, per_exp).round().astype(int)))
        target_strikes = [target_strikes[i] for i in keep]
    app.chart_range = (target_strikes[0], target_strikes[-1])
    print(f"Requesting {len(target_exps)} expiries "
          f"({', '.join(f'{e} ({app.exp_dte[e]}d)' for e in target_exps)}) x "
          f"{len(target_strikes)} strikes ({target_strikes[0]} to {target_strikes[-1]}), "
          f"plus {len(far_strikes) * len(long_exps)} wider strikes for the longest")

    req_id = 1000
    for exp in target_exps:
        for strike in sorted(target_strikes + (far_strikes if exp in long_exps else [])):
            opt = Contract()
            opt.symbol = symbol
            opt.secType = 'OPT'
            opt.exchange = 'SMART'
            opt.currency = 'USD'
            opt.tradingClass = symbol
            opt.multiplier = "100"
            opt.lastTradeDateOrContractMonth = exp
            opt.strike = strike
            opt.right = 'C' if strike >= spot else 'P'   # out-of-the-money side only
            app.id_map[req_id] = (exp, strike, opt.right)

            app.reqMktData(req_id, opt, "106", False, False, [])
            req_id += 1
            time.sleep(.1)
    return app


# -------------------------------------------------------------------- plot ---

class PlotState:

    def __init__(self):
        self.is_locked = False

    def toggle(self, event):
        self.is_locked = not self.is_locked
        btn_label.set_text("UNLOCK UPDATES" if self.is_locked else "LOCK UPDATES")
        plt.draw()


def pts(x):
    """Format a vol difference in vol points, e.g. 0.043 -> '+4.3'."""
    return "n/a" if pd.isna(x) else f"{x * 100:+.1f}"


def pct(x):
    return "n/a" if pd.isna(x) else f"{x:.1%}"


def live_desktop_plot(app):
    plt.ion()
    fig = plt.figure(figsize=(16, 9))
    fig.canvas.manager.set_window_title("Jack Phillips - SPY Volatility Surface, delayed (Version 3)")
    fig.patch.set_facecolor("#0b0d0f")

    gs = fig.add_gridspec(2, 3, left=.02, right=.97, top=.88, bottom=.12, wspace=.25, hspace=.4)
    ax_3d = fig.add_subplot(gs[:, :2], projection='3d')
    ax_skew = fig.add_subplot(gs[0, 2])
    ax_term = fig.add_subplot(gs[1, 2])
    stats_text = fig.text(.5, .95, "Waiting for data...", ha='center', color='white', fontsize=12, family='monospace')

    state = PlotState()
    ax_button = plt.axes([.42, .03, .12, .04])
    global btn_label
    btn = Button(ax_button, 'LOCK UPDATES', color='#1f2329', hovercolor='#2d333b')
    btn_label = btn.label
    btn_label.set_color('white')
    btn_label.set_fontsize(9)
    btn.on_clicked(state.toggle)

    print(" ---  Jack Phillips SPY Volatility Surface (Version 3) Started ---")
    print(f"Logging snapshots every {SNAPSHOT_EVERY}s to:\n  {METRICS_CSV}\n  {SURFACE_CSV}")

    last_snapshot = 0
    last_snapshot_str = "none yet"
    try:
        while plt.fignum_exists(fig.number):
            raw = surface_frame(app)   # every contract, kept for the raw CSV log
            df = drop_pennies(raw)     # what the numbers and charts use

            # Threshold for visualization
            if len(df) > 10:
                em = expiry_metrics(df, app.spot_price)
                summary = summary_metrics(em, app.rv)

                # Logging keeps running even while the display is locked
                if time.time() - last_snapshot >= SNAPSHOT_EVERY:
                    log_snapshot(raw, em, app)
                    last_snapshot = time.time()
                    last_snapshot_str = time.strftime('%H:%M:%S')

                if not state.is_locked:
                    if summary:
                        stats_text.set_text(
                            f"Spot {app.spot_price:.2f} | {summary['bench_dte']}d ATM IV {pct(summary['atm_iv'])} | "
                            f"RV{RV_WINDOW} {pct(summary['rv'])} | IV-RV {pts(summary['iv_minus_rv'])} | "
                            f"25d RR {pts(summary['rr25'])} | Term slope {pts(summary['term_slope'])} | "
                            f"Logged {last_snapshot_str}")

                    on_chart = df[df['Strike'].between(*app.chart_range)]
                    pivot = on_chart.pivot_table(index='Expiry', columns='Strike', values='IV').sort_index().sort_index(axis=1)
                    pivot = (pivot.interpolate(axis=1, limit_direction='both')
                                  .interpolate(axis=0, limit_direction='both'))

                    X, Y_idx = np.meshgrid(pivot.columns, np.arange(len(pivot.index)))
                    Z = pivot.values

                    curr_elev, curr_azim = ax_3d.elev, ax_3d.azim

                    ax_3d.clear()
                    ax_3d.set_facecolor('#0b0d0f')
                    ax_3d.plot_surface(X, Y_idx, Z, cmap='magma', edgecolor='white', lw=.1, alpha=.9)

                    ax_3d.set_yticks(np.arange(len(pivot.index)))
                    ax_3d.set_yticklabels([f"{e[4:6]}/{e[6:]} ({app.exp_dte[e]}d)" for e in pivot.index])
                    ax_3d.set_title(f"SPY Volatility Surface (delayed) | {time.strftime('%H:%M:%S')}", color='white')
                    ax_3d.view_init(elev=curr_elev, azim=curr_azim)

                    # Skew of the benchmark (~30 day) expiry, from the raw (un-interpolated) data
                    ax_skew.clear()
                    ax_skew.set_facecolor('#161b22')
                    if summary:
                        sk = df[df['Expiry'] == summary['bench_exp']].sort_values('Strike')
                        ax_skew.plot(sk['Strike'], sk['IV'] * 100, marker='o', color='#00f2ff')
                        ax_skew.set_title(f"SKEW {summary['bench_exp']} ({summary['bench_dte']}d) | "
                                          f"25d RR {pts(summary['rr25'])}", color='white')
                    ax_skew.axvline(x=app.spot_price, color='#ff3e3e', linestyle='--')
                    ax_skew.set_ylabel("IV (%)")

                    # Term structure: ATM IV by expiry vs realized vol
                    ax_term.clear()
                    ax_term.set_facecolor('#161b22')
                    ts = em.dropna(subset=['ATM_IV'])
                    ax_term.plot(ts['DTE'], ts['ATM_IV'] * 100, marker='o', color='#00f2ff', label='ATM IV')
                    if not pd.isna(app.rv):
                        ax_term.axhline(app.rv * 100, color='#ff3e3e', linestyle='--', label=f'RV{RV_WINDOW}')
                    ax_term.set_title("TERM STRUCTURE (ATM IV)", color='white')
                    ax_term.set_xlabel("Days to expiry")
                    ax_term.set_ylabel("IV (%)")
                    ax_term.legend(loc='best', fontsize=8, frameon=False)
            elif not state.is_locked:
                ax_3d.set_title(f"Waiting for implied vol data... {len(df)}/{len(app.id_map)} contracts "
                                f"(needs market hours)", color='white')

            plt.pause(.5)

    except KeyboardInterrupt:
        pass
    finally:
        app.disconnect()
        plt.close('all')


if __name__ == '__main__':
    app_instance = start_app()
    print("App Started")
    time.sleep(10)
    live_desktop_plot(app_instance)
