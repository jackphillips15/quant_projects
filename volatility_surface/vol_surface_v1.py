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


class LiveSurfaceApp(EClient, EWrapper):

    def __init__(self, symbol="SPY"):
        EClient.__init__(self, self)
        self.symbol = symbol
        self.iv_dict = {}
        self.id_map = {}
        self.expirations = []
        self.strikes = []
        self.spot_price = 0
        self.underlying_conId = 0
        self.resolved = threading.Event()
        self.chain_resolved = threading.Event()
        self.hist_close = 0
        self.hist_done = threading.Event()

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
        self.hist_close = bar.close  # bars arrive oldest first, so this ends on the latest close

    def historicalDataEnd(self, reqId, start, end):
        self.hist_done.set()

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
        if tickType in [13, 83] and impliedVol is not None and 0 < impliedVol < 5:
            self.iv_dict[reqId] = impliedVol


def run_loop(app):
    app.run()


def start_app(symbol="SPY"):
    app = LiveSurfaceApp(symbol)
    app.connect('127.0.0.1', 7497, clientId=35)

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
        raise RuntimeError(f"Could not resolve contract details for {symbol}. Is TWS running with the API enabled on port 7497?")

    app.reqMktData(999, underlying, "", False, False, [])
    deadline = time.time() + 10
    while app.spot_price == 0 and time.time() < deadline:
        time.sleep(.1)
    if app.spot_price == 0:
        # Outside market hours delayed data sends nothing, so use the last daily close instead
        print(f"No live/delayed tick for {symbol} (market closed?). Using last daily close.")
        app.reqHistoricalData(3, underlying, "", "5 D", "1 day", "TRADES", 1, 1, False, [])
        app.hist_done.wait(timeout=10)
        if app.hist_close == 0:
            raise RuntimeError(f"No price received for {symbol}. Check your market data permissions in TWS.")
        app.spot_price = app.hist_close
    spot = app.spot_price
    print(f"{symbol} spot: {spot}")

    app.reqSecDefOptParams(2, symbol, "", "STK", app.underlying_conId)
    if not app.chain_resolved.wait(timeout=5):
        raise RuntimeError(f"Could not load the option chain for {symbol}.")

    # After the 4pm ET close, today's expiry is dead and its IVs are garbage, so skip it
    now_et = datetime.now(ZoneInfo("America/New_York"))
    today = now_et.strftime("%Y%m%d")
    if now_et.hour >= 16:
        target_exps = [e for e in app.expirations if e > today][:6]
    else:
        target_exps = [e for e in app.expirations if e >= today][:6]
    target_strikes = [s for s in app.strikes if spot * .98 <= s <= spot * 1.02]

    # IB allows ~100 simultaneous market data lines by default; keep the strikes
    # closest to spot so the total stays under that limit
    max_per_exp = 95 // len(target_exps)
    target_strikes = sorted(sorted(target_strikes, key=lambda s: abs(s - spot))[:max_per_exp])
    print(f"Requesting {len(target_exps)} expiries x {len(target_strikes)} strikes "
          f"({target_strikes[0]} to {target_strikes[-1]})")

    req_id = 1000
    for exp in target_exps:
        for strike in target_strikes:
            opt = Contract()
            opt.symbol = symbol
            opt.secType = 'OPT'
            opt.exchange = 'SMART'
            opt.currency = 'USD'
            opt.tradingClass = symbol
            opt.multiplier = "100"
            opt.lastTradeDateOrContractMonth = exp
            opt.strike = strike
            opt.right = 'C' if strike >= spot else 'P'
            app.id_map[req_id] = (exp, strike)

            app.reqMktData(req_id, opt, "106", False, False, [])
            req_id += 1
            time.sleep(.1)
    return app


class PlotState:

    def __init__(self):
        self.is_locked = False

    def toggle(self, event):
        self.is_locked = not self.is_locked
        btn_label.set_text("UNLOCK UPDATES" if self.is_locked else "LOCK UPDATES")
        plt.draw()


def live_desktop_plot(app):
    plt.ion()
    fig = plt.figure(figsize=(16, 9))
    fig.canvas.manager.set_window_title("Jack Phillips - Live Volatility Surface")
    fig.patch.set_facecolor("#0b0d0f")

    ax_3d = plt.subplot2grid((1, 3), (0, 0), colspan=2, projection='3d')
    ax_skew = plt.subplot2grid((1, 3), (0, 2))

    state = PlotState()
    ax_button = plt.axes([.42, .03, .12, .04])
    global btn_label
    btn = Button(ax_button, 'LOCK UPDATES', color='#1f2329', hovercolor='#2d333b')
    btn_label = btn.label
    btn_label.set_color('white')
    btn_label.set_fontsize(9)
    btn.on_clicked(state.toggle)

    print(" ---  Jack Phillips Desktop Live Implied Volatility Surface Started ---")

    try:
        while True:
            if not state.is_locked:
                current_data = []
                req_ids = list(app.iv_dict.keys())
                for rid in req_ids:
                    iv = app.iv_dict[rid]
                    exp, strike = app.id_map[rid]
                    current_data.append({'Expiry': exp, 'Strike': strike, 'IV': iv})

                # Threshold for visualization
                if len(current_data) > 10:
                    df = pd.DataFrame(current_data)
                    pivot = df.pivot_table(index='Expiry', columns='Strike', values='IV').sort_index().sort_index(axis=1)
                    pivot = pivot.interpolate(method='linear', axis=0).bfill().ffill()

                    X, Y_idx = np.meshgrid(pivot.columns, np.arange(len(pivot.index)))
                    Z = pivot.values

                    curr_elev, curr_azim = ax_3d.elev, ax_3d.azim

                    ax_3d.clear()
                    ax_3d.set_facecolor('#0b0d0f')
                    ax_3d.plot_surface(X, Y_idx, Z, cmap='magma', edgecolor='white', lw=.1, alpha=.9)

                    ax_3d.set_yticks(np.arange(len(pivot.index)))
                    ax_3d.set_yticklabels(pivot.index)
                    ax_3d.set_title(f"Live Volatility Surface | {time.strftime('%H:%M:%S')}", color='white')
                    ax_3d.view_init(elev=curr_elev, azim=curr_azim)

                    ax_skew.clear()
                    ax_skew.set_facecolor('#161b22')
                    nearest_exp = pivot.index[0]
                    skew_data = pivot.iloc[0]
                    ax_skew.set_title(f"FRONT-MONTH SKEW {nearest_exp}", color='white')
                    ax_skew.axvline(x=app.spot_price, color='#ff3e3e', linestyle='--')
                    ax_skew.plot(skew_data.index, skew_data.values, marker='o', color='#00f2ff')
                else:
                    ax_3d.set_title(f"Waiting for implied vol data... {len(current_data)}/{len(app.id_map)} contracts "
                                    f"(needs market hours)", color='white')

            plt.pause(.5)

    except KeyboardInterrupt:
        app.disconnect()
        plt.close()


if __name__ == '__main__':
    app_instance = start_app()
    print("App Started")
    time.sleep(10)
    live_desktop_plot(app_instance)
