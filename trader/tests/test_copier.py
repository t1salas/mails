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


def test_units_are_detected_from_the_whole_ranking():
    from bot_trader.copier import parse_rankings

    # Todos en fracción (0.7 = 70 %): no se debe dividir otra vez por 100.
    raw = [item(f"f{i}", profitableMonthsPct=0.7, peakToValley=-0.12, highLeveragePct=0.0) for i in range(3)]
    (c, *_) = parse_rankings(raw, NOW)
    assert c.profitable_months == pytest.approx(0.7) and c.drawdown == pytest.approx(0.12)
    raw = [item(f"p{i}", profitableMonthsPct=70.0, peakToValley=-12.0) for i in range(3)]
    (c, *_) = parse_rankings(raw, NOW)
    assert c.profitable_months == pytest.approx(0.7) and c.drawdown == pytest.approx(0.12)


def test_years_filter_skipped_when_dates_are_only_the_ranking_period():
    from bot_trader.copier import filter_counts, parse_rankings

    raw = [item(f"y{i}", firstActivity="2025-12-05T00:00:00Z") for i in range(3)]
    cands = parse_rankings(raw, NOW)
    assert all(c.years is None for c in cands)
    assert rejection(cands[0], CopyParams()) is None
    assert filter_counts(cands, CopyParams())["años"] == 3


class FakeJournal:
    def __init__(self):
        self.data = {}

    def get(self, key, default=None):
        return self.data.get(key, default)

    def set(self, key, value):
        self.data[key] = value

    def items(self, prefix):
        return sorted((k, v) for k, v in self.data.items() if k.startswith(prefix))


class FakeAccount:
    def __init__(self, equity, cash, positions=()):
        self.equity, self.cash, self.positions = equity, cash, list(positions)


class FakeBroker:
    real_money = False

    def __init__(self, equity=100_000, cash=80_000):
        self.acc = FakeAccount(equity, cash)

    def account(self, prices):
        return self.acc


class CopyClient:
    """eToro de mentira: ranking, cartera y la orden de copia. `non_pi` = usuarios que tu cuenta no
    puede copiar (eToro responde isSuccess False con el código 972)."""

    def __init__(self, ranking, non_pi=()):
        self.ranking = ranking
        self.non_pi = set(non_pi)
        self.mirrors = []
        self.calls = []
        self.outcomes = {}

    def request(self, method, path, params=None, body=None, request_id=None):
        self.calls.append((method, path, body, request_id))
        if path.endswith("/rankings"):
            return {"results": self.ranking if params["page"] == "1" else []}
        if method == "POST":
            name = body["ParentUsername"]
            if name in self.non_pi:
                self.outcomes[body["ReferenceID"]] = {
                    "isSuccess": False, "errorMessageCode": 972, "parentUsername": name,
                    "failReason": "Mirror Register Validation Failure. ... blocked from copy non PIs users"}
            else:
                self.outcomes[body["ReferenceID"]] = {"isSuccess": True, "parentUsername": name}
                self.mirrors.append({"mirrorID": len(self.mirrors) + 1, "parentUsername": name,
                                     "stopLossPercentage": body["StopLossPercentage"], "positions": [],
                                     "availableAmount": body["Amount"], "initialInvestment": body["Amount"]})
            return {"referenceId": body["ReferenceID"]}
        if method == "GET" and "/trading/copy/" in path:
            return self.outcomes[path.rsplit("/", 1)[1]]
        raise AssertionError(path)

    def portfolio(self):
        return {"mirrors": self.mirrors}


def manager(ranking, enabled=True, non_pi=(), account="real", **params):
    from bot_trader.copier import CopyManager

    s = Settings(account=account)
    s.copy.enabled = enabled
    for k, v in params.items():
        setattr(s.copy, k, v)
    client = CopyClient(ranking, non_pi)
    return CopyManager(s, client, FakeJournal(), FakeBroker(), clock=lambda: NOW, sleep=lambda _: None), client


def test_review_starts_copies_with_valid_body_and_confirms():
    ranking = [item(f"inv{i}", annualizedReturn=0.1 + i / 100) for i in range(6)]
    m, client = manager(ranking, investors=3)
    lines = m.review(execute=True)
    posts = [c for c in client.calls if c[0] == "POST"]
    assert len(posts) == 3
    for _, path, body, rid in posts:
        assert path == "/api/v2/trading/copy"
        assert 0 < len(body["ReferenceID"]) <= 35 and rid == body["ReferenceID"]
        assert body["Amount"] == pytest.approx(80_000 / 3, abs=0.01)
        assert body["StopLossPercentage"] == 25
        # Siempre por nombre: el cid del ranking apuntaba a otra persona.
        assert body["ParentUsername"].startswith("inv") and "ParentCID" not in body
    text = "\n".join(lines)
    assert "COPIANDO a inv5" in text and "eToro lo confirmó" in text
    assert m.journal.get("copia:ultima_revision") == NOW.isoformat()
    # Ya hay 3 copias y se acaba de revisar: no toca otra revisión hasta dentro de 30 días.
    assert m.maybe_review() == []


def test_rejected_copy_is_not_reported_as_done_and_next_investor_is_tried():
    ranking = [item(f"inv{i}", annualizedReturn=0.1 + i / 100) for i in range(6)]
    # inv5 e inv4 son los mejores, pero tu cuenta no puede copiarlos (no son Popular Investors).
    m, client = manager(ranking, investors=2, non_pi={"inv5", "inv4"})
    text = "\n".join(m.review(execute=True))
    assert "COPIANDO a inv5" not in text and "eToro no deja copiar a inv5" in text
    assert "COPIANDO a inv3" in text and "COPIANDO a inv2" in text
    assert {mi["parentUsername"] for mi in client.mirrors} == {"inv3", "inv2"}
    assert set(m.blocked(NOW)) == {"inv5", "inv4"}
    # En la próxima revisión ya no se intenta con los rechazados.
    client.mirrors.clear()
    client.calls.clear()
    m.review(execute=True)
    tried = {c[2]["ParentUsername"] for c in client.calls if c[0] == "POST"}
    assert not tried & {"inv5", "inv4"}


def test_all_rejected_says_money_is_still_cash_and_stops_trying():
    ranking = [item(f"inv{i}") for i in range(30)]
    m, client = manager(ranking, investors=4, non_pi={f"inv{i}" for i in range(30)}, max_attempts=6)
    text = "\n".join(m.review(execute=True))
    assert len([c for c in client.calls if c[0] == "POST"]) == 6
    assert "NO se pudo iniciar ninguna copia" in text and "me detengo" in text


def test_review_is_skipped_when_disabled_and_dry_run_sends_nothing():
    ranking = [item("a")]
    m, client = manager(ranking, enabled=False)
    assert m.maybe_review() == []
    assert client.calls == []
    m, client = manager(ranking)
    lines = m.review(execute=False)
    assert any("copiaría a a" in ln for ln in lines)
    assert all(c[0] == "GET" for c in client.calls)
    assert "copia:ultima_revision" not in m.journal.data


def test_is_due_retries_daily_while_slots_are_free():
    from datetime import timedelta

    m, _ = manager([item("a")], investors=4)
    assert m.is_due(NOW, mirrors=0, free_cash=0)  # nunca revisado
    m.journal.set("copia:ultima_revision", (NOW - timedelta(hours=5)).isoformat())
    assert not m.is_due(NOW, mirrors=2, free_cash=10_000)  # hace poco
    m.journal.set("copia:ultima_revision", (NOW - timedelta(days=2)).isoformat())
    assert m.is_due(NOW, mirrors=2, free_cash=10_000)  # cupos libres y efectivo
    assert not m.is_due(NOW, mirrors=4, free_cash=10_000)  # todo lleno: espera la revisión mensual
    m.journal.set("copia:ultima_revision", (NOW - timedelta(days=31)).isoformat())
    assert m.is_due(NOW, mirrors=4, free_cash=0)


def test_rejects_investor_that_lost_in_the_period_despite_good_history():
    c = parse_candidate(item("fading", annualizedReturn=0.24, gain=-0.28), NOW)
    assert "perdió 28 %" in rejection(c, CopyParams())
    assert rejection(parse_candidate(item("ok", gain=0.04), NOW), CopyParams()) is None


def test_copies_text_shows_invested_vs_waiting():
    from bot_trader.copier import copies_text

    portfolio = {"credit": 1500.0, "mirrors": [
        {"mirrorID": 7, "parentUsername": "ana", "initialInvestment": 18000, "availableAmount": 12000,
         "stopLossPercentage": 25.0, "copyExistingPositions": False, "startedCopyDate": "2026-12-01T20:40:00Z",
         "positions": [{"amount": 6000, "unrealizedPnL": {"pnL": 120}}]},
    ]}
    text = copies_text(portfolio)
    assert "ana: 18,120.00 USD (+120.00)" in text
    assert "1 operaciones con 6,000.00 (33 % invertido), 12,000.00 esperando" in text
    assert "solo copia operaciones NUEVAS" in text and "stop 25.0 %" in text
    assert "Efectivo libre fuera de las copias: 1,500.00" in text
    assert "Sin copias" in copies_text({"credit": 10.0, "mirrors": []})


def test_blocked_investors_persist_in_real_journal_and_expire(tmp_path):
    from datetime import timedelta

    from bot_trader.copier import CopyManager
    from bot_trader.db import Journal

    j = Journal(tmp_path / "j.db", "demo")
    j.set("copia:no_copiable:ana", f"{NOW.isoformat()} no es PI")
    j.set("copia:no_copiable:old", f"{(NOW - timedelta(days=40)).isoformat()} no es PI")
    j.set("otra:cosa", "x")
    m = CopyManager(Settings(), None, j, FakeBroker(), clock=lambda: NOW, sleep=lambda _: None)
    assert m.blocked(NOW) == {"ana": "no es PI"}  # el de hace 40 días se vuelve a intentar


def test_demo_account_never_sends_copy_orders_and_recommends_monthly():
    """La orden de copia de eToro va a la cuenta REAL aunque se use la demo: en demo solo se recomienda."""
    from datetime import timedelta

    ranking = [item(f"inv{i}", annualizedReturn=0.1 + i / 100) for i in range(5)]
    m, client = manager(ranking, account="demo", investors=2)
    lines = m.maybe_review()
    text = "\n".join(lines)
    assert "solo copia en la cuenta real" in text
    assert "copiaría a inv4" in text and "copiaría a inv3" in text and "Copy Stop Loss 25 %" in text
    assert m.maybe_review() == []  # no repite la recomendación hasta el próximo periodo
    m.clock = lambda: NOW + timedelta(days=31)
    assert m.maybe_review()
    assert "cuenta REAL" in m.review(execute=True)[0]
    assert not [c for c in client.calls if c[0] == "POST"]
