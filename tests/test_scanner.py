import datetime as dt
import json
from dataclasses import replace

from polyedge.journal import Journal
from polyedge.scanner import Scanner, pick_favorite
from tests.test_core import env, px  # noqa: F401  (fixture)

NOW = dt.datetime(2026, 12, 22, 12, tzinfo=dt.timezone.utc).timestamp()


def _market(env, slug, yes_ask, no_ask, hours=2.0, qty="1000"):
    end = dt.datetime.fromtimestamp(NOW + hours * 3600, dt.timezone.utc).isoformat().replace("+00:00", "Z")
    env.client.meta[slug] = {"slug": slug, "category": "sports", "active": True, "closed": False, "endDate": end}
    env.client.books[slug] = {
        "marketSlug": slug,
        "bids": [{"px": px(1 - no_ask), "qty": qty}],
        "offers": [{"px": px(yes_ask), "qty": qty}],
    }
    return {"slug": slug, "endDate": end, "category": "sports",
            "marketSides": [{"long": True, "price": str(yes_ask)}]}


def _scanner(env, markets, **kw):
    env.client.markets.list = lambda params=None: {"markets": markets if params.get("offset", 0) == 0 else []}
    settings = replace(env.settings, **{"scan_interval_secs": 0, **kw})
    journal = Journal(env.settings.state_dir, "t", "paper")
    return Scanner(settings, env.md, env.broker, env.risk, journal, clock=lambda: NOW, sleep=lambda s: None)


def test_buys_favorite_within_band_and_horizon(env):
    ms = [
        _market(env, "fav", 0.90, 0.12),
        _market(env, "coin", 0.50, 0.52),
        _market(env, "far", 0.90, 0.12, hours=72),
        _market(env, "dog", 0.08, 0.93),
    ]
    sc = _scanner(env, ms)
    assert sc.scan_once() == 2
    bought = {(t["slug"], t["side"]) for t in sc.trades}
    assert bought == {("fav", "yes"), ("dog", "no")}


def test_never_more_than_30_percent_of_account(env):
    sc = _scanner(env, [_market(env, "fav", 0.90, 0.12)])
    sc.scan_once()
    cost = sc.trades[0]["contracts"] * 0.90
    assert cost <= 0.30 * 500 and cost > 0.25 * 500


def test_optional_exposure_cap(env):
    sc = _scanner(env, [_market(env, "fav", 0.90, 0.12)], scan_max_total_usd=50)
    sc.scan_once()
    assert sc.trades[0]["contracts"] * 0.90 <= 50


def test_one_position_per_market(env):
    ms = [_market(env, "fav", 0.90, 0.12)]
    sc = _scanner(env, ms)
    sc.scan_once()
    assert sc.scan_once() == 0


def test_kill_file_stops_it(env):
    (env.settings.state_dir / "KILL").write_text("x")
    sc = _scanner(env, [_market(env, "fav", 0.90, 0.12)])
    assert sc.scan_once() == 0


def test_no_loss_stop_by_default_but_can_be_turned_on(env):
    sc = _scanner(env, [])
    sc.journal.path.parent.mkdir(parents=True, exist_ok=True)
    rows = [
        {"ts": "2026-12-22T01:00:00+00:00", "kind": "order_request", "slug": "x", "side": "yes",
         "price": 0.9, "contracts": 100, "strategy": "scan"},
        {"ts": "2026-12-22T01:00:00+00:00", "kind": "order_result", "slug": "x", "filled": 100},
    ]
    sc.journal.path.write_text("".join(json.dumps(r) + "\n" for r in rows))
    sc.outcomes_path.write_text(json.dumps({"slug": "x", "won_side": "no"}) + "\n")
    assert sc.own_pnl(dt.datetime(2026, 12, 22, tzinfo=dt.timezone.utc)) < -90
    assert sc.halt().ok
    sc.s = replace(sc.s, scan_max_daily_loss_usd=50)
    assert not sc.halt().ok


def test_pick_skips_wide_books():
    book = {"bids": [{"px": px(0.88), "qty": "10"}], "offers": [{"px": px(0.90), "qty": "10"}]}
    assert pick_favorite(book, 0.85, 0.98, 0.25)[0] == "yes"
    wide = {"bids": [{"px": px(0.50), "qty": "10"}], "offers": [{"px": px(0.90), "qty": "10"}]}
    assert pick_favorite(wide, 0.85, 0.98, 0.25) is None


def test_game_start_sets_horizon_for_sports():
    """A game today counts even when its listed end date is weeks away."""
    import datetime as dt
    from polyedge.scanner import Scanner

    now = dt.datetime(2026, 12, 22, 3, 0, tzinfo=dt.timezone.utc)
    far = (now + dt.timedelta(days=20)).isoformat()

    class MD:
        def list_markets(self, limit, offset):
            if offset:
                return []
            return [
                {"slug": "live-game", "end_date": far, "game_start_time": (now - dt.timedelta(hours=1)).isoformat(), "yes_price": 0.9},
                {"slug": "old-game", "end_date": far, "game_start_time": (now - dt.timedelta(hours=9)).isoformat(), "yes_price": 0.9},
                {"slug": "future-cup", "end_date": far, "game_start_time": None, "yes_price": 0.9},
            ]

    class J:
        def log(self, *a, **k):
            pass

    from polyedge.config import Settings
    s = Settings()
    sc = Scanner.__new__(Scanner)
    sc.s, sc.md, sc.journal, sc.clock = s, MD(), J(), lambda: now.timestamp()
    sc.stats, sc._sampled = {}, False
    assert [m["slug"] for m in sc.candidates()] == ["live-game"]


def test_30_percent_holds_when_live_balance_lags(env):
    """The live account balance stays put for a while after a fill; that must not raise the ceiling."""
    ms = [_market(env, f"fav{i}", 0.90, 0.12) for i in range(3)]
    sc = _scanner(env, ms)
    start = env.broker.total_cash()
    env.broker.total_cash = lambda: start  # lagging balance, as the live API reports it
    sc.scan_once()
    for t in sc.trades:
        assert t["contracts"] * 0.90 <= 0.30 * start + 1


def test_no_book_reads_without_cash(env):
    sc = _scanner(env, [_market(env, "fav", 0.90, 0.12)])
    env.broker.cash = lambda: 0.19
    calls = []
    env.md.book = lambda slug: calls.append(slug) or {}
    assert sc.scan_once() == 0
    assert calls == []
