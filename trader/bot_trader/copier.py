"""Copy trading automático: elige a los mejores inversores de eToro y les reparte el capital.

Filosofía (la misma del bot): crecer de forma sostenible, no perseguir al que más ganó el último año.
Un inversor entra solo si cumple TODOS los filtros:
  - riesgo de eToro moderado (por defecto 3 a 5 de 10) y sin meses de riesgo extremo;
  - varios años operando (no un golpe de suerte de un año);
  - caída máxima (peak to valley) acotada;
  - mayoría de meses en ganancia;
  - poco apalancamiento alto;
  - muchos copiadores (otros ya confían en él) y que opere él mismo, no copiando a otros.
Entre los que pasan, se ordenan por rendimiento anual dividido por su peor caída (tipo Calmar),
ponderado por la constancia (meses positivos).

Al revisar se usa histéresis: a un inversor que ya copias no se le deja solo por bajar en el
ranking; se le deja si deja de cumplir los filtros (con un margen). Así no se paga entrar y salir.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone

from bot_trader.config import CopyParams
from bot_trader.etoro import ci_get, parse_datetime

RANKINGS_PATH = "/api/v2/portfolios/rankings"
PERIODS = ("CurrYear", "LastYear", "OneYearAgo", "SixMonthsAgo", "LastTwoYears")


@dataclass
class Candidate:
    username: str
    cid: int | None
    risk: float
    max_monthly_risk: float
    annual_return: float  # fracción por año
    drawdown: float  # fracción positiva (0.18 = cayó 18 %)
    profitable_months: float  # fracción
    copiers: int
    years: float
    high_leverage: float  # fracción
    copying_others: float  # fracción
    gain: float | None = None
    raw: dict = field(default_factory=dict, repr=False)

    @property
    def score(self) -> float:
        """Rendimiento por unidad de caída, premiando la constancia."""
        return self.annual_return / max(self.drawdown, 0.05) * self.profitable_months

    def line(self) -> str:
        return (
            f"{self.username}: riesgo {self.risk:.0f}, {self.annual_return * 100:+.1f} %/año, "
            f"caída máx {self.drawdown * 100:.1f} %, meses positivos {self.profitable_months * 100:.0f} %, "
            f"{self.years:.1f} años, {self.copiers:,} copiadores"
        )


def _pct(value, default: float = 0.0) -> float:
    """Valores que eToro da en porcentaje (75.0 = 75 %) pasados a fracción."""
    try:
        return float(value) / 100.0
    except (TypeError, ValueError):
        return default


def _num(value, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def parse_candidate(item: dict, now: datetime | None = None) -> Candidate | None:
    """Un inversor del ranking de eToro, con unidades normalizadas. None si falta lo esencial."""
    username = ci_get(item, "userName", "username", "user_name", "customerName", default="") or ""
    if not username:
        return None
    now = now or datetime.now(timezone.utc)
    years = 0.0
    first = ci_get(item, "firstActivity", "registrationDate", default=None)
    if first:
        try:
            years = (now - parse_datetime(str(first))).days / 365.25
        except ValueError:
            years = 0.0
    cid = ci_get(item, "cid", "customerId", default=None)
    gain = ci_get(item, "gain", default=None)
    return Candidate(
        username=str(username),
        cid=int(cid) if isinstance(cid, (int, float)) else None,
        risk=_num(ci_get(item, "riskScore"), 10),
        max_monthly_risk=_num(ci_get(item, "maxMonthlyRiskScore"), 10),
        annual_return=_num(ci_get(item, "annualizedReturn")),  # ya viene en fracción (0.24 = 24 %)
        drawdown=abs(_pct(ci_get(item, "peakToValley"), -1.0)),  # viene en %: -18.5
        profitable_months=_pct(ci_get(item, "profitableMonthsPct")),
        copiers=int(_num(ci_get(item, "copiers"))),
        years=years,
        high_leverage=_pct(ci_get(item, "highLeveragePct")),
        copying_others=_pct(ci_get(item, "copyInvestmentPct")),
        gain=_num(gain) if gain is not None else None,
        raw=item,
    )


def rejection(c: Candidate, p: CopyParams, tolerance: float = 1.0) -> str | None:
    """Por qué un inversor no sirve (None = sirve). `tolerance` > 1 afloja los filtros."""
    t = tolerance
    if c.risk < p.min_risk / t or c.risk > p.max_risk * t:
        return f"riesgo {c.risk:.0f} fuera de {p.min_risk}-{p.max_risk}"
    if c.max_monthly_risk > p.max_monthly_risk * t:
        return f"tuvo meses de riesgo {c.max_monthly_risk:.0f}"
    if c.drawdown > p.max_drawdown * t:
        return f"cayó {c.drawdown * 100:.0f} % desde un máximo"
    if c.profitable_months < p.min_profitable_months / t:
        return f"solo {c.profitable_months * 100:.0f} % de meses positivos"
    if c.years < p.min_years / t:
        return f"solo {c.years:.1f} años de historial"
    if c.high_leverage > p.max_high_leverage * t:
        return f"{c.high_leverage * 100:.0f} % de operaciones con apalancamiento alto"
    if c.copiers < p.min_copiers / t:
        return f"solo {c.copiers} copiadores"
    if c.copying_others > p.max_copying_others * t:
        return f"{c.copying_others * 100:.0f} % de su cartera copia a otros"
    if c.annual_return <= 0:
        return "no gana dinero en el periodo"
    return None


def select(candidates: list[Candidate], p: CopyParams, keep: set[str] | None = None) -> list[Candidate]:
    """Los mejores `p.investors`. Los de `keep` (ya copiados) se quedan si siguen siendo aceptables."""
    keep = {k.lower() for k in (keep or set())}
    seen: set[str] = set()
    unique = []
    for c in candidates:
        if c.username.lower() not in seen:
            seen.add(c.username.lower())
            unique.append(c)
    kept = [c for c in unique if c.username.lower() in keep and rejection(c, p, p.tolerance) is None]
    fresh = sorted(
        (c for c in unique if c.username.lower() not in keep and rejection(c, p) is None),
        key=lambda c: c.score, reverse=True,
    )
    kept.sort(key=lambda c: c.score, reverse=True)
    return (kept + fresh)[: p.investors]


def fetch_candidates(client, p: CopyParams, now: datetime | None = None) -> list[Candidate]:
    """Lee varias páginas del ranking de eToro (solo lectura)."""
    from bot_trader.etoro import EtoroError

    out: list[Candidate] = []
    seen: set[str] = set()
    size = p.page_size
    page = 1
    while page <= p.pages:
        try:
            data = client.request("GET", RANKINGS_PATH, params={
                "period": p.period, "pageSize": str(size), "page": str(page),
            })
        except EtoroError as exc:
            # Si el tamaño de página es demasiado grande, se reintenta con uno menor.
            if exc.status == 400 and page == 1 and size > 20:
                size = 50 if size > 50 else 20
                continue
            if out:
                break
            raise
        items = ci_get(data, "results", "items", "data", default=[]) or []
        new = 0
        for item in items:
            if isinstance(item, dict):
                c = parse_candidate(item, now)
                if c is not None and c.username.lower() not in seen:
                    seen.add(c.username.lower())
                    out.append(c)
                    new += 1
        if len(items) < size or new == 0:
            break  # última página, o eToro ignora el número de página y repite lo mismo
        page += 1
    return out


@dataclass
class Mirror:
    """Una copia activa en la cuenta."""
    mirror_id: int
    username: str
    cid: int | None
    invested: float
    value: float
    stop_amount: float | None = None

    @property
    def pnl(self) -> float:
        return self.value - self.invested


def parse_mirrors(portfolio: dict) -> list[Mirror]:
    out = []
    for m in ci_get(portfolio, "mirrors", default=[]) or []:
        mid = ci_get(m, "mirrorID", "mirrorId")
        if mid is None:
            continue
        invested = _num(ci_get(m, "initialInvestment"))
        invested += _num(ci_get(m, "depositSummary")) - _num(ci_get(m, "withdrawalSummary"))
        available = _num(ci_get(m, "availableAmount"))
        positions = ci_get(m, "positions", default=[]) or []
        in_positions = sum(_num(ci_get(pos, "amount")) for pos in positions)
        pnl = sum(_num(ci_get(ci_get(pos, "unrealizedPnL", default={}) or {}, "pnL")) for pos in positions)
        if ci_get(m, "pendingForClosure", default=False) or ci_get(m, "mirrorStatusID", default=0) == 2:
            continue  # ya se está cerrando
        value = available + in_positions + pnl
        out.append(Mirror(
            mirror_id=int(mid),
            username=str(ci_get(m, "parentUsername", "parentUserName", default="") or ""),
            cid=ci_get(m, "parentCID", "parentCid", default=None),
            invested=invested,
            value=value,
            stop_amount=ci_get(m, "stopLossAmount", default=None),
        ))
    return out


@dataclass
class CopyPlan:
    """Qué hacer en una revisión."""
    start: list[tuple[Candidate, float]] = field(default_factory=list)  # (inversor, monto)
    stop: list[tuple[Mirror, str]] = field(default_factory=list)  # (copia, motivo)
    keep: list[Mirror] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


def plan_review(
    candidates: list[Candidate],
    mirrors: list[Mirror],
    equity: float,
    cash: float,
    p: CopyParams,
    bot_invested: float = 0.0,
) -> CopyPlan:
    """Decide qué copias dejar, cuáles cortar y a quién empezar a copiar, y con cuánto."""
    plan = CopyPlan()
    by_name = {c.username.lower(): c for c in candidates}
    current = {m.username.lower() for m in mirrors}
    chosen = select(candidates, p, keep=current)
    chosen_names = {c.username.lower() for c in chosen}
    for m in mirrors:
        name = m.username.lower()
        if name in chosen_names:
            plan.keep.append(m)
            continue
        c = by_name.get(name)
        if c is None:
            # No aparece en el ranking revisado: no hay datos para juzgarlo; se deja.
            plan.keep.append(m)
            plan.notes.append(f"{m.username}: no aparece en el ranking revisado, se mantiene")
            continue
        reason = rejection(c, p, p.tolerance) or "hay mejores opciones y sobra un cupo"
        plan.stop.append((m, reason))
    # Lo que devuelve una copia cortada llega cuando eToro termina de cerrarla: se usa en la
    # próxima revisión (que se adelanta sola mientras haya cupos libres y efectivo).
    slots = p.investors - len(plan.keep)
    target_each = equity * p.share / max(p.investors, 1)
    # Efectivo que se le guarda al bot de tendencia (su parte menos lo que ya tiene invertido).
    reserved = max(equity * (1 - p.share) - bot_invested, 0.0)
    budget = max(cash - reserved, 0.0)
    already = {m.username.lower() for m in plan.keep}
    new = [c for c in chosen if c.username.lower() not in already][: max(slots, 0)]
    for i, c in enumerate(new):
        left = len(new) - i
        amount = min(target_each, budget / left)
        if amount < p.min_amount:
            plan.notes.append(f"no alcanza el efectivo para copiar a {c.username} (mínimo {p.min_amount:.0f} USD)")
            continue
        amount = round(amount, 2)
        plan.start.append((c, amount))
        budget -= amount
    if not chosen:
        plan.notes.append("ningún inversor del ranking cumple los filtros")
    return plan
