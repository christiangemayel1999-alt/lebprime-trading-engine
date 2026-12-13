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
