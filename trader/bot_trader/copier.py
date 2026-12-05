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
    years: float | None  # None = el ranking no dice desde cuándo invierte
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
            f"{self.username}: riesgo {self.risk:.0f}, {self.annual_return * 100:+.1f} %/año"
            + (f" (último periodo {self.gain * 100:+.1f} %)" if self.gain is not None else "") + ", "
            f"caída máx {self.drawdown * 100:.1f} %, meses positivos {self.profitable_months * 100:.0f} %, "
            + (f"{self.years:.1f} años, " if self.years is not None else "")
            + f"{self.copiers:,} copiadores"
        )


# Campos que eToro puede dar en porcentaje (75.0) o en fracción (0.75). La escala se deduce
# mirando a todos los inversores del ranking: si alguno pasa de 1, vienen en porcentaje.
PCT_FIELDS = ("peakToValley", "profitableMonthsPct", "highLeveragePct", "copyInvestmentPct")


def infer_scales(items: list[dict]) -> dict[str, float]:
    scales = {}
    for name in PCT_FIELDS:
        values = [abs(_num(ci_get(i, name), 0.0)) for i in items if isinstance(i, dict)]
        scales[name] = 100.0 if any(v > 1.0 for v in values) else 1.0
    return scales


def _pct(value, scale: float = 100.0, default: float = 0.0) -> float:
    """Un porcentaje de eToro pasado a fracción."""
    try:
        return float(value) / scale
    except (TypeError, ValueError):
        return default


def _num(value, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _years_since(value, now: datetime) -> float:
    if not value:
        return 0.0
    try:
        return max((now - parse_datetime(str(value))).days / 365.25, 0.0)
    except ValueError:
        return 0.0


def parse_candidate(item: dict, now: datetime | None = None, scales: dict | None = None) -> Candidate | None:
    """Un inversor del ranking de eToro, con unidades normalizadas. None si falta lo esencial."""
    username = ci_get(item, "userName", "username", "user_name", "customerName", default="") or ""
    if not username:
        return None
    now = now or datetime.now(timezone.utc)
    sc = {name: 100.0 for name in PCT_FIELDS}
    sc.update(scales or {})
    years = max(
        _years_since(ci_get(item, "registrationDate", "joinDate", default=None), now),
        _years_since(ci_get(item, "firstActivity", default=None), now),
        _num(ci_get(item, "weeksSinceRegistration", default=0)) / 52.18,
    )
    cid = ci_get(item, "cid", "customerId", default=None)
    gain = ci_get(item, "gain", default=None)
    return Candidate(
        username=str(username),
        cid=int(cid) if isinstance(cid, (int, float)) else None,
        risk=_num(ci_get(item, "riskScore"), 10),
        max_monthly_risk=_num(ci_get(item, "maxMonthlyRiskScore"), 10),
        annual_return=_num(ci_get(item, "annualizedReturn")),  # ya viene en fracción (0.24 = 24 %)
        drawdown=abs(_pct(ci_get(item, "peakToValley"), sc["peakToValley"], -1.0)),
        profitable_months=_pct(ci_get(item, "profitableMonthsPct"), sc["profitableMonthsPct"]),
        copiers=int(_num(ci_get(item, "copiers"))),
        years=years,
        high_leverage=_pct(ci_get(item, "highLeveragePct"), sc["highLeveragePct"]),
        copying_others=_pct(ci_get(item, "copyInvestmentPct"), sc["copyInvestmentPct"]),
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
    if c.years is not None and c.years < p.min_years / t:
        return f"solo {c.years:.1f} años de historial"
    if c.high_leverage > p.max_high_leverage * t:
        return f"{c.high_leverage * 100:.0f} % de operaciones con apalancamiento alto"
    if c.copiers < p.min_copiers / t:
        return f"solo {c.copiers} copiadores"
    if c.copying_others > p.max_copying_others * t:
        return f"{c.copying_others * 100:.0f} % de su cartera copia a otros"
    if c.annual_return <= 0:
        return "no gana dinero en su historial"
    # A quien ya copias se le tolera hasta 10 % de pérdida en el periodo antes de dejarlo.
    if c.gain is not None and c.gain < p.min_period_gain - (0.10 if t > 1 else 0.0):
        return f"perdió {abs(c.gain) * 100:.0f} % en el periodo del ranking"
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


def fetch_rankings(client, p: CopyParams) -> list[dict]:
    """Lee varias páginas del ranking de eToro (solo lectura) y devuelve los inversores crudos."""
    from bot_trader.etoro import EtoroError

    out: list[dict] = []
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
            if not isinstance(item, dict):
                continue
            name = str(ci_get(item, "userName", "username", "cid", default="")).lower()
            if name and name not in seen:
                seen.add(name)
                out.append(item)
                new += 1
        if len(items) < size or new == 0:
            break  # última página, o eToro ignora el número de página y repite lo mismo
        page += 1
    return out


def parse_rankings(items: list[dict], now: datetime | None = None) -> list[Candidate]:
    scales = infer_scales(items)
    out = [c for c in (parse_candidate(i, now, scales) for i in items) if c is not None]
    # Si nadie pasa de ~1.5 años, la fecha es el inicio del periodo del ranking, no de su historial:
    # no sirve para medir experiencia y ese filtro se omite.
    if out and max((c.years or 0.0) for c in out) < 1.5:
        for c in out:
            c.years = None
    return out


def fetch_candidates(client, p: CopyParams, now: datetime | None = None) -> list[Candidate]:
    return parse_rankings(fetch_rankings(client, p), now)


def filter_counts(candidates: list[Candidate], p: CopyParams) -> dict[str, int]:
    """Cuántos inversores pasa cada filtro por separado (para entender qué tan estricto es)."""
    checks = {
        "riesgo": lambda c: p.min_risk <= c.risk <= p.max_risk,
        "riesgo mensual": lambda c: c.max_monthly_risk <= p.max_monthly_risk,
        "caída máxima": lambda c: c.drawdown <= p.max_drawdown,
        "meses positivos": lambda c: c.profitable_months >= p.min_profitable_months,
        "años": lambda c: c.years is None or c.years >= p.min_years,
        "apalancamiento": lambda c: c.high_leverage <= p.max_high_leverage,
        "copiadores": lambda c: c.copiers >= p.min_copiers,
        "copia a otros": lambda c: c.copying_others <= p.max_copying_others,
        "gana": lambda c: c.annual_return > 0,
        "gana en el periodo": lambda c: c.gain is None or c.gain >= p.min_period_gain,
    }
    return {name: sum(1 for c in candidates if ok(c)) for name, ok in checks.items()}


@dataclass
class Mirror:
    """Una copia activa en la cuenta."""
    mirror_id: int
    username: str
    cid: int | None
    invested: float
    value: float
    stop_amount: float | None = None
    available: float = 0.0  # efectivo dentro de la copia que aún no está en operaciones
    in_positions: float = 0.0
    n_positions: int = 0
    stop_pct: float | None = None
    copy_existing: bool | None = None
    paused: bool = False
    started: str = ""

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
            available=available,
            in_positions=in_positions,
            n_positions=len(positions),
            stop_pct=ci_get(m, "stopLossPercentage", default=None),
            copy_existing=ci_get(m, "copyExistingPositions", default=None),
            paused=bool(ci_get(m, "isPaused", default=False)),
            started=str(ci_get(m, "startedCopyDate", default="") or "")[:16],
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


# --- ejecución ---------------------------------------------------------------------------

COPY_PATH = "/api/v2/trading/copy"  # POST inicia o edita una copia; GET /{ReferenceID} dice cómo terminó
# OJO: esta ruta no distingue demo de real y, probada desde la cuenta demo, eToro revisó el saldo de
# la cuenta REAL. Por eso el bot solo ejecuta copias con cuenta = "real" (y sus topes de dinero real).
COPY_TARGETS_REAL_ACCOUNT = True
DEMO_NOTICE_KEY = "copia:ultima_recomendacion"
DEMO_NOTICE = ("Copy trading en pausa: la orden de copia de la API de eToro opera sobre tu cuenta REAL, "
               "no sobre la demo (eToro revisó el saldo de la cuenta real). Con cuenta demo el bot no "
               "ejecuta copias; elegir-copia sigue mostrando a quién copiaría.")
LAST_REVIEW_KEY = "copia:ultima_revision"


def copy_body(c: Candidate, amount: float, p: CopyParams, reference: str) -> dict:
    """Cuerpo de la orden de copia. eToro valida Amount, ReferenceID (máx. 35 caracteres) y
    ParentCID o ParentUsername. Se usa SIEMPRE el nombre de usuario: el `cid` del ranking no es
    el número de cliente que usa la orden de copia (apuntaba a otra persona)."""
    return {
        "ReferenceID": reference,
        "Amount": round(amount, 2),
        "ParentUsername": c.username,
        "StopLossPercentage": round(p.copy_stop * 100, 2),
        "CopyExistingPositions": True,  # entra también a lo que ya tiene abierto: el dinero se mueve ya
    }


# Rechazos que dependen del inversor elegido (no de tu cuenta): se prueba con el siguiente.
INVESTOR_REJECTIONS = (972,)
BLOCKED_PREFIX = "copia:no_copiable:"
BLOCK_DAYS = 30


def outcome_status(outcome) -> tuple[str, str]:
    """('ok' | 'rechazada' | 'pendiente', detalle) a partir de la respuesta de eToro."""
    if isinstance(outcome, dict):
        ok = ci_get(outcome, "isSuccess", default=None)
        if ok is True:
            return "ok", ""
        if ok is False:
            code = ci_get(outcome, "errorMessageCode", default="")
            reason = ci_get(outcome, "failReason", "errorMessage", default="") or ""
            return "rechazada", f"código {code}: {reason}"
    return "pendiente", _brief(outcome)


def _brief(data, limit: int = 160) -> str:
    text = str(data)
    return text if len(text) <= limit else text[: limit - 1] + "…"


class CopyManager:
    """Revisa el ranking, decide y ejecuta las copias. Lo llama el agente en cada ciclo."""

    def __init__(self, settings, client, journal, broker, clock=None, sleep=None):
        import time

        self.s = settings
        self.p: CopyParams = settings.copy
        self.client = client
        self.journal = journal
        self.broker = broker
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self.sleep = sleep or time.sleep

    def last_review(self) -> datetime | None:
        raw = self.journal.get(LAST_REVIEW_KEY)
        return parse_datetime(raw) if raw else None

    def is_due(self, now: datetime, mirrors: int, free_cash: float) -> bool:
        last = self.last_review()
        if last is None:
            return True
        days = (now - last).total_seconds() / 86400
        if days >= self.p.review_days:
            return True
        # Cupos libres con efectivo disponible: se reintenta una vez al día, no cada ciclo.
        return mirrors < self.p.investors and free_cash >= self.p.min_amount and days >= 1

    def can_execute(self) -> bool:
        return not COPY_TARGETS_REAL_ACCOUNT or self.s.account == "real"

    def maybe_review(self) -> list[str]:
        """Revisa solo si toca. Devuelve líneas para el aviso (vacío = no hubo revisión)."""
        if not self.p.enabled:
            return []
        if not self.can_execute():
            return self._advise()
        account = self.broker.account({})
        mirrors = parse_mirrors(self.client.portfolio())
        bot_invested = sum(pos.amount for pos in account.positions)
        reserved = max(account.equity * (1 - self.p.share) - bot_invested, 0.0)
        if not self.is_due(self.clock(), len(mirrors), account.cash - reserved):
            return []
        return self.review(execute=True)

    def _advise(self) -> list[str]:
        """Cuenta demo: la API no puede copiar ahí, así que el bot recomienda y tú copias en la app.
        Se avisa la primera vez y luego una vez por periodo de revisión."""
        now = self.clock()
        raw = self.journal.get(DEMO_NOTICE_KEY)
        if raw:
            try:
                if (now - parse_datetime(raw)).days < self.p.review_days:
                    return []
            except ValueError:
                pass
        lines = self.review(execute=False)
        self.journal.set(DEMO_NOTICE_KEY, now.isoformat())
        return [
            "Copy trading (cuenta demo): la API de eToro solo copia en la cuenta real, así que en la demo "
            "las copias las haces tú en la app. Mi recomendación de este mes:",
            *lines,
            f"En la app: busca a cada uno → Copiar → monto indicado → Copy Stop Loss {self.p.copy_stop * 100:.0f} % "
            "→ marca copiar operaciones abiertas. Luego /copias te muestra cómo van.",
        ]

    def blocked(self, now: datetime) -> dict[str, str]:
        """Inversores que eToro no te deja copiar (se reintentan pasados 30 días)."""
        out = {}
        for key, value in self.journal.items(BLOCKED_PREFIX):
            when, _, reason = value.partition(" ")
            try:
                if (now - parse_datetime(when)).days < BLOCK_DAYS:
                    out[key[len(BLOCKED_PREFIX):]] = reason
            except ValueError:
                continue
        return out

    def review(self, execute: bool) -> list[str]:
        if execute and not self.can_execute():
            return [DEMO_NOTICE]
        now = self.clock()
        all_candidates = fetch_candidates(self.client, self.p, now)
        blocked = self.blocked(now)
        candidates = [c for c in all_candidates if c.username.lower() not in blocked]
        mirrors = parse_mirrors(self.client.portfolio())
        account = self.broker.account({})
        bot_invested = sum(pos.amount for pos in account.positions)
        plan = plan_review(candidates, mirrors, account.equity, account.cash, self.p, bot_invested=bot_invested)
        passing = [c for c in candidates if rejection(c, self.p) is None]
        lines = [f"Copy trading: revisé {len(all_candidates)} inversores del ranking, "
                 f"{len(passing)} cumplen los filtros"
                 + (f" ({len(blocked)} descartados porque eToro no te deja copiarlos)" if blocked else "") + "."]
        for m in plan.keep:
            lines.append(f"  mantengo a {m.username}: {m.value:,.2f} USD ({m.pnl:+,.2f})")
        for m, reason in plan.stop:
            # La API no deja ver aún cómo cerrar una copia: se avisa para hacerlo en la app.
            lines.append(f"  conviene DEJAR de copiar a {m.username} ({reason}): hazlo en la app de eToro")
        # Suplentes: los siguientes del ranking, por si eToro rechaza a alguno de los elegidos.
        taken = {m.username.lower() for m in mirrors} | {c.username.lower() for c, _ in plan.start}
        bench = [c for c in sorted(passing, key=lambda c: c.score, reverse=True) if c.username.lower() not in taken]
        attempts = 0
        started = 0
        for c, amount in plan.start:
            if self.broker.real_money:
                amount = min(amount, self.s.risk.max_order_real)
            if not execute:
                lines.append(f"  copiaría a {c.line()} con {amount:,.2f} USD")
                continue
            while True:
                attempts += 1
                status, line = self._start(c, amount)
                lines.append(line)
                if status != "rechazada-inversor" or attempts >= self.p.max_attempts or not bench:
                    break
                c = bench.pop(0)  # eToro no deja copiar a ese: se prueba con el siguiente
            if status == "ok":
                started += 1
            if status == "rechazada-cuenta" or attempts >= self.p.max_attempts:
                lines.append("  me detengo aquí en esta revisión para no insistir con órdenes rechazadas")
                break
        for n in plan.notes:
            lines.append(f"  nota: {n}")
        if execute:
            self.journal.set(LAST_REVIEW_KEY, now.isoformat())
            if plan.start and started == 0:
                lines.append("  NO se pudo iniciar ninguna copia: el dinero sigue como efectivo en tu cuenta.")
        if not (plan.start or plan.stop):
            lines.append("  sin cambios")
        return lines

    def _start(self, c: Candidate, amount: float) -> tuple[str, str]:
        """Inicia una copia y espera la respuesta de eToro. Devuelve (estado, línea para el aviso)."""
        import uuid

        from bot_trader.etoro import EtoroError

        reference = uuid.uuid4().hex  # 32 caracteres: eToro acepta hasta 35
        body = copy_body(c, amount, self.p, reference)
        try:
            self.client.request("POST", COPY_PATH, body=body, request_id=reference)
        except EtoroError as exc:
            return "rechazada-cuenta", f"  NO pude copiar a {c.username}: HTTP {exc.status} {_brief(exc.message)}"
        self.journal.set(f"copia:orden:{reference}", f"{self.clock().isoformat()[:16]} {c.username} {amount:.2f}")
        outcome = None
        status, detail = "pendiente", ""
        for _ in range(self.p.poll_attempts):
            self.sleep(3)
            try:
                outcome = self.client.request("GET", f"{COPY_PATH}/{reference}")
            except EtoroError as exc:
                outcome = f"HTTP {exc.status}"  # 404 = eToro aún no la procesa
                continue
            status, detail = outcome_status(outcome)
            if status != "pendiente":
                break
        if status == "ok":
            return "ok", (f"  COPIANDO a {c.line()}\n    con {amount:,.2f} USD y stop de copia de "
                          f"{self.p.copy_stop * 100:.0f} % (eToro lo confirmó)")
        if status == "rechazada":
            code = ci_get(outcome, "errorMessageCode", default=None)
            reason = str(ci_get(outcome, "failReason", default="") or "")
            if code in INVESTOR_REJECTIONS or "non pi" in reason.lower():
                self.journal.set(f"{BLOCKED_PREFIX}{c.username.lower()}",
                                 f"{self.clock().isoformat()} {_brief(reason, 120)}")
                return "rechazada-inversor", (f"  eToro no deja copiar a {c.username} "
                                              f"(tu cuenta solo puede copiar Popular Investors): pruebo con otro")
            return "rechazada-cuenta", f"  eToro RECHAZÓ copiar a {c.username}: {detail}"
        return "pendiente", (f"  pedí copiar a {c.username} con {amount:,.2f} USD; eToro aún no confirma "
                             f"(respuesta: {_brief(outcome)}). Lo verás en /copias")



def copies_text(portfolio: dict, credit: float | None = None) -> str:
    """Cómo está repartido el dinero en cada copia: invertido en operaciones vs. esperando."""
    mirrors = parse_mirrors(portfolio)
    if credit is None:
        credit = _num(ci_get(portfolio, "credit"))
    pending = [m for m in ci_get(portfolio, "mirrors", default=[]) or []
               if ci_get(m, "pendingForClosure", default=False)]
    if not mirrors:
        return f"Sin copias activas. Efectivo libre en la cuenta: {credit:,.2f} USD." + (
            f" ({len(pending)} copia(s) cerrándose)" if pending else "")
    lines = ["Copias:"]
    tot_val = tot_av = tot_pos = 0.0
    for m in mirrors:
        share = m.in_positions / m.value * 100 if m.value else 0.0
        lines.append(
            f"• {m.username}: {m.value:,.2f} USD ({m.pnl:+,.2f}) — {m.n_positions} operaciones con "
            f"{m.in_positions:,.2f} ({share:.0f} % invertido), {m.available:,.2f} esperando"
        )
        extra = []
        if m.stop_pct is not None:
            extra.append(f"stop {m.stop_pct} %")
        if m.copy_existing is not None:
            extra.append("copió lo que ya tenía abierto" if m.copy_existing else "solo copia operaciones NUEVAS")
        if m.paused:
            extra.append("EN PAUSA")
        if m.started:
            extra.append(f"desde {m.started}")
        if extra:
            lines.append("   " + ", ".join(extra))
        tot_val += m.value
        tot_av += m.available
        tot_pos += m.in_positions
    lines.append(f"Total en copias: {tot_val:,.2f} USD; en operaciones {tot_pos:,.2f}, esperando {tot_av:,.2f}.")
    lines.append(f"Efectivo libre fuera de las copias: {credit:,.2f} USD.")
    return "\n".join(lines)
