# Volatility Surface

A 3D implied volatility surface for SPY options, built from Interactive Brokers TWS
market data and drawn with matplotlib. It works with delayed data (no paid options
subscription needed), which runs about 15 minutes behind.

| File | Description |
|---|---|
| `vol_surface_v1.py` | **Version 1.** The original surface: the next 6 expiries x strikes near spot, plus the front-expiry skew. |
| `vol_surface_v2.py` | **Version 2.** Expiries ~1/7/14/30/60 days out, strikes sized to each expiry (+/-2 SD), skew and term-structure metrics, realized vol and CSV logging. |
| `vol_surface_v3.py` | **Version 3 (latest).** Version 2's metrics with a strike-based chart (+/-6%), a 1-delta filter and wider strikes for the longest expiry. |

## Version 3 at a glance

- **Same expiries and metrics as Version 2,** but the 3D chart has **strike** on the x-axis over **+/-6%** of spot
  ($5 strikes), instead of standard deviations.
- **Wider strikes for the long expiry:** expiries more than 45 days out also get strikes on a $10 grid out to **+/-10%**.
  Their 25-delta options sit past 6%, so this keeps their risk reversal from being blank. These extra strikes feed
  the metrics, not the 3D chart.
- **Options under 1 delta are ignored.** They're worth pennies, so their IV is noise.
- **Labelled "delayed".**
- **Separate logs:** it writes to `vol_metrics_v3.csv` and `vol_surface_raw_v3.csv`, so they don't mix with Version 2's.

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

Settings (expiries, SD or strike range, delta cutoff, snapshot interval, client ID) are constants at the top of each script.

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
python vol_surface_v3.py
```

Swap in `vol_surface_v1.py` or `vol_surface_v2.py` to run an earlier version.

Stop it with Ctrl+C or by closing the chart window. Only one script can use client ID 35 at a time.

## Notes

- **Market hours:** outside them, delayed data sends no spot price, so the script falls back to the last daily close.
  Option IVs are then end-of-day values. For a changing surface, run it after about 10:00 AM ET.
- **What it does:** the scripts only request market data. They never place orders.
- **Disclaimer:** for education and research only, not investment advice.
