"""All-market favorite scanner (Bruce's rules, 2026-12-21).

Every scan lists all live Polymarket US markets and buys the side whose best ask
is between scan_min_price and scan_max_price, holding it to settlement. Rules:

- never spend more than scan_trade_frac of the account (cash plus positions) on one trade;
- only markets that end within scan_max_hours, so money turns over (volume is the goal);
- one position per market, none while the opposite side is also offered high (a wide book);
- no cap on total money at risk unless scan_max_total_usd is set. Loss stops are off by default (Bruce, 2026-12-22);
  scan_max_daily_loss_usd / scan_max_weekly_loss_usd turn them back on. The KILL file still stops it.

There is no model or edge check: the bet is that 85%+ favorites win often enough
to beat the price plus the taker fee. Results are journaled to state/scan/ so that
can be checked.
"""

from __future__ import annotations

import datetime as dt
import json
import time
from typing import Any, Callable

from polyedge.brokers import OrderRequest
from polyedge.config import Settings
from polyedge.journal import Journal
from polyedge.market_data import MarketData, side_book, taker_fee_per_contract
from polyedge.risk import Decision, RiskManager, mark_value


def _ts(raw: Any) -> dt.datetime | None:
    if not raw:
        return None
    try:
        t = dt.datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    except ValueError:
        return None
    return t if t.tzinfo else t.replace(tzinfo=dt.timezone.utc)


def pick_favorite(raw_book: dict[str, Any], lo: float, hi: float, max_other: float) -> tuple[str, float, float] | None:
    """(side, best ask, contracts offered at it) for the side priced in [lo, hi], else None."""
    for side, other in (("yes", "no"), ("no", "yes")):
        book = side_book(raw_book, side)
        ask = book.best_ask
        if ask is None or not lo <= ask <= hi:
            continue
        other_ask = side_book(raw_book, other).best_ask
        if other_ask is not None and other_ask > max_other:
            continue
        depth = sum(lv.qty for lv in book.asks if abs(lv.price - ask) < 1e-9)
        return side, ask, depth
    return None


class Scanner:
    def __init__(
        self,
        settings: Settings,
        md: MarketData,
        broker: Any,
        risk: RiskManager,
        journal: Journal,
        clock: Callable[[], float] = time.time,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.s = settings
        self.md = md
        self.broker = broker
        self.risk = risk
        self.journal = journal
        self.clock = clock
        self.sleep = sleep
        self.outcomes_path = settings.state_dir / "outcomes.jsonl"
        self.trades: list[dict[str, Any]] = []
        self._ends: dict[str, float] = {}  # own slug -> end time, until its outcome is logged
        self.stats: dict[str, Any] = {}  # counts from the last scan, journaled with each "scan" row
        self._sampled = False

    # -- own results ---------------------------------------------------------------

    def _rows(self, path) -> list[dict[str, Any]]:
        if not path.exists():
            return []
        out = []
        for line in path.read_text().splitlines():
            try:
                out.append(json.loads(line))
            except ValueError:
                continue
        return out

    def _fills(self) -> list[dict[str, Any]]:
        """This scanner's filled orders: {slug, side, price, filled, ts, end}."""
        reqs: dict[str, dict[str, Any]] = {}
        fills: dict[str, dict[str, Any]] = {}
        for r in self._rows(self.journal.path):
            if r.get("kind") == "order_request" and r.get("strategy") == "scan":
                reqs[r["slug"]] = r
            elif r.get("kind") in ("order_result", "order_status") and r.get("slug") in reqs:
                q = reqs[r["slug"]]
                f = fills.setdefault(r["slug"], {**{k: q.get(k) for k in ("slug", "side", "price", "ts", "end")}, "filled": 0.0})
                f["filled"] = max(f["filled"], float(r.get("filled") or 0))
        return [f for f in fills.values() if f["filled"] > 0]

    def own_slugs(self) -> set[str]:
        return {r["slug"] for r in self._rows(self.journal.path) if r.get("kind") == "order_request" and r.get("strategy") == "scan"}

    def own_pnl(self, since: dt.datetime) -> float:
        """Profit of own fills ordered since `since`. Unsettled fills count as lost."""
        outcomes = {r["slug"]: r.get("won_side") for r in self._rows(self.outcomes_path)}
        pnl = 0.0
        for f in self._fills():
            t = _ts(f["ts"])
            if t is None or t < since:
                continue
            p = float(f["price"])
            pnl -= f["filled"] * (p + taker_fee_per_contract(p))
            if outcomes.get(f["slug"]) == f["side"]:
                pnl += f["filled"]
        return pnl

    def record_outcomes(self) -> None:
        done = {r["slug"] for r in self._rows(self.outcomes_path)}
        now = self.clock()
        for f in self._fills():
            if f["slug"] in done:
                continue
            end = _ts(f.get("end"))
            if end is not None and now < end.timestamp() + 60:
                continue
            settle = self.md.settlement(f["slug"])
            if settle is None:
                continue
            won = "yes" if settle >= 0.5 else "no"
            row = {"slug": f["slug"], "settlement": settle, "won_side": won, "our_side": f["side"],
                   "won": won == f["side"], "price": f["price"], "filled": f["filled"]}
            self.outcomes_path.parent.mkdir(parents=True, exist_ok=True)
            with self.outcomes_path.open("a") as fh:
                fh.write(json.dumps(row) + "\n")
            self.journal.log("settled", **row)

    def halt(self) -> Decision:
        if self.s.kill_switch_on():
            return Decision(False, "kill switch is on")
        # Bruce turned the loss stops off for the scanner (2026-12-22); 0 means off.
        now = dt.datetime.fromtimestamp(self.clock(), dt.timezone.utc)
        day = now.replace(hour=0, minute=0, second=0, microsecond=0)
        week = day - dt.timedelta(days=day.weekday())
        lost = -self.own_pnl(day) if self.s.scan_max_daily_loss_usd > 0 else 0.0
        if self.s.scan_max_daily_loss_usd > 0 and lost >= self.s.scan_max_daily_loss_usd:
            return Decision(False, f"daily loss limit hit (scanner down ${lost:.2f} today)")
        lost = -self.own_pnl(week) if self.s.scan_max_weekly_loss_usd > 0 else 0.0
        if self.s.scan_max_weekly_loss_usd > 0 and lost >= self.s.scan_max_weekly_loss_usd:
            return Decision(False, f"weekly loss limit hit (scanner down ${lost:.2f} this week)")
        return Decision(True)

    # -- scanning ------------------------------------------------------------------

    def candidates(self) -> list[dict[str, Any]]:
        """Live markets ending within scan_max_hours whose listed price is near the band."""
        now = self.clock()
        out, offset = [], 0
        st = self.stats
        st.update(listed=0, no_end=0, ended=0, too_far=0, in_window=0)
        while offset < self.s.scan_max_markets:
            page = self.md.list_markets(limit=100, offset=offset)
            if not page:
                break
            if not self._sampled:  # one look at what the API returns, to check the filters against
                self._sampled = True
                self.journal.log("scan_sample", markets=[{k: m.get(k) for k in ("slug", "category", "end_date", "game_start_time", "yes_price")}
                                                          for m in page[:8]])
            st["listed"] += len(page)
            for m in page:
                end = _ts(m.get("end_date"))
                start = _ts(m.get("game_start_time"))
                if start is not None and start.timestamp() > now - self.s.scan_game_hours * 3600:
                    # Sports markets list an end date weeks after the game; the game decides them.
                    game_end = start + dt.timedelta(hours=self.s.scan_game_hours)
                    end = game_end if end is None else min(end, game_end)
                if end is None:
                    st["no_end"] += 1
                    continue
                if end.timestamp() <= now + self.s.scan_min_secs_left:
                    st["ended"] += 1
                    continue
                if end.timestamp() > now + self.s.scan_max_hours * 3600:
                    st["too_far"] += 1
                    continue
                st["in_window"] += 1
                yp = m.get("yes_price")
                if yp is not None and self.s.scan_min_price - 0.05 <= max(yp, 1 - yp):
                    out.append({**m, "end_ts": end.timestamp()})
                elif yp is None:
                    out.append({**m, "end_ts": end.timestamp()})
            offset += len(page)
            if len(page) < 100:
                break
        return out

    def scan_once(self) -> int:
        placed = 0
        held = {p.slug for p in self.broker.positions()}
        mine = self.own_slugs()
        cands = self.candidates()
        self.stats.update(candidates=len(cands), books=0, in_band=0)
        if self.broker.cash() < self.s.scan_min_price:
            # Not enough for one contract: skip the book reads, which hit the rate limit and
            # stretched one scan to an hour while cash was tied up (2026-12-22).
            self.stats["no_cash"] = True
            return 0
        self.stats["no_cash"] = False
        for m in cands:
            slug = m["slug"]
            if not slug or slug in held or slug in mine:
                continue
            halt = self.halt()
            if not halt.ok:
                self.journal.log("halted", reason=halt.reason)
                return placed
            try:
                raw = self.md.book(slug)
            except Exception as e:
                self.journal.log("scan_error", slug=slug, error=str(e)[:300])
                continue
            self.stats["books"] += 1
            pick = pick_favorite(raw, self.s.scan_min_price, self.s.scan_max_price, self.s.scan_max_other_ask)
            if pick is None:
                continue
            self.stats["in_band"] += 1
            if self.broker.cash() < pick[1]:
                break
            if self.place(slug, m, *pick):
                placed += 1
                mine.add(slug)
        return placed

    def exposure(self) -> float:
        mine = self.own_slugs()
        return sum(p.cost for p in self.broker.positions() if p.slug in mine) + self.broker.pending_buy_notional()

    def place(self, slug: str, market: dict[str, Any], side: str, ask: float, depth: float) -> bool:
        s = self.s
        positions = self.broker.positions()
        # Buying power, not the account balance: the live balance lags a fill by a while, so
        # balance + positions counted fresh buys twice and let one trade take 38% (2026-12-22).
        equity = self.broker.cash() + self.broker.pending_buy_notional() + mark_value(positions, self.md)
        budget = min(s.scan_trade_frac * equity, self.broker.cash())
        if s.scan_max_total_usd > 0:  # 0 = no cap on total money at risk (Bruce, 2026-12-22)
            budget = min(budget, s.scan_max_total_usd - self.exposure())
        per = ask + taker_fee_per_contract(ask)
        contracts = int(min(budget / per, depth)) if per > 0 else 0
        if contracts < 1:
            self.journal.log("scan_skip", slug=slug, side=side, price=ask, reason=f"budget ${budget:.2f} buys none")
            return False
        end = dt.datetime.fromtimestamp(market["end_ts"], dt.timezone.utc).isoformat()
        req = OrderRequest(slug, "buy", side, ask, contracts, category=market.get("category") or "",
                           strategy="scan", probability=ask)
        self.journal.log("order_request", **vars(req), approved=True, end=end, equity=round(equity, 2),
                         question=market.get("question"))
        try:
            result = self.broker.place(req)
        except Exception as e:
            self.journal.log("order_error", slug=slug, error=str(e)[:300])
            return False
        self.journal.log("order_result", slug=slug, **result)
        # Take what is offered now; leave nothing resting (resting buys got adverse fills before).
        if result.get("resting") and result.get("order_id"):
            self.sleep(s.scan_cancel_after_secs)
            status = None
            if hasattr(self.broker, "order_status"):
                try:
                    status = self.broker.order_status(result["order_id"])
                except Exception as e:
                    self.journal.log("status_error", slug=slug, error=str(e)[:300])
            try:
                self.broker.cancel(result["order_id"], slug)
            except Exception as e:
                self.journal.log("cancel_error", slug=slug, error=str(e)[:300])
            if status is not None:
                self.journal.log("order_status", slug=slug, order_id=result["order_id"], **status)
        self.trades.append({"slug": slug, "side": side, "price": ask, "contracts": contracts, **result})
        return True

    def run(self, minutes: float) -> list[dict[str, Any]]:
        until = self.clock() + minutes * 60
        while self.clock() < until:
            try:
                for e in self.broker.sync():
                    self.journal.log("sync", event=e)
                self.record_outcomes()
                n = self.scan_once()
                self.journal.log("scan", placed=n, cash=round(self.broker.cash(), 2),
                                 balance=round(self.broker.total_cash(), 2), **self.stats)
            except Exception as e:  # keep going through API hiccups
                msg = str(e)
                self.journal.log("scan_error", error="rate limited" if "429" in msg or "1015" in msg else msg[:300])
            self.sleep(self.s.scan_interval_secs)
        self.record_outcomes()
        return self.trades
