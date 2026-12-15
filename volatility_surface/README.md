# Volatility Surface

A 3D implied volatility surface for SPY options, built from Interactive Brokers TWS
market data and drawn with matplotlib. It works with delayed data (no paid options
subscription needed), which runs about 15 minutes behind.

| File | Description |
|---|---|
| `vol_surface_v1.py` | **Version 1.** The original surface: the next 6 expiries x strikes near spot, plus the front-expiry skew. |
| `vol_surface_v2.py` | **Version 2.** Expiries ~1/7/14/30/60 days out, strikes sized to each expiry, skew and term-structure metrics, realized vol and CSV logging. |

## Version 2 at a glance

- **Expiries:** the listed expiries nearest to 1, 7, 14, 30 and 60 days out (0-day expiries are skipped).
- **Strikes sized to each expiry:** +/-2 standard deviations, where 1 SD = 20-day realized vol x sqrt(days / 365),
  taken from the strikes that expiry actually lists. The total stays under IB's ~100 market data lines.
- **Options under 5 delta are ignored** in the metrics and charts.
- **3D surface:** x-axis is standard deviations from spot; empty edges are left empty, not filled with copied values.
- **Stats bar:**
  - **ATM IV** of the expiry nearest 30 days
  - **RV20**, 20-day close-to-close realized vol
  - **IV-RV**
  - **25d RR**, the 25-delta risk reversal, quoted **call minus put** (negative = puts richer, the normal equity skew)
  - **Term slope**, longest-dated ATM IV minus the ~7-day ATM IV
- **Panels:** ~30-day skew, and ATM IV term structure against realized vol.
- **Logging:** every 60 s, two CSVs are written next to the script. Both are git-ignored.
  - `vol_metrics.csv`: per-expiry metrics
  - `vol_surface_raw.csv`: every contract's IV and delta

Settings (expiries, SD range, delta cutoff, snapshot interval, client ID) are constants at the top of `vol_surface_v2.py`.

## Setup

1. **Python packages:**
   ```bash
   python -m pip install -r requirements.txt
   ```
2. **`ibapi`:** install it from Interactive Brokers' [TWS API download](https://interactivebrokers.github.io), not from PyPI,
   whose copy has historically been outdated. After running IB's installer:
   ```bash
   python -m pip install "<install folder>/source/pythonclient"
   ```
3. **TWS:**
   - log in
   - open File > Global Configuration > API > Settings
   - enable **ActiveX and Socket Clients**
   - set the socket port to **7497**

## Run

```bash
python vol_surface_v2.py
```

Stop it with Ctrl+C or by closing the chart window. Only one script can use client ID 35 at a time.

## Notes

- **Market hours:** outside them, delayed data sends no spot price, so the script falls back to the last daily close.
  Option IVs are then end-of-day values. For a changing surface, run it after about 10:00 AM ET.
- **What it does:** the scripts only request market data. They never place orders.
- **Disclaimer:** for education and research only, not investment advice.
