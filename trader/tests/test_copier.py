from datetime import datetime, timezone

import pytest

from bot_trader.config import ConfigError, CopyParams, Settings, load_settings
from bot_trader.copier import (
    Mirror,
    fetch_candidates,
    parse_candidate,
    parse_mirrors,
    plan_review,
    rejection,
    select,
)

NOW = datetime(2026, 12, 1, tzinfo=timezone.utc)


def item(name, **kw):
    """Un inversor como lo devuelve /api/v2/portfolios/rankings (unidades de eToro)."""
    base = {
        "userName": name, "cid": abs(hash(name)) % 10**7, "riskScore": 4, "maxMonthlyRiskScore": 5,
        "annualizedReturn": 0.18, "peakToValley": -14.0, "profitableMonthsPct": 70.0, "copiers": 3000,
        "firstActivity": "2019-03-01T00:00:00Z", "highLeveragePct": 0.0, "copyInvestmentPct": 0.0,
        "gain": 18.0,
    }
    base.update(kw)
    return base


def test_parse_candidate_normalizes_units():
    c = parse_candidate(item("ana", peakToValley=-18.5, profitableMonthsPct=65.0, highLeveragePct=4.0), NOW)
    assert c.username == "ana"
    assert c.drawdown == pytest.approx(0.185)
    assert c.profitable_months == pytest.approx(0.65)
    assert c.high_leverage == pytest.approx(0.04)
    assert c.annual_return == pytest.approx(0.18)
    assert c.years == pytest.approx(7.75, abs=0.05)
    assert parse_candidate({"riskScore": 4}, NOW) is None  # sin usuario no sirve


@pytest.mark.parametrize("kw, motivo", [
    ({"riskScore": 7}, "riesgo"),
    ({"riskScore": 1}, "riesgo"),
    ({"maxMonthlyRiskScore": 8}, "meses de riesgo"),
    ({"peakToValley": -40.0}, "cayó"),
    ({"profitableMonthsPct": 40.0}, "meses positivos"),
    ({"firstActivity": "2025-06-01T00:00:00Z"}, "historial"),
    ({"highLeveragePct": 30.0}, "apalancamiento"),
    ({"copiers": 50}, "copiadores"),
    ({"copyInvestmentPct": 90.0}, "copia a otros"),
    ({"annualizedReturn": -0.05}, "no gana"),
])
def test_filters_reject_risky_investors(kw, motivo):
    c = parse_candidate(item("x", **kw), NOW)
    assert motivo in rejection(c, CopyParams())


def test_select_prefers_return_per_drawdown_not_raw_gain():
    flashy = parse_candidate(item("flashy", annualizedReturn=0.40, peakToValley=-24.0, profitableMonthsPct=56.0), NOW)
    steady = parse_candidate(item("steady", annualizedReturn=0.20, peakToValley=-6.0, profitableMonthsPct=80.0), NOW)
    risky = parse_candidate(item("risky", annualizedReturn=0.90, riskScore=8), NOW)
    chosen = select([flashy, risky, steady], CopyParams(investors=2))
    assert [c.username for c in chosen] == ["steady", "flashy"]


def test_select_keeps_current_investor_within_tolerance():
    p = CopyParams(investors=2)
    # Ya lo copiamos; ahora cae 28 %: no pasa el filtro de 25 % para entrar, pero sí con tolerancia.
    old = parse_candidate(item("old", peakToValley=-28.0, annualizedReturn=0.08), NOW)
    better = [parse_candidate(item(f"new{i}", annualizedReturn=0.3), NOW) for i in range(3)]
    assert rejection(old, p) is not None
    chosen = select(better + [old], p, keep={"OLD"})
    assert chosen[0].username == "old"
    assert len(chosen) == 2


def test_plan_starts_copies_and_splits_capital():
    cands = [parse_candidate(item(f"inv{i}", annualizedReturn=0.1 + i / 100), NOW) for i in range(6)]
    plan = plan_review(cands, [], equity=100_000, cash=90_000, p=CopyParams(investors=4))
    assert len(plan.start) == 4
    assert all(amount == 22_500 for _, amount in plan.start)  # 90 000 de efectivo entre 4
    assert {c.username for c, _ in plan.start} == {"inv5", "inv4", "inv3", "inv2"}


def test_plan_respects_bot_share_and_minimum():
    cands = [parse_candidate(item(f"inv{i}"), NOW) for i in range(3)]
    p = CopyParams(investors=3, share=0.5)
    plan = plan_review(cands, [], equity=10_000, cash=10_000, p=p)
    assert sum(a for _, a in plan.start) == pytest.approx(5_000)  # la otra mitad queda para el bot
    plan = plan_review(cands, [], equity=1_000, cash=300, p=CopyParams(investors=3))
    assert len(plan.start) == 1 and plan.start[0][1] == 300  # 300 no alcanza para 3 copias de 200
    assert any("no alcanza" in n for n in plan.notes)


def test_plan_stops_investor_that_turned_risky_and_keeps_good_ones():
    good = parse_candidate(item("good"), NOW)
    bad = parse_candidate(item("bad", riskScore=8), NOW)
    other = parse_candidate(item("other"), NOW)
    mirrors = [
        Mirror(1, "good", None, 1000, 1100),
        Mirror(2, "bad", None, 1000, 900),
        Mirror(3, "ghost", None, 1000, 1000),  # no está en el ranking: sin datos, se deja
    ]
    plan = plan_review([good, bad, other], mirrors, equity=10_000, cash=5_000, p=CopyParams(investors=3))
    assert [m.username for m, _ in plan.stop] == ["bad"]
    assert "riesgo" in plan.stop[0][1]
    assert {m.username for m in plan.keep} == {"good", "ghost"}
    # Se libera el cupo de "bad": entra "other" con un tercio del capital.
    assert [(c.username, a) for c, a in plan.start] == [("other", 3333.33)]


def test_parse_mirrors_from_portfolio():
    portfolio = {"mirrors": [
        {"mirrorID": 7, "parentUsername": "ana", "parentCID": 11, "initialInvestment": 1000,
         "depositSummary": 200, "withdrawalSummary": 0, "availableAmount": 300,
         "positions": [{"amount": 900, "unrealizedPnL": {"pnL": 50}}]},
        {"mirrorID": 8, "parentUsername": "bye", "pendingForClosure": True, "positions": []},
    ]}
    (m,) = parse_mirrors(portfolio)
    assert (m.mirror_id, m.username, m.invested, m.value) == (7, "ana", 1200, 1250)
    assert m.pnl == 50


class FakeClient:
    def __init__(self, pages):
        self.pages = pages
        self.calls = []

    def request(self, method, path, params=None, **kw):
        self.calls.append((method, path, dict(params or {})))
        page = int(params["page"])
        return {"results": self.pages[page - 1] if page <= len(self.pages) else [], "pagination": {}}


def test_fetch_candidates_reads_pages_only_with_get():
    client = FakeClient([[item("a"), item("b")], [item("c")]])
    out = fetch_candidates(client, CopyParams(page_size=2, pages=5), NOW)
    assert [c.username for c in out] == ["a", "b", "c"]
    assert all(m == "GET" for m, _, _ in client.calls)
    assert client.calls[0][2]["period"] == "OneYearAgo"
    assert len(client.calls) == 2  # la segunda página vino incompleta: no pide más


def test_copy_config_section(tmp_path):
    cfg = tmp_path / "e.toml"
    cfg.write_text('[general]\ncuenta = "papel"\n[copia]\ninversores = 3\nstop_copia = 0.3\n'
                   '[[activos]]\nsimbolo = "SPY"\n', encoding="utf-8")
    s = load_settings(cfg, env_file=tmp_path / "none.env")
    s.validate()
    assert (s.copy.investors, s.copy.copy_stop, s.copy.enabled) == (3, 0.3, False)
    s.copy.enabled = True
    with pytest.raises(ConfigError, match="cuenta de eToro"):
        s.validate()
    bad = Settings(assets=load_settings(cfg, env_file=tmp_path / "none.env").assets)
    bad.copy.copy_stop = 0.01
    with pytest.raises(ConfigError, match="stop_copia"):
        bad.validate()


def test_fetch_candidates_shrinks_page_and_stops_on_repeats():
    from bot_trader.etoro import EtoroError

    class Picky(FakeClient):
        def request(self, method, path, params=None, **kw):
            self.calls.append((method, path, dict(params or {})))
            if int(params["pageSize"]) > 50:
                raise EtoroError(400, "pageSize too big")
            return {"results": [item(f"u{i}") for i in range(50)]}  # ignora la página: siempre lo mismo

    client = Picky([])
    out = fetch_candidates(client, CopyParams(), NOW)
    assert len(out) == 50
    assert [c[2]["pageSize"] for c in client.calls] == ["100", "50", "50"]
