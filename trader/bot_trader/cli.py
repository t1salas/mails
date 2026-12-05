"""Comandos del bot.  Uso:  python -m bot_trader <comando> [opciones]

  analizar           analiza la lista de activos y explica qué haría (no guarda ni opera)
  ciclo              decide ahora: sugiere u opera según `modo`
  correr             el agente: vigila cada N minutos y decide una vez al día
  aprobar ID         ejecuta una sugerencia
  estado             capital, posiciones del bot y frenos de riesgo
  diario             últimas señales, órdenes y operaciones cerradas
  backtest           prueba la estrategia con datos históricos
  verificar-etoro    revisa llaves y conexión con eToro (solo lectura)
  elegir-copia       a qué inversores copiaría y con cuánto (solo lectura)
  copiar --si        ejecuta ahora la revisión de copias (en `correr` es automática si [copia] activar = true)
  buscar TEXTO       busca instrumentos en eToro
  pausar / reanudar  freno de mano del bot
  cerrar-todo --si   cierra todas las posiciones del bot
  probar-telegram    envía un mensaje de prueba y registra el menú de comandos

Con Telegram configurado, mientras corre `correr` también obedece comandos desde el chat
(/estado, /pausar, /reanudar, /cerrar, /cerrar_todo, /aprobar...).
"""

from __future__ import annotations

import argparse
import logging
import os
import sys
import time

from bot_trader.backtest import compare_aggressive, compare_variants, robustness, run_backtest
from bot_trader.config import ConfigError, Settings, load_settings
from bot_trader.engine import build_bot
from bot_trader.etoro import EtoroClient, EtoroError, ci_get, short_allowed
from bot_trader.notify import send_telegram
from bot_trader.report import (
    ACCOUNT_LABEL,
    aggressive_report,
    analysis_detail,
    analysis_line,
    backtest_report,
    cycle_report,
    journal_text,
    robustness_report,
    status_text,
    variants_report,
)
from bot_trader.remote import make_remote

DEFAULT_CONFIG = "config/estrategia.toml"


def _settings(args) -> Settings:
    path = args.config or os.environ.get("BOT_CONFIG") or DEFAULT_CONFIG
    settings = load_settings(path)
    return settings


def cmd_analizar(args) -> int:
    settings = _settings(args)
    bot = build_bot(settings)
    candles, errors, reference = bot.fetch_market()
    prices = {s: b[-1].close for s, b in candles.items()}
    account = bot.broker.account(prices)
    analyst = bot.build_analyst(candles, reference)
    news = bot.read_news([a for a in settings.assets if a.symbol in candles])
    analyses = bot.analyze(analyst, errors, account.positions, news)
    print(f"== Análisis ({len(analyses)} activos, precios de {bot.prices.name}) ==")
    if analyst.ref is not None:
        regime = analyst.market_regime(analyst.ref_dates[-1])
        print(f"Mercado: {regime.label} ({regime.detail})")
    print(bot.model_summary(analyst))
    for a in analyses:
        print("  " + analysis_line(a))
    print()
    for a in analyses:
        for line in analysis_detail(a):
            print(line)
    print("\nNo se sugirió ni se ejecutó nada. Para sugerir u operar usa: python -m bot_trader ciclo")
    return 0


def _run_once(settings: Settings, quiet_unless_noteworthy: bool = False, force_decision: bool = False) -> int:
    bot = build_bot(settings)
    result = bot.run_cycle(force_decision=force_decision)
    text = cycle_report(result)
    print(text)
    if result.noteworthy or not quiet_unless_noteworthy:
        if send_telegram(settings.telegram_token, settings.telegram_chat_id, cycle_report(result, detailed=False)):
            print("(aviso enviado por Telegram)")
    bot.journal.close()
    return 0


def cmd_ciclo(args) -> int:
    # Corrido a mano, decide en ese momento (si el mercado está abierto, con la vela del día en curso).
    return _run_once(_settings(args), force_decision=True)


def cmd_correr(args) -> int:
    settings = _settings(args)
    minutes = max(args.cada_minutos, 1)
    hour = settings.decision_hour_utc
    when = "en cada ciclo" if hour < 0 else f"una vez al día desde las {hour:02d}:00 UTC"
    print(f"Agente corriendo: vigila cada {minutes} min y decide {when}. Ctrl+C para detener.")
    remote = make_remote(lambda: _settings(args))
    if remote is not None:
        print("Control por Telegram activo: escríbele /ayuda a tu bot.")
        try:
            remote.channel.register_commands()
        except Exception as exc:
            logging.warning("No pude registrar el menú de comandos en Telegram: %s", type(exc).__name__)
        remote.channel.send(
            f"Agente en línea. Cuenta {ACCOUNT_LABEL[settings.account]}, modo {settings.mode}. "
            f"Vigilo cada {minutes} min y decido {when}. /ayuda para ver los comandos."
        )
    while True:
        try:
            _run_once(_settings(args), quiet_unless_noteworthy=True)
        except KeyboardInterrupt:
            raise
        except Exception as exc:  # que un error de red no apague el bot
            logging.exception("Falló el ciclo: %s", exc)
            send_telegram(settings.telegram_token, settings.telegram_chat_id, f"Bot trader: falló un ciclo ({exc})")
        try:
            _copy_round(_settings(args), execute=True, only_if_due=True)
        except KeyboardInterrupt:
            raise
        except Exception as exc:
            logging.exception("Falló la revisión de copias: %s", exc)
            if not (isinstance(exc, EtoroError) and exc.status >= 500):  # fallas pasajeras de eToro: se reintenta
                send_telegram(settings.telegram_token, settings.telegram_chat_id,
                              f"Bot trader: falló la revisión de copias ({exc})")
        if remote is not None:
            remote.serve(minutes * 60)  # entre ciclos atiende los comandos de Telegram
        else:
            time.sleep(minutes * 60)


def cmd_probar_telegram(args) -> int:
    settings = _settings(args)
    remote = make_remote(lambda: settings)
    if remote is None:
        print("Faltan TELEGRAM_BOT_TOKEN y TELEGRAM_CHAT_ID en el .env.")
        return 1
    if not remote.channel.send("Prueba del bot trader: si lees esto, los avisos funcionan. /ayuda para los comandos."):
        print("No pude enviar el mensaje: revisa el token, el chat id, y que le hayas escrito /start a tu bot.")
        return 1
    try:
        remote.channel.register_commands()
    except Exception as exc:
        print(f"El mensaje salió, pero no pude registrar el menú de comandos ({type(exc).__name__}).")
        return 1
    print("Mensaje enviado y menú de comandos registrado. Los comandos se atienden mientras corre `correr`.")
    return 0


def cmd_aprobar(args) -> int:
    settings = _settings(args)
    if settings.account == "real":
        print("ATENCIÓN: cuenta REAL. Esta orden usa dinero real.")
    bot = build_bot(settings)
    print(bot.approve(args.id))
    return 0


def cmd_estado(args) -> int:
    print(status_text(build_bot(_settings(args))))
    return 0


def cmd_diario(args) -> int:
    print(journal_text(build_bot(_settings(args)), args.n))
    return 0


def cmd_backtest(args) -> int:
    settings = _settings(args)
    if args.simbolos:
        wanted = {s.strip().upper() for s in args.simbolos.split(",")}
        settings.assets = [a for a in settings.assets if a.symbol in wanted]
    settings.news.enabled = False
    bot = build_bot(settings)
    candles, errors, reference = bot.fetch_market()
    for sym, err in errors.items():
        print(f"{sym}: {err}")
    if args.agresivo:
        print("Comparando 6 versiones del núcleo, de menos a más agresivas (tarda un par de minutos)...", flush=True)
        print(aggressive_report(compare_aggressive(settings, candles, reference), settings.cash_rate))
        return 0
    if args.variantes:
        print("Comparando 5 versiones de la estrategia (tarda un par de minutos)...", flush=True)
        print(variants_report(compare_variants(settings, candles, reference), settings.cash_rate))
        return 0
    res = run_backtest(settings, candles, initial=args.capital, reference=reference)
    print(backtest_report(res, sorted(candles), settings.cash_rate))
    if args.robustez:
        print("\nCalculando la robustez (8 backtests más, tarda un par de minutos)...", flush=True)
        print(robustness_report(robustness(settings, candles, reference), settings.cash_rate))
    return 0


def _client(settings: Settings) -> EtoroClient:
    if not settings.has_etoro_keys:
        raise ConfigError("faltan ETORO_API_KEY y ETORO_USER_KEY en el .env")
    return EtoroClient(settings.etoro_api_key, settings.etoro_user_key, demo=settings.account != "real")


def cmd_verificar(args) -> int:
    settings = _settings(args)
    client = _client(settings)
    ok = True
    try:
        me = client.me()
        print(f"Llaves válidas. Identidad: {ci_get(me, 'username', 'userName', 'gcid', default='(sin nombre)')}")
    except EtoroError as exc:
        print(f"Las llaves no funcionan: {exc}")
        return 1
    for asset in settings.assets:
        try:
            inst = client.resolve(asset.etoro_symbol)
            iid = int(ci_get(inst, "instrumentId"))
            bars = client.candles(iid, settings.interval, 5)
            print(f"  {asset.symbol:<8} -> id {iid}  {ci_get(inst, 'displayname', default='')}  último {bars[-1].close}")
        except (EtoroError, LookupError) as exc:
            ok = False
            print(f"  {asset.symbol:<8} PROBLEMA: {exc}")
            continue
        print("           " + _eligibility_line(client, iid, settings))
    try:
        portfolio = client.portfolio()
        positions = ci_get(portfolio, "positions", default=[]) or []
        print(f"Cartera {client.env}: crédito {ci_get(portfolio, 'credit', default=0)} USD, {len(positions)} posiciones abiertas")
    except EtoroError as exc:
        ok = False
        print(f"No pude leer la cartera {client.env} (¿la llave tiene permiso de lectura de trading?): {exc}")
    print("Todo en orden." if ok else "Hay problemas: revisa los símbolos (simbolo_etoro) o los permisos de la llave.")
    return 0 if ok else 1


def _eligibility_line(client: EtoroClient, iid: int, settings: Settings) -> str:
    """Qué permite eToro en este activo: venta en corto, stop móvil y lo que cobraría un corto."""
    try:
        elig = client.eligibility(iid)
    except (EtoroError, LookupError) as exc:
        return f"no pude consultar qué permite eToro aquí ({exc})"
    can_short = short_allowed(elig, settings.risk.leverage)
    trailing = ci_get(elig, "allowTrailingStopLoss")
    yes_no = {True: "sí", False: "NO", None: "no informado"}
    parts = [f"venta en corto: {yes_no[can_short]}", f"stop móvil: {yes_no[trailing]}"]
    if can_short and settings.risk.allow_short:
        try:
            costs = client.cost_estimate(iid, False, 1000, settings.risk.leverage)
            detail = ", ".join(
                f"{ci_get(c, 'costType')} {ci_get(c, 'amount')} {ci_get(c, 'currency', default='')}".strip()
                for c in costs
            )
            parts.append(f"costos de un corto de 1000 USD según eToro: {detail or 'sin datos'}")
        except (EtoroError, LookupError) as exc:
            parts.append(f"no pude estimar los costos del corto ({exc})")
    return "  |  ".join(parts)


# Rutas de copy trading que aparecen en la documentación de eToro o en clientes de terceros. No están
# verificadas: este comando solo las consulta (GET) para saber cuáles responden con tus llaves.
COPY_PROBES = [
    ("perfil de usuario", "/api/v1/user-info/people", {"usernames": "{user}"}),
    ("búsqueda de usuarios", "/api/v1/user-info/people/search", {"popularInvestor": "true", "pageSize": "5"}),
    ("búsqueda de usuarios (v2)", "/api/v1/users/search", {"query": "a", "pageSize": "5"}),
    ("inversores populares", "/api/v1/copy/popular-investors", {"pageSize": "5"}),
    ("rankings", "/api/v2/portfolios/rankings", {"pageSize": "5"}),
    ("rendimiento de un usuario", "/api/v1/user-info/people/{user}/gain", {}),
    ("riesgo de un usuario", "/api/v1/user-info/people/{user}/daily-risk", {}),
]


def _shape(data) -> str:
    if isinstance(data, dict):
        keys = list(data)[:8]
        lists = {k: len(v) for k, v in data.items() if isinstance(v, list)}
        return f"llaves {keys}" + (f", listas {lists}" if lists else "")
    if isinstance(data, list):
        return f"lista de {len(data)} elementos"
    return type(data).__name__


def _first_list(data):
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        for v in data.values():
            if isinstance(v, list) and v:
                return v
    return []


COPY_PATH = "/api/v2/trading/copy"
# Cuerpos que eToro SIEMPRE rechaza (el monto es 0): no pueden crear una copia, pero su
# validación lista los campos que pide y sus nombres exactos.
COPY_ORDER_PROBES = [
    {},
    {"Amount": 0, "ReferenceID": "00000000-0000-0000-0000-000000000001", "ParentCID": 0},
    {"Amount": 0, "ReferenceID": "00000000-0000-0000-0000-000000000002", "ParentUsername": "x",
     "StopLossPercentage": 0, "CopyExistingPositions": True, "IsDemo": True},
]


def _validation_lines(message: str) -> list[str]:
    text = message.replace("\\n", "\n")
    parts = [p.strip(" -\"{}") for p in text.replace("Validation failed:", "").split("\n -- ")]
    return [p for p in parts if p and not p.startswith("error\"")]


def _probe_copy_orders(client: EtoroClient) -> None:
    if client.env != "demo":
        print("\nLa prueba de la orden de copia solo se hace en la cuenta demo.")
        return
    print(f"\nOrden de copia {COPY_PATH} (monto 0: eToro la rechaza siempre, solo se lee su validación):")
    for i, body in enumerate(COPY_ORDER_PROBES, start=1):
        try:
            data = client.request("POST", COPY_PATH, body=body)
            print(f"  prueba {i}: ?? respondió OK: {str(data)[:300]}")
        except EtoroError as exc:
            print(f"  prueba {i} {sorted(body)}: HTTP {exc.status}")
            for line in _validation_lines(exc.message):
                print(f"     - {line[:300]}")
        except Exception as exc:
            print(f"  prueba {i}: {type(exc).__name__}")
    for path in (COPY_PATH, f"{COPY_PATH}/00000000-0000-0000-0000-000000000000"):
        try:
            data = client.request("GET", path)
            print(f"  GET {path} -> OK {str(data)[:300]}")
        except EtoroError as exc:
            print(f"  GET {path} -> HTTP {exc.status}: {exc.message[:300]}")
        except Exception as exc:
            print(f"  GET {path} -> {type(exc).__name__}")


# Variantes para dirigir la orden de copia a la cuenta demo, con el mínimo de eToro (200 USD).
# Solo se corre si la cuenta real no tiene saldo: ahí la orden falla por fondos insuficientes y el
# mensaje dice el saldo de la cuenta que eToro revisó. Si una variante llega a la demo, abre UNA copia
# de 200 USD (dinero virtual) y la prueba se detiene.
PROBE_AMOUNT = 200


def _copy_account_variants(user: str):
    base = {"Amount": PROBE_AMOUNT, "ParentUsername": user}
    return [
        ("sin cambios", COPY_PATH, None, {}),
        ("IsDemo en el cuerpo", COPY_PATH, None, {"IsDemo": True}),
        ("AccountType Demo", COPY_PATH, None, {"AccountType": "Demo"}),
        ("Environment demo", COPY_PATH, None, {"Environment": "demo"}),
        ("isDemo en la URL", COPY_PATH, {"isDemo": "true"}, {}),
        ("accountType en la URL", COPY_PATH, {"accountType": "demo"}, {}),
        ("ruta /copy/demo", COPY_PATH + "/demo", None, {}),
        ("ruta /demo/copy", "/api/v2/trading/demo/copy", None, {}),
        ("ruta execution/demo/copy", "/api/v2/trading/execution/demo/copy", None, {}),
        ("ruta info/demo/copy", "/api/v2/trading/info/demo/copy", None, {}),
    ], base


def _copy_outcome(client: EtoroClient, body: dict, path: str = COPY_PATH):
    ref = body["ReferenceID"]
    client.request("POST", path, body=body, request_id=ref)
    outcome = None
    for _ in range(8):
        time.sleep(3)
        try:
            return client.request("GET", f"{COPY_PATH}/{ref}")
        except EtoroError as exc:
            outcome = f"HTTP {exc.status}"
    return outcome


def _available_from_copy_order(client: EtoroClient, user: str) -> float | None:
    import re
    import uuid

    try:
        outcome = _copy_outcome(client, {"Amount": 1, "ParentUsername": user, "ReferenceID": uuid.uuid4().hex})
    except EtoroError as exc:
        print(f"  (con 1 USD: HTTP {exc.status}: {exc.message[:150]})")
        return None
    reason = str(ci_get(outcome, "failReason", default="") if isinstance(outcome, dict) else outcome)
    print(f"  (con 1 USD: {reason[:200]})")
    match = re.search(r"available amount\s*\[(-?[\d.,]+)\]", reason)
    return float(match.group(1).replace(",", "")) if match else None


def _probe_copy_account(client: EtoroClient, user: str) -> None:
    import uuid

    try:
        real_credit = float(ci_get(client.request("GET", "/api/v1/trading/info/real/pnl"), "clientPortfolio",
                                   default={}).get("credit", 0) or 0)
    except Exception:
        real_credit = None
    print(f"\nSaldo disponible de tu cuenta real según eToro: "
          f"{'no se pudo leer' if real_credit is None else f'{real_credit:,.2f} USD'}")
    if real_credit is None:
        # Se pregunta con 1 USD (no alcanza para nada): el rechazo de eToro dice el saldo que revisó.
        real_credit = _available_from_copy_order(client, user)
        print(f"Saldo que revisa la orden de copia sin cambios: "
              f"{'no lo dijo' if real_credit is None else f'{real_credit:,.2f} USD'}")
    if real_credit is None or real_credit >= PROBE_AMOUNT / 2:
        print("Por seguridad no pruebo: la orden podría usar dinero real.")
        return
    variants, base = _copy_account_variants(user)
    print(f"¿A qué cuenta va la orden de copia? ({PROBE_AMOUNT} USD a {user}; en la real no hay saldo)")
    for label, path, params, extra in variants:
        ref = uuid.uuid4().hex
        body = {**base, **extra, "ReferenceID": ref}
        if params:
            from urllib.parse import urlencode

            path = path + "?" + urlencode(params)
        try:
            outcome = _copy_outcome(client, body, path)
        except EtoroError as exc:
            print(f"  {label:<26} -> HTTP {exc.status}: {exc.message[:150]}")
            continue
        reason = ci_get(outcome, "failReason", default=None) if isinstance(outcome, dict) else None
        ok = ci_get(outcome, "isSuccess", default=None) if isinstance(outcome, dict) else None
        print(f"  {label:<26} -> isSuccess={ok} {str(reason or outcome)[:200]}")
        if ok is True:
            print(f"  >>> Esta variante funcionó: copia de {PROBE_AMOUNT} USD abierta. Revisa en la app en qué cuenta.")
            break


def cmd_explorar_copy(args) -> int:
    """Solo lectura: qué funciones de copy trading responden con tus llaves."""
    settings = _settings(args)
    client = _client(settings)
    user = args.usuario
    if not user:
        try:
            user = str(ci_get(client.me(), "username", "userName", default="") or "")
        except EtoroError:
            user = ""
    user = user or "me"
    print(f"Probando funciones de copy trading (solo lectura, ejemplo de usuario: {user})")
    for label, path, params in COPY_PROBES:
        path = path.replace("{user}", user)
        query = {k: v.replace("{user}", user) for k, v in params.items()}
        try:
            data = client.request("GET", path, params=query or None)
            print(f"  OK   {label:<28} {path}  -> {_shape(data)}")
        except EtoroError as exc:
            print(f"  --   {label:<28} {path}  -> HTTP {exc.status}: {exc.message[:80]}")
        except Exception as exc:
            print(f"  --   {label:<28} {path}  -> {type(exc).__name__}")
    # Búsqueda y rankings piden un periodo: se prueban los nombres que usa eToro en su sitio.
    periods = ["OneYearAgo", "LastYear", "CurrYear", "SixMonthsAgo", "LastTwoYears", "TwoYearsAgo", "1y", "12m"]
    for label, path, extra in (
        ("búsqueda de usuarios", "/api/v1/user-info/people/search", {"popularInvestor": "true", "pageSize": "3"}),
        ("rankings", "/api/v2/portfolios/rankings", {"pageSize": "3"}),
    ):
        for period in periods:
            try:
                data = client.request("GET", path, params={**extra, "period": period})
            except EtoroError as exc:
                print(f"  --   {label:<20} period={period:<14} -> HTTP {exc.status}: {exc.message[:70]}")
                continue
            except Exception as exc:
                print(f"  --   {label:<20} period={period:<14} -> {type(exc).__name__}")
                continue
            print(f"  OK   {label:<20} period={period:<14} -> {_shape(data)}")
            items = _first_list(data)
            if items:
                first = items[0]
                print(f"         campos de cada inversor: {sorted(first)[:40] if isinstance(first, dict) else type(first).__name__}")
                for item in items[:3]:
                    if isinstance(item, dict):
                        print("         ejemplo: " + ", ".join(
                            f"{k}={item[k]}" for k in sorted(item)
                            if isinstance(item[k], (int, float, str, bool)) and len(str(item[k])) < 30
                        )[:300])
            break
    if args.orden:
        _probe_copy_orders(client)
    if args.cuenta:
        _probe_copy_account(client, args.cuenta)
    try:
        mirrors = ci_get(client.portfolio(), "mirrors", default=[]) or []
        print(f"Copias activas en tu cartera {client.env}: {len(mirrors)}")
    except EtoroError as exc:
        print(f"No pude leer tus copias: {exc}")
    print("Pégale esta salida a Claude: con ella se arma el copiador automático.")
    return 0


def _copy_manager(settings: Settings):
    from bot_trader.copier import CopyManager

    bot = build_bot(settings)
    return CopyManager(settings, _client(settings), bot.journal, bot.broker)


def _copy_round(settings: Settings, execute: bool, only_if_due: bool = False) -> list[str]:
    """Una revisión de copy trading. En `correr` solo corre si está activada y le toca."""
    if only_if_due and not settings.copy.enabled:
        return []
    manager = _copy_manager(settings)
    lines = manager.maybe_review() if only_if_due else manager.review(execute=execute)
    if lines:
        text = "\n".join(lines)
        print(text)
        if execute:
            send_telegram(settings.telegram_token, settings.telegram_chat_id, text)
    return lines


RAW_FIELDS = ("riskScore", "maxMonthlyRiskScore", "peakToValley", "profitableMonthsPct", "firstActivity",
              "highLeveragePct", "copiers", "annualizedReturn", "copyInvestmentPct", "gain")


def cmd_elegir_copia(args) -> int:
    """Solo lectura: a quién copiaría y con cuánto, según los filtros de [copia]."""
    from bot_trader.copier import fetch_rankings, filter_counts, parse_rankings, rejection

    settings = _settings(args)
    p = settings.copy
    raw = fetch_rankings(_client(settings), p)
    candidates = parse_rankings(raw)
    passing = sorted((c for c in candidates if rejection(c, p) is None), key=lambda c: c.score, reverse=True)
    print(f"Ranking de eToro (periodo {p.period}): {len(candidates)} inversores, {len(passing)} cumplen todo.")
    if raw:
        print("Campos: " + ", ".join(sorted(raw[0])))
        print("Datos crudos de los 3 con más copiadores:")
        for item in sorted(raw, key=lambda i: -float(ci_get(i, "copiers", default=0) or 0))[:3]:
            print("  " + ", ".join(f"{k}={ci_get(item, k)}" for k in ("userName",) + RAW_FIELDS))
    for name in ("type", "subType", "aumTier"):
        counts: dict[str, int] = {}
        for item in raw:
            key = str(ci_get(item, name, default="-"))
            counts[key] = counts.get(key, 0) + 1
        print(f"Valores de {name}: " + ", ".join(f"{k} ({v})" for k, v in sorted(counts.items(), key=lambda x: -x[1])[:8]))
    print("Cuántos pasan cada filtro por separado: " + ", ".join(
        f"{k} {v}" for k, v in filter_counts(candidates, p).items()))
    if candidates and all(c.years is None for c in candidates):
        print("(el ranking no dice desde cuándo invierte cada uno: el filtro de años no se aplica)")
    print("\nLos mejores que cumplen (rendimiento / caída × constancia):")
    for c in passing[:10]:
        print(f"  {c.score:5.2f}  {c.line()}  [type={ci_get(c.raw, 'type')}, subType={ci_get(c.raw, 'subType')}]")
    print("\nPlan:")
    for line in _copy_manager(settings).review(execute=False)[1:]:
        print(line)
    print("\nNo se ejecutó nada (solo lectura). Para ejecutarlo: copiar --si")
    return 0


def cmd_copias(args) -> int:
    from bot_trader.copier import copies_text

    client = _client(_settings(args))
    portfolio = client.portfolio()
    print(copies_text(portfolio))
    mirrors = ci_get(portfolio, "mirrors", default=[]) or []
    if not args.detalle:
        return 0
    if mirrors:
        m = mirrors[0]
        print("\nCampos de una copia: " + ", ".join(
            f"{k}={m[k]}" for k in sorted(m) if not isinstance(m[k], (list, dict))))
    from bot_trader.copier import COPY_PATH
    from bot_trader.db import Journal

    settings = _settings(args)
    journal = Journal(settings.db_path, settings.account)
    orders = journal.items("copia:orden:")
    print(f"\nÓrdenes de copia que mandó el bot: {len(orders)}")
    for key, value in orders[-12:]:
        reference = key.split(":", 2)[2]
        try:
            outcome = client.request("GET", f"{COPY_PATH}/{reference}")
        except EtoroError as exc:
            outcome = f"HTTP {exc.status}: {exc.message[:200]}"
        print(f"  {value}\n    respuesta de eToro: {str(outcome)[:400]}")
    print(f"Última revisión de copias: {journal.get('copia:ultima_revision', 'nunca')}")
    print(f"Copy trading activado en la configuración: {'sí' if settings.copy.enabled else 'NO'}")
    return 0


def cmd_copiar(args) -> int:
    settings = _settings(args)
    if not args.si:
        print("Esto inicia copias reales en tu cuenta de eToro según el plan de elegir-copia. "
              "Repite con --si para confirmar.")
        return 1
    if settings.account == "real" and not settings.copy.enabled:
        print("En la cuenta real el copy trading debe estar activado en [copia] (activar = true).")
        return 1
    _copy_round(settings, execute=True)
    return 0


def cmd_buscar(args) -> int:
    client = _client(_settings(args))
    for item in client.search(args.texto)[:25]:
        print(f"  {ci_get(item, 'internalSymbolFull'):<14} id {ci_get(item, 'instrumentId'):<8} "
              f"{ci_get(item, 'displayname', default='')}  operable={ci_get(item, 'isCurrentlyTradable')}")
    return 0


def cmd_pausar(args) -> int:
    bot = build_bot(_settings(args))
    bot.risk.pause(args.motivo or "pausa manual")
    print("Bot en pausa: no abrirá posiciones nuevas (sí puede cerrar). Usa `reanudar` para seguir.")
    return 0


def cmd_reanudar(args) -> int:
    settings = _settings(args)
    bot = build_bot(settings)
    candles, _ = bot.fetch_candles(settings.assets)
    account = bot.broker.account({s: b[-1].close for s, b in candles.items()})
    equity, _ = bot.bot_equity(account)
    bot.risk.resume(equity)
    print(f"Bot reanudado. El máximo para medir el drawdown se reinicia en {equity:,.2f} USD.")
    return 0


def cmd_cerrar_todo(args) -> int:
    if not args.si:
        print("Esto cierra TODAS las posiciones del bot. Repite con --si para confirmar.")
        return 1
    bot = build_bot(_settings(args))
    for line in bot.close_all():
        print(line)
    bot.risk.pause("cerrar-todo")
    print("Bot en pausa tras cerrar todo. Usa `reanudar` para seguir.")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="bot_trader", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--config", help=f"archivo TOML (por defecto $BOT_CONFIG o {DEFAULT_CONFIG})")
    parser.add_argument("-v", "--verbose", action="store_true")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("analizar").set_defaults(fn=cmd_analizar)
    sub.add_parser("ciclo").set_defaults(fn=cmd_ciclo)
    p = sub.add_parser("correr")
    p.add_argument("--cada-minutos", type=int, default=30)
    p.set_defaults(fn=cmd_correr)
    p = sub.add_parser("aprobar")
    p.add_argument("id", type=int)
    p.set_defaults(fn=cmd_aprobar)
    sub.add_parser("estado").set_defaults(fn=cmd_estado)
    p = sub.add_parser("diario")
    p.add_argument("-n", type=int, default=20)
    p.set_defaults(fn=cmd_diario)
    p = sub.add_parser("backtest")
    p.add_argument("--simbolos", help="solo estos símbolos, separados por coma")
    p.add_argument("--capital", type=float, default=None)
    p.add_argument("--robustez", action="store_true", help="repite con variaciones de parámetros")
    p.add_argument("--variantes", action="store_true", help="compara las versiones de la estrategia")
    p.add_argument("--agresivo", action="store_true", help="compara versiones más agresivas del núcleo")
    p.set_defaults(fn=cmd_backtest)
    sub.add_parser("verificar-etoro").set_defaults(fn=cmd_verificar)
    p = sub.add_parser("explorar-copy")
    p.add_argument("--usuario", default="", help="usuario de eToro para probar las consultas (por defecto, el tuyo)")
    p.add_argument("--orden", action="store_true", help="prueba también las rutas para iniciar una copia (con cuerpo vacío)")
    p.add_argument("--cuenta", default="", metavar="USUARIO",
                   help="prueba a qué cuenta (demo o real) va la orden de copia, con monto 1 USD a ese Popular Investor")
    p.set_defaults(fn=cmd_explorar_copy)
    sub.add_parser("elegir-copia").set_defaults(fn=cmd_elegir_copia)
    p = sub.add_parser("copias")
    p.add_argument("--detalle", action="store_true")
    p.set_defaults(fn=cmd_copias)
    p = sub.add_parser("copiar")
    p.add_argument("--si", action="store_true")
    p.set_defaults(fn=cmd_copiar)
    sub.add_parser("probar-telegram").set_defaults(fn=cmd_probar_telegram)
    p = sub.add_parser("buscar")
    p.add_argument("texto")
    p.set_defaults(fn=cmd_buscar)
    p = sub.add_parser("pausar")
    p.add_argument("motivo", nargs="?")
    p.set_defaults(fn=cmd_pausar)
    sub.add_parser("reanudar").set_defaults(fn=cmd_reanudar)
    p = sub.add_parser("cerrar-todo")
    p.add_argument("--si", action="store_true")
    p.set_defaults(fn=cmd_cerrar_todo)
    args = parser.parse_args(argv)
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(line_buffering=True)  # que el log del servicio salga al momento
    logging.basicConfig(level=logging.INFO if args.verbose else logging.WARNING,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    try:
        return args.fn(args)
    except ConfigError as exc:
        print(f"Error de configuración: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("\nDetenido.")
        return 130


if __name__ == "__main__":
    sys.exit(main())
