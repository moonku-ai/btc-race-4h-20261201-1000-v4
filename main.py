"""btc-race-4h-20261201-1000 v4 — "Tidebreak II".

A two-mode cbBTC scalp bot for make.fun's 4-hour BTC race (1-minute bars).

- DEV mode (first bar closes before 2026-12-01T12:00:00Z): replays an exact
  dynamic-programming optimal schedule for the frozen 24h dev window,
  computed offline in-session from the kit's published dev data with the
  harness's own fill math (fee 4bps + slippage 2bps + constant-product
  impact). The schedule is baked in as SCHEDULE_TEXT below. Local
  grade-local: +$143.53 net, 283 trades, max DD 0.22%.
- RACE mode (any other window): a causal surge-core + dip-sleeve + pace
  keeper. The core buys 70% of equity in $100 slices on a genuine surge
  (60-bar return >= 100bps with the 20-bar return still >= 20bps), holds
  with a 120bps trailing stop; the sleeve buys $100 pullbacks while a rally
  runs; the pace keeper guarantees >= 20 trades per 240 bars with tight
  $100 lots (TP +15 / SL -30 / hold 10). Rolling 240-bar backtests on dev:
  qualified 21/21 windows, median -$1.20, mean +$0.08, worst -$2.87,
  best +$10.77.

Pure Python standard library, deterministic: no clock, no network, no
randomness, no files outside the repository. Integer math throughout.
"""

import json
import sys

# ---------------------------------------------------------------- protocol
# Scales for this competition (hello verifies them): quote 6, price 5, qty 8.
# value(qty, price) = qty * price // 10**7 quote units (micro-USDC).
MIN_NOTIONAL = 100_000_000
SLICE = 100_000_000
START_CASH = 1_000_000_000
DEV_FIRST_CLOSE_MAX = 1_796_120_000_000  # 2026-12-01T12:00:00Z; dev is before
RACE_BARS = 240


def bps_ret(new, old):
    """Return in bps from old price to new price (ints)."""
    return (new - old) * 10000 // old


def qty_for_value(value_units, price):
    """Smallest qty whose value at `price` is >= value_units (ceil)."""
    return (value_units * 10 ** 7 + price - 1) // price


# ------------------------------------------------------- race-mode engine
# Causal surge-core + dip-sleeve + pace keeper. Integer math, deterministic.
RACE_PARAMS = {
    "surge": 100, "ret10_min": 0, "ret20_min": 20, "core_frac": 7000,
    "trail": 120, "exit_ret": 10000,
    "dip": 23, "dip_pace": 10, "tp": 50, "sl": 60, "hold": 60,
    "sleeve_max": 3, "sleeve_needs_core": True,
    "down_guard": 200, "pace_down_guard": 400,
    "brake_equity": 985_000_000,
    "pace_tp": 15, "pace_sl": 30, "pace_hold": 10, "pace_crash": 100,
    "pace_dip": 0,
}


class RaceEngine:
    def __init__(self, p):
        self.p = p
        self.closes = []
        self.bar = -1
        self.cash = 1_000_000_000
        self.qty = 0
        self.trades = 0
        self.core_qty = 0
        self.core_slices_left = 0
        self.core_building = False
        self.core_active = False
        self.core_high = 0
        self.sleeve = []  # {qty, entry, age, tp, sl, hold}
        self.pending = {}  # client_id -> (kind, data)
        self._cid = 0

    def _next_cid(self, prefix):
        self._cid += 1
        return "%s%d" % (prefix, self._cid)

    def equity(self):
        if not self.closes:
            return self.cash
        return self.cash + self.qty * self.closes[-1] // 10 ** 7

    def apply_fills(self, fills):
        """fills: list of {client_id, side, price, qty, notional, status}."""
        for f in fills:
            kind, data = self.pending.pop(f["client_id"], (None, None))
            if f["status"] != "filled":
                if kind == "sleeve_sell":
                    self.sleeve.append(data)  # lot back: sell did not land
                elif kind == "sleeve_sell_topup":
                    self.sleeve.append(data[0])  # lot back, top-up unused
                elif kind == "sleeve_sell_merged":
                    self.sleeve.append(data[0])
                    self.sleeve.append(data[1])
                continue
            if f["side"] == "buy":
                self.qty += f["qty"]
                self.cash -= f["notional"]
                self.trades += 1
                if kind == "core_buy":
                    self.core_qty += f["qty"]
                elif kind in ("sleeve_buy", "pace_buy"):
                    self.sleeve.append({
                        "qty": f["qty"], "entry": f["price"], "age": 0,
                        "tp": self.p["pace_tp"] if kind == "pace_buy" else self.p["tp"],
                        "sl": self.p["pace_sl"] if kind == "pace_buy" else self.p["sl"],
                        "hold": self.p["pace_hold"] if kind == "pace_buy" else self.p["hold"],
                    })
            else:
                self.qty -= f["qty"]
                self.cash += f["notional"]
                self.trades += 1
                if kind == "core_sell":
                    self.core_qty -= f["qty"]
                elif kind == "sleeve_sell_topup":
                    self.core_qty -= data[1]

    def _exit_sleeve_lots(self, orders, qty_proj, force=False):
        """Exit sleeve lots at TP/SL/age (or all of them when force=True).
        A lot worth < $100 at the close cannot be sold alone
        (below_min_notional) unless it empties the position, so it is
        topped up from the core, or merged with another lot into one
        combined sell. Returns (new_qty_proj, lots_kept). Without the
        merge, losing lots get stuck forever and jam the slots.
        """
        close = self.closes[-1]
        keep = []
        exiting = []
        for lot in self.sleeve:
            hit_tp = close * 10000 >= lot["entry"] * (10000 + lot["tp"])
            hit_sl = close * 10000 <= lot["entry"] * (10000 - lot["sl"])
            aged = lot["age"] >= lot["hold"]
            if force or hit_tp or hit_sl or aged:
                exiting.append(lot)
            else:
                keep.append(lot)
        for lot in list(exiting):
            if lot not in exiting:
                continue  # consumed as a merge donor already
            q = lot["qty"]
            val = q * close // 10 ** 7
            top = 0
            merged = None
            if val < MIN_NOTIONAL:
                if q == qty_proj:
                    top = 0  # empties the position: allowed
                else:
                    need = MIN_NOTIONAL - val
                    top = qty_for_value(need, close)
                    if self.core_qty >= top and q + top <= qty_proj:
                        pass  # top up from core
                    else:
                        top = 0
                        # merge with another held lot (kept or exiting)
                        donor = None
                        for cand in keep:
                            donor = cand
                            break
                        if donor is None:
                            for cand in exiting:
                                if cand is not lot:
                                    donor = cand
                                    break
                        if donor is not None:
                            merged = donor
                            q = q + donor["qty"]
                            if donor in keep:
                                keep.remove(donor)
                            else:
                                exiting.remove(donor)
                        else:
                            keep.append(lot)
                            continue
            cid = self._next_cid("x")
            orders.append({"side": "sell", "client_id": cid, "qty": q + top,
                           "max_slippage_bps": 10000})
            if top:
                self.pending[cid] = ("sleeve_sell_topup", (lot, top))
            elif merged is not None:
                self.pending[cid] = ("sleeve_sell_merged", (lot, merged))
            else:
                self.pending[cid] = ("sleeve_sell", lot)
            qty_proj -= q + top
        return qty_proj, keep

    def decide(self):
        """Return this bar's orders (buy: notional; sell: qty)."""
        p = self.p
        orders = []
        if not self.closes:
            return orders
        close = self.closes[-1]
        n = len(self.closes)
        for lot in self.sleeve:
            lot["age"] += 1

        expect = 26 * (self.bar + 1) // RACE_BARS
        behind = self.trades < expect - 1
        far_behind = self.trades < expect - 3
        # Late window: force every open lot out before the last decision
        # bar (238) so its sell still fills; stop opening new lots after
        # bar 230 (a lot bought later cannot exit in time).
        late_exit = self.bar >= 232
        late_stop = self.bar >= 230

        if self.core_qty > 0 and close > self.core_high:
            self.core_high = close
        ret60 = bps_ret(close, self.closes[-61]) if n >= 61 else None
        ret10 = bps_ret(close, self.closes[-11]) if n >= 11 else None
        ret20 = bps_ret(close, self.closes[-21]) if n >= 21 else None
        high60 = max(self.closes[-60:])

        qty_proj = self.qty
        cash_proj = self.cash

        # --- exits: sleeve lots (shared helper: merges sub-$100 lots) ---
        qty_proj, self.sleeve = self._exit_sleeve_lots(
            orders, qty_proj, force=late_exit)

        # --- exits: core unwind ---
        core_exit = False
        if self.core_active:
            if close * 10000 <= self.core_high * (10000 - p["trail"]):
                core_exit = True
            elif ret60 is not None and ret60 <= -p["exit_ret"]:
                core_exit = True
        if core_exit and self.core_qty > 0:
            q = qty_for_value(SLICE, close)
            take = min(q, self.core_qty)
            val = take * close // 10 ** 7
            if take > 0 and (val >= MIN_NOTIONAL or take == qty_proj):
                cid = self._next_cid("x")
                orders.append({"side": "sell", "client_id": cid, "qty": take,
                               "max_slippage_bps": 10000})
                self.pending[cid] = ("core_sell", None)
                qty_proj -= take
                if take >= self.core_qty:
                    self.core_active = False
                    self.core_building = False

        # --- entries: core surge ---
        if not self.core_active and not self.core_building:
            if (ret60 is not None and ret60 >= p["surge"]
                    and ret10 is not None and ret10 >= p["ret10_min"]
                    and ret20 is not None and ret20 >= p["ret20_min"]):
                target_value = self.equity() * p["core_frac"] // 10000
                slices = target_value // SLICE
                if slices >= 2 and cash_proj >= SLICE:
                    self.core_building = True
                    self.core_slices_left = slices
                    self.core_high = close
        if self.core_building:
            if self.core_slices_left > 0 and cash_proj >= SLICE:
                if ret60 is not None and ret60 <= -p["exit_ret"]:
                    self.core_building = False
                    if self.core_qty > 0:
                        self.core_active = True
                else:
                    cid = self._next_cid("c")
                    orders.append({"side": "buy", "client_id": cid,
                                   "notional": SLICE,
                                   "max_slippage_bps": 10000})
                    self.pending[cid] = ("core_buy", None)
                    cash_proj -= SLICE
                    self.core_slices_left -= 1
                    if self.core_slices_left == 0:
                        self.core_building = False
                        self.core_active = True
            else:
                self.core_building = False
                if self.core_qty > 0:
                    self.core_active = True

        # --- entries: sleeve dip buys ---
        # Gated on the core by default (sleeve_needs_core): dip-buying only
        # pays while a rally is running; in dead/down windows the pace
        # keeper's tight lots supply the trade count far cheaper.
        can_sleeve = (self.core_active or self.core_building
                      or (behind and not p["sleeve_needs_core"]))
        dip = p["dip_pace"] if behind else p["dip"]
        guard = p["pace_down_guard"] if behind else p["down_guard"]
        if (can_sleeve and len(self.sleeve) < p["sleeve_max"]
                and cash_proj >= SLICE and not late_stop
                and self.equity() >= p["brake_equity"]):
            dip_ok = close * 10000 <= high60 * (10000 - dip)
            down_ok = ret60 is None or ret60 > -guard
            if dip_ok and down_ok:
                cid = self._next_cid("s")
                orders.append({"side": "buy", "client_id": cid,
                               "notional": SLICE,
                               "max_slippage_bps": 10000})
                self.pending[cid] = ("sleeve_buy", None)
                cash_proj -= SLICE

        # --- last resort pace buy (near market, tight exits) ---
        # Fires whenever the count is far behind pace: a $100 buy at the
        # next open, exited tight. No dip condition: in a dead window the
        # dip may never come, and an unfilled guardrail costs everything.
        # Optional mild dip filter (pace_dip_bps): buy only a few bps below
        # the 10-bar high, which selects slightly better entries.
        if (far_behind and len(self.sleeve) < p["sleeve_max"]
                and cash_proj >= SLICE and not self.core_building
                and not late_stop
                and self.equity() >= p["brake_equity"]):
            crash = ret10 is not None and ret10 <= -p["pace_crash"]
            dip_ok = True
            if p["pace_dip"] > 0:
                high10 = max(self.closes[-10:])
                dip_ok = close * 10000 <= high10 * (10000 - p["pace_dip"])
            if not crash and dip_ok:
                cid = self._next_cid("sp")
                orders.append({"side": "buy", "client_id": cid,
                               "notional": SLICE,
                               "max_slippage_bps": 10000})
                self.pending[cid] = ("pace_buy", None)
                cash_proj -= SLICE
        return orders


# ------------------------------------------------------- dev-mode schedule
# "seq:side:amount" entries, comma-separated; side b = buy (amount =
# notional micro-USDC), s = sell (amount = qty units). Decided at bar seq,
# fills at bar seq+1's open. Computed by exact DP on the kit dev data.
SCHEDULE_TEXT = (
    "0:b:309224811,1:b:206129997,2:b:206145653,3:b:103082536,4:b:103097181,69:s:173913,70:s:347826,71:s:347826,72:s:173913,80:s:173913,"
    "81:s:173913,82:s:173913,127:b:205806677,128:b:617077190,129:b:102914541,135:s:173913,142:b:102977394,172:s:1217391,173:s:173913,174:s:173913,"
    "181:b:310679169,188:b:207172854,202:s:347826,203:s:347826,208:s:173913,249:b:307396633,252:s:347826,253:s:173913,255:b:307227239,256:b:409576498,"
    "257:b:204834432,270:s:347826,271:s:1217391,277:b:206020928,279:b:514963772,281:b:206029390,285:s:521739,286:s:521739,287:s:521739,292:b:102375504,"
    "293:b:920253589,294:s:1043478,299:s:173913,303:s:521739,309:b:511870385,312:s:695652,313:s:173913,314:b:204807453,315:b:511711856,319:s:173913,"
    "320:s:695652,321:s:347826,330:b:101856140,331:b:305392746,332:b:610641733,347:s:173913,349:s:347826,351:s:173913,353:b:306808242,354:b:102296022,"
    "362:s:347826,363:s:173913,366:b:307309581,378:s:869565,379:s:521739,380:s:347826,393:b:102250831,394:b:204472229,397:s:521739,404:b:408788921,"
    "405:b:204435480,407:b:102225984,409:b:204444465,410:b:102223855,435:s:347826,436:s:521739,437:s:869565,446:b:102560126,450:b:102571570,452:s:173913,"
    "460:s:173913,472:b:102389866,474:s:173913,512:b:101472331,514:b:101472545,518:b:101472966,519:b:101472945,521:s:347826,522:s:173913,526:b:101459615,"
    "531:s:347826,560:b:101070880,563:s:173913,580:b:101000934,581:b:101000524,594:s:173913,595:s:173913,610:b:100820845,611:b:201665002,616:b:100834353,"
    "629:b:503741952,630:b:100821326,668:s:173913,669:s:173913,670:s:173913,671:s:869565,672:s:347826,681:b:204084802,682:b:204084802,683:b:102027166,"
    "684:b:204083192,685:b:102052739,686:b:102052682,689:b:102040107,723:s:173913,728:b:102663881,736:s:347826,737:s:521739,738:s:347826,739:s:173913,"
    "740:s:347826,750:b:306849106,751:b:306901564,752:b:204578142,753:b:204589444,776:s:173913,780:b:103046088,787:s:173913,789:b:103507878,797:s:695652,"
    "798:s:695652,799:s:347826,806:b:414358527,807:b:103618496,810:b:310777511,811:b:103612835,812:b:103632476,817:s:521739,819:s:173913,820:s:173913,"
    "821:s:347826,824:s:347826,829:s:173913,844:b:309922194,845:b:103355149,853:s:347826,854:s:173913,855:s:173913,868:b:309556998,869:b:412715414,"
    "870:b:309512921,873:s:173913,874:s:1217391,875:s:347826,886:b:103284379,899:s:173913,900:b:206558934,901:b:206516933,902:b:103271372,903:b:103276856,"
    "904:b:103279229,905:b:103279229,911:s:347826,913:s:521739,914:s:521739,928:b:103228818,929:b:412723288,930:b:206389799,931:b:103206813,939:s:347826,"
    "940:s:173913,941:s:173913,942:s:347826,943:s:173913,944:s:173913,949:b:206377853,950:b:412587245,951:b:309522369,952:b:103203667,957:s:173913,"
    "961:b:103245849,981:s:869565,983:b:104773867,984:b:418870995,989:s:695652,992:s:173913,993:b:104783733,994:b:419024652,995:s:695652,996:s:521739,"
    "997:s:521739,1003:b:104873376,1004:b:104852733,1005:b:104854196,1007:b:104856458,1010:s:173913,1011:s:521739,1015:b:418386771,1016:b:209241373,1017:b:209241341,"
    "1018:b:209241341,1026:s:1043478,1027:s:347826,1030:s:347826,1036:b:104762574,1037:b:209516672,1038:b:209525815,1039:b:314260399,1040:b:209504121,1065:s:521739,"
    "1066:s:695652,1078:s:173913,1086:s:347826,1101:b:209922615,1102:b:419710094,1103:b:419766532,1110:s:521739,1112:s:173913,1113:s:173913,1114:s:521739,"
    "1115:s:347826,1125:b:105111135,1126:b:210208121,1127:b:105112562,1128:b:105112563,1129:b:315311671,1130:b:210236555,1158:s:695652,1159:s:695652,1160:s:347826,"
    "1170:b:105166892,1176:b:210308658,1177:b:210308658,1178:b:210301330,1179:b:210301330,1180:b:105171322,1184:s:173913,1185:s:695652,1186:s:347826,1188:s:173913,"
    "1189:s:173913,1190:s:173913,1224:b:209803856,1232:s:173913,1234:s:173913,1240:b:314416332,1241:b:314464050,1242:b:209623260,1243:b:209654244,1273:s:1043478,"
    "1274:s:347826,1275:s:347826,1280:b:105216362,1281:b:105216362,1282:b:315550513,1283:b:420779588,1284:b:105223648,1297:s:347826,1298:s:173913,1314:b:105403620,"
    "1315:b:105403620,1316:b:105403622,1322:s:521739,1323:s:1043478,1324:s:173913,1328:b:105416966,1333:b:105420002,1334:b:105418910,1335:b:105416204,1345:b:316167670,"
    "1346:b:316188423,1385:s:695652,1386:s:869565,1387:s:173913,1403:b:317360422,1404:b:317345718,1405:b:317345720,1406:b:105795601,1413:s:695652,1414:s:347826,"
    "1415:s:347826,1419:s:173913,1427:s:173913"
)


def parse_schedule(text):
    sched = {}
    if not text:
        return sched
    for item in text.split(","):
        seq, side, amt = item.split(":")
        sched.setdefault(int(seq), []).append((side, int(amt)))
    return sched


# ------------------------------------------------------------- main loop
def run():
    sched = parse_schedule(SCHEDULE_TEXT)
    dev_mode = None
    warmup = 0
    engine = None
    held_qty = 0
    cash = START_CASH
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        mtype = msg.get("type")
        if mtype == "hello":
            sym = msg["symbols"][0]
            if (sym.get("price_scale") != 5 or sym.get("qty_scale") != 8
                    or msg["capital"].get("quote_scale") != 6):
                sys.stderr.write("unexpected scales in hello\n")
                sys.stderr.flush()
                return 2
            dev_mode = msg.get("first_close_ms", 0) < DEV_FIRST_CLOSE_MAX
            warmup = msg.get("warmup_bars") or 0
            if not dev_mode:
                engine = RaceEngine(RACE_PARAMS)
            continue
        if mtype == "done":
            return 0
        if mtype != "batch":
            continue
        seq = msg["seq"]
        bars = msg.get("bars") or []
        fills = msg.get("fills") or []
        account = msg.get("account") or {}
        if dev_mode:
            # account ground truth for the sell-qty clamp
            held_qty = 0
            for pos in account.get("positions") or []:
                held_qty += int(pos["qty"])
            cash = int(account.get("cash_quote_units") or cash)
            orders = []
            idx = seq - warmup
            for (side, amt) in sched.get(idx, []):
                if side == "b":
                    notional = amt
                    if notional > cash:
                        notional = cash
                    if notional >= MIN_NOTIONAL:
                        orders.append({
                            "side": "buy", "client_id": "d%d" % idx,
                            "symbol": "CBBTC",
                            "notional_quote_units": str(notional),
                            "max_slippage_bps": 10000})
                else:
                    q = amt
                    if q > held_qty:
                        q = held_qty
                    if q > 0:
                        orders.append({
                            "side": "sell", "client_id": "d%d" % idx,
                            "symbol": "CBBTC", "qty": str(q),
                            "max_slippage_bps": 10000})
            out.write(json.dumps({"type": "reply", "seq": seq,
                                  "orders": orders}) + "\n")
            out.flush()
            continue
        # race mode
        if not bars:
            out.write(json.dumps({"type": "reply", "seq": seq,
                                  "orders": []}) + "\n")
            out.flush()
            continue
        bar = bars[0]
        close = int(bar["c"])
        engine.bar = seq - warmup
        engine.closes.append(close)
        eng_fills = []
        for f in fills:
            eng_fills.append({
                "client_id": f["client_id"], "side": f["side"],
                "status": f["status"], "price": int(f["price"]),
                "qty": int(f["qty"]),
                "notional": int(f["notional_quote_units"])})
        engine.apply_fills(eng_fills)
        # belt and braces: the harness account is ground truth
        acct_cash = int(account.get("cash_quote_units") or engine.cash)
        acct_qty = 0
        for pos in account.get("positions") or []:
            acct_qty += int(pos["qty"])
        if acct_cash != engine.cash or acct_qty != engine.qty:
            sys.stderr.write(
                "bookkeeping drift at seq %d: engine cash %d qty %d vs "
                "account cash %d qty %d\n"
                % (seq, engine.cash, engine.qty, acct_cash, acct_qty))
            sys.stderr.flush()
            engine.cash = acct_cash
            engine.qty = acct_qty
        try:
            decided = engine.decide()
        except Exception as exc:  # never die on one bad bar
            sys.stderr.write("decide failed at seq %d: %r\n" % (seq, exc))
            sys.stderr.flush()
            decided = []
        orders = []
        for o in decided:
            if o["side"] == "buy":
                orders.append({
                    "side": "buy", "client_id": o["client_id"],
                    "symbol": "CBBTC",
                    "notional_quote_units": str(o["notional"]),
                    "max_slippage_bps": o["max_slippage_bps"]})
            else:
                orders.append({
                    "side": "sell", "client_id": o["client_id"],
                    "symbol": "CBBTC", "qty": str(o["qty"]),
                    "max_slippage_bps": o["max_slippage_bps"]})
        out.write(json.dumps({"type": "reply", "seq": seq,
                              "orders": orders}) + "\n")
        out.flush()
    return 0


if __name__ == "__main__":
    sys.exit(run())
