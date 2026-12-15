"""Volatility Surface - Version 2

Adds to the original: 1/7/14/30/60-day expiries with strikes sized to each expiry
(+/-2 standard deviations from realized vol), options under 5 delta ignored, realized vol,
IV-RV, 25-delta risk reversal and butterfly, term structure, and CSV snapshot logging.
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
SD_RANGE = 2.0                    # strikes span +/- this many standard deviations, per expiry
                                  # (1 SD = realized vol * sqrt(days / 365))
FALLBACK_VOL = 0.20               # used for strike sizing only if realized vol can't be computed
MIN_DELTA = 0.05                  # ignore options under 5 delta
MAX_LINES = 95                    # IB allows ~100 simultaneous market data lines by default
RV_WINDOW = 20                    # realized vol lookback, in trading days
SNAPSHOT_EVERY = 60               # seconds between CSV snapshots

LOG_DIR = os.path.dirname(os.path.abspath(__file__))
METRICS_CSV = os.path.join(LOG_DIR, "vol_metrics.csv")       # one row per expiry per snapshot
SURFACE_CSV = os.path.join(LOG_DIR, "vol_surface_raw.csv")   # every contract per snapshot

ET = ZoneInfo("America/New_York")


class LiveSurfaceApp(EClient, EWrapper):

    def __init__(self, symbol=SYMBOL):
        EClient.__init__(self, self)
        self.symbol = symbol
        self.iv_dict = {}
        self.delta_dict = {}
        self.id_map = {}        # reqId -> (expiry, strike, right)
        self.exp_dte = {}       # expiry -> calendar days to expiry
        self.exp_sd = {}        # expiry -> one standard deviation, as a fraction of spot
        self.cd_strikes = {}    # reqId -> strikes listed for one expiry
        self.cd_done = {}
        self.expirations = []
        self.strikes = []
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
        # 10167 = "not subscribed, using delayed data" (expected without a live subscription)
        if errorCode not in [2104, 2106, 2158, 2188, 10167]:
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
        if reqId in self.cd_strikes:
            self.cd_strikes[reqId].append(contractDetails.contract.strike)
        else:
            self.underlying_conId = contractDetails.contract.conId
            self.resolved.set()

    def contractDetailsEnd(self, reqId):
        if reqId in self.cd_done:
            self.cd_done[reqId].set()

    def expiry_strikes(self, req_id, exp):
        """Blocking helper: the strikes that actually exist for one expiry.
        (reqSecDefOptParams gives the union across all expiries, which includes
        strikes that a given expiry doesn't list.)"""
        c = Contract()
        c.symbol = self.symbol
        c.secType = 'OPT'
        c.exchange = 'SMART'
        c.currency = 'USD'
        c.tradingClass = self.symbol
        c.multiplier = "100"
        c.lastTradeDateOrContractMonth = exp
        c.right = 'C'
        self.cd_strikes[req_id] = []
        self.cd_done[req_id] = threading.Event()
        self.reqContractDetails(req_id, c)
        self.cd_done[req_id].wait(timeout=20)
        return sorted(set(self.cd_strikes[req_id]))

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


def drop_low_delta(df):
    """Ignore options under MIN_DELTA. Options whose delta hasn't arrived yet are kept."""
    return df[~(df['Delta'].abs() < MIN_DELTA)]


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
                    'RR25': c25 - p25,                 # call minus put; < 0 means puts are richer (normal equity skew)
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


def sd_from_spot(strikes, spot, sd):
    """Distance of each strike from spot in standard deviations (log-moneyness / sd)."""
    return np.log(np.asarray(strikes, dtype=float) / spot) / sd


def pick_strikes(listed, spot, sd, n):
    """Up to n listed strikes, spread evenly across +/-SD_RANGE standard deviations."""
    strikes = np.array(sorted(listed), dtype=float)
    z = sd_from_spot(strikes, spot, sd)
    strikes, z = strikes[np.abs(z) <= SD_RANGE], z[np.abs(z) <= SD_RANGE]
    if len(strikes) <= n:
        return [float(s) for s in strikes]
    picks = {float(strikes[np.abs(z - t).argmin()]) for t in np.linspace(-SD_RANGE, SD_RANGE, n)}
    return sorted(picks)


def start_app(symbol=SYMBOL):
    app = LiveSurfaceApp(symbol)
    app.connect('127.0.0.1', PORT, clientId=CLIENT_ID)

    api_thread = threading.Thread(target=run_loop, args=(app,), daemon=True)
    api_thread.start()
    time.sleep(1)

    # Use live data if you have the subscription, otherwise fall back to delayed
    app.reqMarketDataType(3)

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

    app.reqSecDefOptParams(2, symbol, "", "STK", app.underlying_conId)
    if not app.chain_resolved.wait(timeout=5):
        raise RuntimeError(f"Could not load the option chain for {symbol}.")

    # Expiries: the nearest available to each target DTE. 0-day expiries are skipped
    # because their IVs blow up near the close and swamp the rest of the surface.
    today = datetime.now(ET).date()
    available = {e: days_to(e, today) for e in app.expirations if days_to(e, today) >= 1}
    target_exps = sorted({min(available, key=lambda e: abs(available[e] - t)) for t in TARGET_DTES})
    app.exp_dte = {e: available[e] for e in target_exps}

    # Strikes: sized to each expiry. One standard deviation = realized vol * sqrt(days / 365);
    # strikes are spread evenly across +/-SD_RANGE of those, from the strikes that expiry lists.
    vol = app.rv
    if pd.isna(vol):
        vol = FALLBACK_VOL
        print(f"Realized vol unavailable; sizing strikes with {vol:.0%} instead.")
    per_exp = (MAX_LINES - 1) // len(target_exps)   # keeps the total under MAX_LINES
    exp_strikes = {}
    print(f"Requesting {len(target_exps)} expiries, strikes within +/-{SD_RANGE:g} SD:")
    for i, exp in enumerate(target_exps):
        app.exp_sd[exp] = vol * np.sqrt(app.exp_dte[exp] / 365)
        listed = app.expiry_strikes(100 + i, exp) or app.strikes
        exp_strikes[exp] = pick_strikes(listed, spot, app.exp_sd[exp], per_exp)
        ks = exp_strikes[exp]
        print(f"  {exp} ({app.exp_dte[exp]:>2}d): 1 SD = {app.exp_sd[exp]:5.1%}  "
              f"{len(ks)} strikes, {ks[0]:g} to {ks[-1]:g}")
    print(f"Total option lines: {sum(len(k) for k in exp_strikes.values())} (limit {MAX_LINES})")

    req_id = 1000
    for exp in target_exps:
        for strike in exp_strikes[exp]:
            opt = Contract()
            opt.symbol = symbol
            opt.secType = 'OPT'
            opt.exchange = 'SMART'
            opt.currency = 'USD'
            opt.tradingClass = symbol
            opt.multiplier = "100"
            opt.lastTradeDateOrContractMonth = exp
            opt.strike = float(strike)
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


def sd_surface(df, app, n_points=41):
    """IV on a common grid of standard deviations from spot, one row per expiry.
    Each row is interpolated only between that expiry's own data points; anything
    beyond its outermost strikes stays NaN (empty), and expiries aren't blended."""
    sd_grid = np.linspace(-SD_RANGE, SD_RANGE, n_points)
    exps = sorted(df['Expiry'].unique(), key=lambda e: app.exp_dte[e])
    Z = np.full((len(exps), n_points), np.nan)
    for i, exp in enumerate(exps):
        g = df[df['Expiry'] == exp]
        if len(g) < 2:
            continue
        z = sd_from_spot(g['Strike'], app.spot_price, app.exp_sd[exp])
        order = np.argsort(z)
        Z[i] = np.interp(sd_grid, z[order], g['IV'].values[order], left=np.nan, right=np.nan)
    return sd_grid, exps, Z


def pts(x):
    """Format a vol difference in vol points, e.g. 0.043 -> '+4.3'."""
    return "n/a" if pd.isna(x) else f"{x * 100:+.1f}"


def pct(x):
    return "n/a" if pd.isna(x) else f"{x:.1%}"


def live_desktop_plot(app):
    plt.ion()
    fig = plt.figure(figsize=(16, 9))
    fig.canvas.manager.set_window_title("Jack Phillips - Volatility Surface (Version 2)")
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

    print(" ---  Jack Phillips Desktop Implied Volatility Surface (Version 2) Started ---")
    print(f"Logging snapshots every {SNAPSHOT_EVERY}s to:\n  {METRICS_CSV}\n  {SURFACE_CSV}")

    last_snapshot = 0
    last_snapshot_str = "none yet"
    try:
        while plt.fignum_exists(fig.number):
            df_all = surface_frame(app)
            df = drop_low_delta(df_all)   # metrics and charts ignore options under MIN_DELTA

            # Threshold for visualization
            if len(df) > 10:
                em = expiry_metrics(df, app.spot_price)
                summary = summary_metrics(em, app.rv)

                # Logging keeps running even while the display is locked.
                # The raw log still records every contract received, as before.
                if time.time() - last_snapshot >= SNAPSHOT_EVERY:
                    log_snapshot(df_all, em, app)
                    last_snapshot = time.time()
                    last_snapshot_str = time.strftime('%H:%M:%S')

                if not state.is_locked:
                    if summary:
                        stats_text.set_text(
                            f"Spot {app.spot_price:.2f} | {summary['bench_dte']}d ATM IV {pct(summary['atm_iv'])} | "
                            f"RV{RV_WINDOW} {pct(summary['rv'])} | IV-RV {pts(summary['iv_minus_rv'])} | "
                            f"25d RR {pts(summary['rr25'])} | Term slope {pts(summary['term_slope'])} | "
                            f"Logged {last_snapshot_str}")

                    sd_grid, exps, Z = sd_surface(df, app)
                    X, Y_idx = np.meshgrid(sd_grid, np.arange(len(exps)))

                    curr_elev, curr_azim = ax_3d.elev, ax_3d.azim

                    ax_3d.clear()
                    ax_3d.set_facecolor('#0b0d0f')
                    # Masked (empty) cells are left out rather than filled with copied values
                    ax_3d.plot_surface(X, Y_idx, np.ma.masked_invalid(Z), cmap='magma',
                                       vmin=np.nanmin(Z), vmax=np.nanmax(Z),
                                       edgecolor='white', lw=.1, alpha=.9)

                    ax_3d.set_yticks(np.arange(len(exps)))
                    ax_3d.set_yticklabels([f"{e[4:6]}/{e[6:]} ({app.exp_dte[e]}d)" for e in exps])
                    ax_3d.set_xlabel("Std devs from spot")
                    ax_3d.set_title(f"Volatility Surface | {time.strftime('%H:%M:%S')}", color='white')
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
