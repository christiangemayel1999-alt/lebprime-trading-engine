# VSS3 pieces on the V1 LebPrime zones

Branch `feat/vss3-zones-v1`. Five VSS3 rules added to the V1 LebPrime engine (`services/indicator_lab/lebprime_engine.py`,
Live broker model), each behind its own engine parameter. The engine defaults are **off** (Indicator Lab, research and
every other user of the engine are unchanged); the V1 bot (`LebPrimeLiveService._parameters`) turns all five **on**
unless `lebprime_v3_4_0.parameters` sets them. All five off = the V1 engine exactly as on main (unit test with a
fingerprint of every zone, order level, event and result taken from main 4e0e2be).

## Switches (lebprime_v3_4_0.parameters)

| parameter | V1 bot default | engine default | what it does |
|---|---|---|---|
| `vss3_far_edge_sl` | true | false | stop = zone far edge - / + VSS3 buffer, instead of the first swing after the zone + LebPrime buffer |
| `vss3_width_clamp_atr` | 1.0 | 0 (off) | the order zone is no wider than 1 x ATR(20) of the candidate candle, shrunk equally from both sides; entry at the new near edge |
| `vss3_min_zone_age_bars` | 10 | 0 (off) | the LIMIT is sent only when the candle opens >= 10 x TF after the candidate candle opened (time, like VSS3); a close beyond the far edge while waiting cancels the zone |
| `vss3_type_b_zones` | true | false | extra "first of 4" zones: 4 same-direction candles after an opposite candle; zone = 1st candle's low up 0.033 % (buy) / high down 0.033 % (sell); LIMIT only on the 4th candle, only if it closes completely beyond the zone by >= 0.15 % |
| `vss3_flips` | true | false | after a trade is stopped at its first stop (SL_HIT, stop never moved), the first candle completely beyond the zone that closes >= 0.10 % past it places the opposite LIMIT at the zone's far edge, stop beyond the other edge + VSS3 buffer; a body back inside first ends the watch; flips do not flip again |

Settings next to them: `vss3_type_b_width_pct` 0.033, `vss3_type_b_min_dist_pct` 0.15, `vss3_flip_dist_pct` 0.10, and the VSS3 stop
buffers `vss3_gold_buffer` 2.0, `vss3_silver_buffer` 0.048, `vss3_us30_buffer` 20, `vss3_nas_buffer` 20, `vss3_wti_buffer` 0.14,
`vss3_forex_buffer` 0.00045. Gold $2 and US30/NAS 20 points are VSS3's own; silver, WTI and EURUSD are gold's $2 scaled by the
symbol's typical M15 ATR(20) 2020-26 ($2 = 0.735 x gold's median ATR), the same values the 13 Dec VSS3-on-LebPrime study used.

Unchanged: fixed broker SL on touch, trail from +1R at 1 ATR(14) behind the best price, no TP, no partial close, Entry 1 only,
risk sizing, the 30-pip minimum stop, the gateway allow-list, rollover / weekend guards, spread check. Type B and flip zones are
extra orders: they are not LebPrime chart zones (no overlap check or capacity slot), they go to the broker like any LIMIT and
are cancelled like any LIMIT (close beyond the far edge, 500-candle window, rollover / weekend guards).

## Replay check, 30 Nov - 11 Dec 2026 (sandbox, V1 engine on this branch, 6 symbols x M1-M45)

Workspace `/var/lib/lebprime/research/v1vss3` (engine_v1.py, cmp.py, rep.py), tables `/var/lib/lebprime/reports/v1vss3/`.
TF candles from the MT5 M1 store (M45 = live aggregate_m45), live bootstrap (300 warm-up + 500-candle window), V1 live config.
Reference = the study's rules (lp_vss.py `mod()`, the VSS3 replica `nsim._run` for type B, `flip_print` for flips) on the same candles.

| sym | tf | LP zones | LP match | LP % | type B | B match | B % | flips | flip match | flip/stops % |
|---|---|---|---|---|---|---|---|---|---|---|
| XAUUSD | M1 | 150 | 150 | 100.00 | 223 | 223 | 100.00 | 72 | 72 | 100.00 |
| XAUUSD | M3 | 62 | 61 | 98.40 | 186 | 186 | 100.00 | 39 | 39 | 100.00 |
| XAUUSD | M5 | 37 | 35 | 94.60 | 155 | 155 | 100.00 | 21 | 21 | 100.00 |
| XAUUSD | M15 | 14 | 13 | 92.90 | 53 | 53 | 100.00 | 5 | 5 | 100.00 |
| XAUUSD | M30 | 5 | 5 | 100.00 | 25 | 25 | 100.00 | 1 | 1 | 100.00 |
| XAUUSD | M45 | 1 | 1 | 100.00 | 16 | 16 | 100.00 | 0 | 0 | 100.00 |
| XAGUSD | M1 | 163 | 161 | 98.80 | 554 | 554 | 100.00 | 186 | 186 | 100.00 |
| XAGUSD | M3 | 63 | 63 | 100.00 | 263 | 263 | 100.00 | 51 | 51 | 100.00 |
| XAGUSD | M5 | 45 | 43 | 95.60 | 163 | 163 | 100.00 | 25 | 25 | 100.00 |
| XAGUSD | M15 | 12 | 12 | 100.00 | 51 | 51 | 100.00 | 7 | 7 | 100.00 |
| XAGUSD | M30 | 6 | 6 | 100.00 | 23 | 23 | 100.00 | 3 | 3 | 100.00 |
| XAGUSD | M45 | 2 | 2 | 100.00 | 14 | 14 | 100.00 | 1 | 1 | 100.00 |
| US30 | M1 | 110 | 110 | 100.00 | 40 | 40 | 100.00 | 23 | 23 | 100.00 |
| US30 | M3 | 35 | 35 | 100.00 | 47 | 47 | 100.00 | 15 | 15 | 100.00 |
| US30 | M5 | 31 | 31 | 100.00 | 53 | 53 | 100.00 | 8 | 8 | 100.00 |
| US30 | M15 | 7 | 7 | 100.00 | 31 | 31 | 100.00 | 3 | 3 | 100.00 |
| US30 | M30 | 7 | 6 | 85.70 | 23 | 23 | 100.00 | 3 | 3 | 100.00 |
| US30 | M45 | 3 | 3 | 100.00 | 16 | 16 | 100.00 | 2 | 2 | 100.00 |
| USTEC | M1 | 158 | 158 | 100.00 | 199 | 199 | 100.00 | 84 | 84 | 100.00 |
| USTEC | M3 | 50 | 50 | 100.00 | 175 | 175 | 100.00 | 42 | 42 | 100.00 |
| USTEC | M5 | 35 | 31 | 88.60 | 123 | 123 | 100.00 | 23 | 23 | 100.00 |
| USTEC | M15 | 15 | 14 | 93.30 | 58 | 58 | 100.00 | 4 | 4 | 100.00 |
| USTEC | M30 | 4 | 4 | 100.00 | 30 | 30 | 100.00 | 1 | 1 | 100.00 |
| USTEC | M45 | 3 | 3 | 100.00 | 14 | 14 | 100.00 | 0 | 0 | 100.00 |
| WTI | M1 | 136 | 134 | 98.50 | 308 | 308 | 100.00 | 168 | 168 | 100.00 |
| WTI | M3 | 60 | 60 | 100.00 | 215 | 215 | 100.00 | 73 | 73 | 100.00 |
| WTI | M5 | 34 | 33 | 97.10 | 144 | 144 | 100.00 | 47 | 47 | 100.00 |
| WTI | M15 | 13 | 13 | 100.00 | 52 | 52 | 100.00 | 5 | 5 | 100.00 |
| WTI | M30 | 8 | 8 | 100.00 | 25 | 25 | 100.00 | 4 | 4 | 100.00 |
| WTI | M45 | 5 | 5 | 100.00 | 19 | 19 | 100.00 | 2 | 2 | 100.00 |
| EURUSD | M1 | 58 | 58 | 100.00 | 5 | 5 | 100.00 | 4 | 4 | 100.00 |
| EURUSD | M3 | 33 | 33 | 100.00 | 3 | 3 | 100.00 | 7 | 7 | 100.00 |
| EURUSD | M5 | 26 | 26 | 100.00 | 5 | 5 | 100.00 | 8 | 8 | 100.00 |
| EURUSD | M15 | 7 | 7 | 100.00 | 5 | 5 | 100.00 | 2 | 2 | 100.00 |
| EURUSD | M30 | 5 | 5 | 100.00 | 12 | 12 | 100.00 | 3 | 3 | 100.00 |
| EURUSD | M45 | 5 | 5 | 100.00 | 10 | 10 | 100.00 | 2 | 2 | 100.00 |
| ALL |  | 1,408 | 1,391 | 98.79 | 3,338 | 3,338 | 100.00 | 944 | 944 | 100.00 |

- LebPrime zones: all 1,368 placed by both have identical entry, stop and placement candle. 17 differ only because the study takes
  the zone's end from the plain engine's own trade: 7 the plain engine filled and closed before the zone was 10 candles old (study
  drops them, V1 places them at age 10), 10 were broken (close beyond the far edge) while waiting (V1 cancels, study still placed them).
- Type B: 3,338 / 3,338 identical (time, side, entry, stop). The replica also drops a type B print when a VSS3 type A zone printed
  the same side within 1 candle at about the same price; that dedupe is not in V1 (no type A zones) and would remove 4 of 3,338.
- Flips: from the engine's own first-stop exits, 944 / 944 flips identical (time, side, entry, stop), and none of the other 1,331
  stops flips in either. The study triggered flips from its M1 harness exits (2,222 first stops vs the engine's 2,275 here).

## Trades, 30 Nov - 11 Dec 2026 (no look-ahead, V1 trail on M1 bid/ask, broker SL on touch, V1 30-pip min stop applied)

Costs: real M1 bar spread + commission $7/lot RT gold, silver, WTI, EURUSD, $0.70/lot US30, USTEC.

All five on, before costs:

| sym | trades | win % | net R | avg win | avg loss | buys | buy R | sells | sell R |
|---|---|---|---|---|---|---|---|---|---|
| XAUUSD | 876 | 35.05 | -91.53 | 1.47 | -0.95 | 407 | -0.02 | 469 | -91.52 |
| XAGUSD | 3 | 66.67 | 4.03 | 2.52 | -1.00 | 2 | 5.03 | 1 | -1.00 |
| US30 | 350 | 39.14 | -14.27 | 1.39 | -0.96 | 169 | -25.14 | 181 | 10.87 |
| USTEC | 849 | 41.58 | 79.83 | 1.59 | -0.97 | 400 | 17.85 | 449 | 61.98 |
| WTI | 23 | 39.13 | -3.31 | 1.19 | -1.00 | 9 | -1.95 | 14 | -1.35 |
| ALL | 2,101 | 38.46 | -25.24 | 1.51 | -0.96 | 987 | -4.22 | 1,114 | -21.02 |

All five on, after costs:

| sym | trades | win % | net R | avg win | avg loss | buys | buy R | sells | sell R |
|---|---|---|---|---|---|---|---|---|---|
| XAUUSD | 873 | 34.14 | -117.65 | 1.47 | -0.97 | 404 | -12.32 | 469 | -105.33 |
| XAGUSD | 3 | 66.67 | 4.02 | 2.51 | -1.00 | 2 | 5.03 | 1 | -1.00 |
| US30 | 347 | 38.62 | -26.86 | 1.36 | -0.98 | 166 | -33.25 | 181 | 6.39 |
| USTEC | 843 | 40.57 | 42.71 | 1.58 | -0.99 | 394 | -1.17 | 449 | 43.89 |
| WTI | 22 | 36.36 | -6.99 | 0.90 | -1.02 | 8 | -5.16 | 14 | -1.83 |
| ALL | 2,088 | 37.55 | -104.76 | 1.50 | -0.98 | 974 | -46.87 | 1,114 | -57.89 |

V1 today (all off), before costs:

| sym | trades | win % | net R | avg win | avg loss | buys | buy R | sells | sell R |
|---|---|---|---|---|---|---|---|---|---|
| XAUUSD | 145 | 40.00 | -15.99 | 1.17 | -0.96 | 73 | -10.30 | 72 | -5.69 |
| XAGUSD | 24 | 37.50 | -5.50 | 1.06 | -1.00 | 9 | 3.13 | 15 | -8.63 |
| US30 | 149 | 49.66 | 5.25 | 1.06 | -0.98 | 71 | -10.94 | 78 | 16.19 |
| USTEC | 222 | 50.00 | 23.51 | 1.19 | -0.98 | 101 | 10.32 | 121 | 13.20 |
| WTI | 46 | 47.83 | -0.95 | 1.02 | -0.97 | 19 | -5.75 | 27 | 4.80 |
| ALL | 586 | 46.76 | 6.33 | 1.13 | -0.98 | 273 | -13.54 | 313 | 19.87 |

V1 today (all off), after costs:

| sym | trades | win % | net R | avg win | avg loss | buys | buy R | sells | sell R |
|---|---|---|---|---|---|---|---|---|---|
| XAUUSD | 145 | 40.00 | -18.57 | 1.14 | -0.98 | 73 | -11.62 | 72 | -6.94 |
| XAGUSD | 23 | 34.78 | -6.12 | 1.12 | -1.00 | 8 | 2.73 | 15 | -8.85 |
| US30 | 147 | 48.98 | 0.72 | 1.04 | -0.99 | 69 | -13.52 | 78 | 14.23 |
| USTEC | 220 | 49.55 | 14.95 | 1.16 | -1.01 | 99 | 6.91 | 121 | 8.04 |
| WTI | 46 | 45.65 | -4.68 | 0.96 | -0.99 | 19 | -6.19 | 27 | 1.51 |
| ALL | 581 | 46.13 | -13.71 | 1.11 | -0.99 | 268 | -21.70 | 313 | 7.99 |

Each piece alone:

| variant | trades | win % | net R before | net R after costs | fills blocked by V1 min SL | their R before |
|---|---|---|---|---|---|---|
| off | 586 | 46.80 | 6.30 | -13.70 | 519 | -66.90 |
| sl | 591 | 45.00 | 5.30 | -22.10 | 511 | -48.20 |
| clamp | 582 | 45.90 | 0.40 | -17.80 | 522 | -64.50 |
| age | 568 | 46.80 | 0.90 | -18.40 | 504 | -63.20 |
| typeb | 1,798 | 38.90 | 5.30 | -53.70 | 2,076 | -81.00 |
| flips | 728 | 46.80 | 3.20 | -26.10 | 715 | -56.30 |
| all | 2,101 | 38.50 | -25.20 | -104.80 | 2,583 | -11.60 |

The 30-pip minimum stop conflicts with the VSS3 stops on silver, WTI and EURUSD (stop about 0.06 silver, 0.17 WTI, 0.0008 EURUSD
vs minimum 0.30 / 0.30 / 0.0030): almost all of their VSS3 orders are refused, as V1 already refuses all EURUSD and most silver /
WTI zones today. Without the minimum (`/var/lib/lebprime/reports/v1vss3/TABLES_NO_MINSL.md`) all five on is -36.8R before and
-760.5R after costs (silver -508R, WTI -114R after costs). The rule is kept.

---

# Gold M30/M45/H1: V1 set up like the VSS3 variant that was positive after costs (13 Dec 2026, evening)

Christian, 13 Dec 20:23 UTC: "Make the V1 the closer to vss3 that made profit".

## Which VSS3 variant made the profit
The corrected gold 2020-26 replica tests (`reports/vss3_livetrail_2020_2026`, gap-fill fix and bad-print filter applied) had only one
group of cells positive after costs: **L1 on M30 / M45 / H1** (M30 +73R, M45 +199R, H1 +158R; with NFP/CPI/FOMC +-30 min removed
+140 / +183 / +363R). L1 is:
- zones: VSS3 **type A** (the replica's default zone), **type B** ("first of 4") and **flips** of both; LIMIT at the near edge;
  SL = far edge +- $2. No LebPrime zones.
- initial stop: VSS3 **candle close** (a close beyond the SL with at least half the body beyond, exit at that close); no broker stop.
- exit: the V1 trail (from +1R, best high/low - 1 x ATR14, moved at the candle close only if beyond the close; a broker stop once
  moved); no TP, no partial close.
- LIMITs never expire: a LIMIT waits until price comes back, however long that takes.

## What this branch adds for it
| parameter | engine default | in the gold config | rule |
|---|---|---|---|
| `vss3_type_a_zones` | false | true | type A zones, a port of the replica's zone code (vss3match `nsim._run`, "A" settings): 4 momentum candles in a row (body >= 0.5 x 20-candle average body), zone = the candle 5 back, clamped to 1 x ATR(20) around its middle, overlapping same-side zones merged every candle, LIMIT once the zone is 10 candles old and a candle prints wholly beyond it, closing >= `vss3_type_a_min_dist_pct` (0.15) % away. Unit test: the LIMITs equal the replica's prints exactly on two random walks (gold M30, US30 H1) |
| `vss3_close_stop` | false | true | with the Trail exit, the first stop acts at the candle close (half the body beyond, exit at that close) until the trail moves it; the broker holds an emergency stop `hard_stop_beyond_r` x risk beyond the SL |
| `hard_stop_beyond_r` | 1.0 | 1.0 | existing parameter, now also used by `vss3_close_stop` (0 = no broker stop at all, as in the replica) |
| `vss3_lebprime_zones` | true | false | false = the LebPrime zones place no LIMITs; only the VSS3 zones trade |
| timeframe `H1` | | on | added to the V1 timeframes (`services/lebprime_live/timeframes.py`; the service now counts H1 as 60 minutes) |

The ready-to-merge config is `deploy/lebprime_v3_4_0.vss3_gold.json`: XAUUSD only, M30/M45/H1 only (the other five symbols are listed
under `_symbols_off`, not deleted), the switches above plus type B, flips, far-edge SL with the $2 gold buffer, and the unchanged V1
trail. **News blackout: V1 has none** (no NFP/CPI/FOMC filter anywhere in the V1 code); it is not built here, the tables show the
no-news numbers only as a what-if.

## Replay 15 Jan 2020 - 11 Dec 2026 (sandbox, V1 engine on this branch, gold M30/M45/H1)
Method: the V1 engine runs on M30/M45/H1 candles built from true-UTC M1 (the replica's data; 14 bad prints dropped, including
26 Mar 2020 07:23). Its LIMITs, with the times it places and cancels them, are replayed on M1 bid/ask: fills on the ask for buys,
the candle-close stop at the TF close from the candle after the fill (as the V1 engine does), the trail at TF closes, broker stops
on touch (gaps exit at the open). No look-ahead. R = planned risk |LIMIT - SL|. Costs: M1 spread, $0.07/oz commission, swap
long -0.67 / short +0.28 $/oz a night (Wednesday x3).

Scripts: `/var/lib/lebprime/research/v1vss3/{prep2,engine_v1,trades2,rep2,repl_sum,gap}.py`; tables `rep2/TABLES.md`, `rep2/REPLICA.md`.

### The gold config as V1 would trade it (1R emergency stop, $3 minimum stop, V1 rollover and weekend rules)
| Year | trades | win % | net R before | net R after costs | avg win / avg loss R | BUY n / win % / R before / after | SELL n / win % / R before / after | max DD R after |
|---|---|---|---|---|---|---|---|---|
| 2020 | 284 | 50.0% | +6.4 | -3.1 | +1.17 / -1.12 | 177 / 46% / +2.2 / -5.4 | 107 / 56% / +4.2 / +2.3 | 31.8 |
| 2021 | 281 | 55.9% | +22.9 | +9.2 | +1.27 / -1.42 | 152 / 58% / +40.8 / +31.4 | 129 / 53% / -17.8 / -22.2 | 41.2 |
| 2022 | 367 | 57.2% | +27.8 | +17.9 | +1.13 / -1.33 | 187 / 55% / +13.8 / +5.4 | 180 / 60% / +13.9 / +12.5 | 31.0 |
| 2023 | 289 | 43.9% | -62.8 | -70.5 | +1.24 / -1.36 | 153 / 44% / -1.7 / -8.7 | 136 / 43% / -61.1 / -61.8 | 83.9 |
| 2024 | 342 | 50.9% | -14.4 | -22.9 | +1.19 / -1.32 | 192 / 49% / -0.6 / -8.9 | 150 / 53% / -13.8 / -14.0 | 52.6 |
| 2025 | 1305 | 37.2% | -23.3 | -120.9 | +2.78 / -1.67 | 666 / 42% / +257.8 / +181.3 | 639 / 32% / -281.2 / -302.2 | 205.0 |
| 2026 | 1327 | 30.4% | -175.3 | -222.8 | +3.77 / -1.83 | 656 / 31% / -39.1 / -58.3 | 671 / 30% / -136.2 / -164.5 | 287.7 |
| **All** | 4195 | 40.5% | **-218.7** | **-413.2** | +2.26 / -1.62 | 2183 / 42% / +273.3 / +136.8 | 2012 / 39% / -492.0 / -550.0 | 525.9 |

By TF, before -> after costs: M30 +41 -> -53 (1,971 trades), M45 -85 -> -148 (1,287), H1 -174 -> -212 (937). Without NFP/CPI/FOMC
fills: -154 -> -339. 30 Nov - 11 Dec: 56 trades, 42.9% win, +36.8R before / +35.8R after (M30 +30.8, M45 -6.4, H1 +11.4).
The $3 minimum stop refused 6,536 of 11,324 LIMITs (most type B zones before 2025: 0.033 % + $2 < $3 while gold was under $2,400);
the 1R emergency stop closed 1,929 of the 4,195 trades.

### Same V1 orders with the replica's exit rules (no emergency stop, no minimum stop, no rollover/weekend rules)
| Year | trades | win % | net R before | net R after costs | avg win / avg loss R | BUY R before / after | SELL R before / after | max DD R after |
|---|---|---|---|---|---|---|---|---|
| 2020 | 1369 | 54.8% | +40.2 | -75.4 | +1.91 / -2.25 | -62.0 / -136.5 | +102.2 / +61.1 | 219.7 |
| 2021 | 1393 | 52.0% | -85.5 | -158.5 | +1.70 / -1.97 | +19.2 / -41.9 | -104.7 / -116.6 | 244.1 |
| 2022 | 1584 | 54.9% | -7.8 | -91.7 | +1.75 / -2.14 | +73.1 / +12.0 | -80.9 / -103.7 | 148.5 |
| 2023 | 1374 | 49.9% | -250.0 | -345.0 | +1.65 / -2.00 | -47.7 / -124.3 | -202.4 / -220.7 | 372.1 |
| 2024 | 1508 | 51.4% | +188.3 | +113.7 | +2.22 / -2.09 | +124.2 / +68.4 | +64.1 / +45.3 | 91.0 |
| 2025 | 1581 | 47.4% | -94.9 | -234.7 | +3.08 / -2.89 | +423.7 / +318.7 | -518.7 / -553.4 | 452.2 |
| 2026 | 1345 | 48.0% | +411.6 | +321.4 | +5.41 / -4.41 | +757.9 / +695.4 | -346.3 / -374.0 | 393.5 |
| **All** | 10154 | 51.2% | **+201.9** | **-470.3** | +2.47 / -2.55 | +1288.5 / +791.9 | -1086.6 / -1262.2 | 1074.1 |

By TF before -> after: M30 +67 -> -200, M45 +323 -> +65, H1 -189 -> -336.

### The replica itself on the same timeframes (L1, gold M30+M45+H1)
| Year | trades | win % | net R before | net R after costs | avg win / avg loss R | BUY R before / after | SELL R before / after | max DD R after |
|---|---|---|---|---|---|---|---|---|
| 2020 | 2036 | 54.3% | +106.0 | -32.0 | +2.04 / -2.31 | -149.8 / -253.0 | +255.8 / +221.0 | 295.4 |
| 2021 | 2363 | 51.8% | -150.6 | -299.6 | +1.91 / -2.19 | -0.9 / -135.6 | -149.7 / -164.0 | 443.9 |
| 2022 | 2627 | 53.7% | -18.3 | -133.0 | +1.75 / -2.04 | +68.3 / -29.5 | -86.6 / -103.5 | 321.2 |
| 2023 | 2307 | 51.5% | -223.0 | -350.4 | +1.73 / -2.04 | +16.0 / -83.7 | -238.9 / -266.8 | 392.7 |
| 2024 | 2190 | 50.3% | +162.6 | +52.4 | +2.17 / -2.05 | +130.7 / +40.1 | +31.9 / +12.4 | 174.5 |
| 2025 | 2218 | 47.0% | +215.0 | +91.7 | +3.24 / -2.69 | +641.6 / +555.2 | -426.6 / -463.5 | 444.8 |
| 2026 | 2044 | 47.6% | +1220.5 | +1100.2 | +6.34 / -4.61 | +1373.0 / +1290.3 | -152.5 / -190.1 | 398.0 |
| **All** | 15785 | 51.0% | **+1312.1** | **+429.4** | +2.62 / -2.55 | +2078.8 / +1383.8 | -766.7 / -954.4 | 1246.7 |

### Diagnostic: V1 orders kept until filled, like the replica (`zone_window_bars` 100000, replica exit rules)
Not a proposed setting: it measures how much of the gap is the 500-candle window.

| Year | 2020 | 2021 | 2022 | 2023 | 2024 | 2025 | 2026 | **All** |
|---|---|---|---|---|---|---|---|---|
| trades | 1437 | 1603 | 1766 | 1590 | 1586 | 1659 | 1505 | 11146 |
| win % | 55.0% | 51.6% | 54.5% | 50.9% | 50.5% | 47.3% | 48.4% | 51.2% |
| net R before | +66.2 | -50.9 | -65.8 | -229.1 | +103.1 | -123.8 | +1139.5 | **+839.4** |
| net R after costs | -60.6 | -173.9 | -162.7 | -347.3 | +26.5 | -266.1 | +1019.0 | **+34.9** |

All years: avg win +2.62R / avg loss -2.59R; buys +2,035 / +1,415R, sells -1,196 / -1,380R (before / after); max DD 1,316R after
costs. By TF after costs: M30 -160, M45 +221, H1 -26. 2020-2025 after costs: -984R.

### Why V1 does not reach the replica's result
1. **The replica's profit is 2026 and months-old LIMITs.** 2020-2025 together: +92R before, **-671R after costs**; 2026 alone +1,100R
   after costs. 1,590 replica fills came more than 500 candles after the zone printed (LIMITs resting for months); they made
   +785R after costs, +1,066R of it in 2026. All other replica fills: -356R after costs.
2. **V1 cancels LIMITs the replica keeps.** V1 drops a LIMIT after 500 candles (the chart window) or when a candle closes beyond
   the far edge; the replica never cancels. Same zones, 10,154 V1 fills vs 15,785 replica fills. Keeping V1's LIMITs past the
   window (diagnostic above) moves V1 from -470R to +35R after costs, and all of that is 2026 (+1,019R; 2020-25 -984R).
3. **Flips.** The replica flips every zone whose fixed-TP baseline trade (its variant A) was stopped, filled or not under L1; V1 flips
   only its own stopped trades: 1,374 flip trades vs 5,580.
4. **Live safety rules.** The $3 minimum stop refuses 58 % of the LIMITs and the 1R emergency stop turns long candle-close losses
   into -2R exits but also cuts trades that would have come back (win 51 % -> 40 %).
5. Type A zones themselves are identical (unit test against the replica's prints).

## H4 trend filter (Christian 13 Dec 21:01: "It can make the buy in uptrend")
`vss3_trend_filter` (engine default off, **on** in `deploy/lebprime_v3_4_0.vss3_gold.json`): a VSS3 LIMIT (type A, type B, flip) or
LebPrime LIMIT is placed only with the H4 trend: buys while H4 EMA50 > EMA200, sells while below. H4 candles are built inside the
engine from the timeframe's closed candles (UTC 00/04/08/..., by candle open time; on M45 a candle that crosses an H4 boundary
counts in the H4 where it opened) and an H4 candle counts only after the candle that ends it has closed. Nothing is placed until
200 H4 closes exist (`bars_to_fetch` 5000 covers it on M30/M45/H1). Flips are counter to the stopped zone, so with the filter
almost none pass.

Replay (same method, gold config as V1 trades it, + filter), 2020-26:

| Year | trades | win % | net R before | net R after costs | avg win / loss R | BUY n / R after | SELL n / R after | max DD R after |
|---|---|---|---|---|---|---|---|---|
| 2020 | 129 | 48.1% | -12.3 | -16.9 | +1.19 / -1.28 | 97 / -10.8 | 32 / -6.1 | 28.6 |
| 2021 | 127 | 53.5% | -9.4 | -14.1 | +1.23 / -1.58 | 49 / +15.3 | 78 / -29.4 | 37.3 |
| 2022 | 158 | 60.8% | +30.8 | +25.6 | +1.18 / -1.34 | 77 / -0.6 | 81 / +26.2 | 14.4 |
| 2023 | 123 | 39.8% | -47.2 | -51.4 | +1.19 / -1.43 | 77 / -14.1 | 46 / -37.3 | 60.8 |
| 2024 | 145 | 51.0% | -18.0 | -23.4 | +1.08 / -1.38 | 119 / -13.4 | 26 / -9.9 | 24.1 |
| 2025 | 624 | 38.9% | +166.1 | +97.4 | +3.39 / -1.73 | 585 / +121.0 | 39 / -23.6 | 81.8 |
| 2026 | 707 | 28.3% | -165.8 | -212.3 | +3.90 / -1.87 | 236 / -54.8 | 471 / -157.5 | 259.6 |
| **All** | 2013 | 39.3% | **-55.8** | **-195.2** | +2.54 / -1.70 | 1240 / +42.5 | 773 / -237.7 | 259.6 |

By TF after costs: M30 -39.9, M45 -26.2, H1 -129.1. Without NFP/CPI/FOMC fills: -139.8. 30 Nov - 11 Dec: 34 trades (all sells:
the H4 trend was down), 35.3% win, -10.9R after costs.
