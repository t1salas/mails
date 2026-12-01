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


# Rutas posibles para iniciar una copia. Se prueban con un cuerpo VACÍO: sin inversor ni monto
# eToro no puede crear nada, pero su mensaje de error dice qué campos pide.
COPY_ORDER_PROBES = [
    "/api/v1/trading/execution/{env}/copy",
    "/api/v2/trading/execution/{env}/copy",
    "/api/v1/trading/execution/{env}/mirrors",
    "/api/v2/trading/execution/{env}/mirrors",
    "/api/v1/trading/execution/{env}/copy-trading",
    "/api/v2/trading/{env}/copy",
    "/api/v2/trading/copy",
]
DOCS_INDEX = "https://api-portal.etoro.com/llms.txt"


def _probe_copy_orders(client: EtoroClient) -> None:
    import httpx

    if client.env != "demo":
        print("\nLa prueba de rutas de copia solo se hace en la cuenta demo.")
        return
    env_part = "demo"
    print("\nRutas para iniciar una copia (cuerpo vacío: no puede crear nada, solo leer el error):")
    for raw in COPY_ORDER_PROBES:
        path = raw.replace("{env}", env_part)
        try:
            data = client.request("POST", path, body={})
            print(f"  ??   {path} -> respondió OK: {str(data)[:200]}")
        except EtoroError as exc:
            print(f"  {exc.status}  {path} -> {exc.message[:160]}")
        except Exception as exc:
            print(f"  --   {path} -> {type(exc).__name__}")
    fake = "00000000-0000-0000-0000-000000000000"
    for path in (f"/api/v2/trading/copy/{fake}", f"/api/v2/trading/info/{env_part}/copy/{fake}"):
        try:
            data = client.request("GET", path)
            print(f"  OK   GET {path} -> {str(data)[:200]}")
        except EtoroError as exc:
            print(f"  {exc.status}  GET {path} -> {exc.message[:160]}")
        except Exception as exc:
            print(f"  --   GET {path} -> {type(exc).__name__}")
    # La documentación oficial (desde este servidor; en la nube la bloquea Cloudflare).
    try:
        r = httpx.get(DOCS_INDEX, timeout=20, follow_redirects=True)
        lines = [ln.strip() for ln in r.text.splitlines() if "cop" in ln.lower() or "mirror" in ln.lower()]
        print(f"\nDocumentación ({DOCS_INDEX}): HTTP {r.status_code}, {len(lines)} línea(s) sobre copias")
        for ln in lines[:25]:
            print("  " + ln[:220])
    except Exception as exc:
        print(f"\nDocumentación: no se pudo leer ({type(exc).__name__})")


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
    try:
        mirrors = ci_get(client.portfolio(), "mirrors", default=[]) or []
        print(f"Copias activas en tu cartera {client.env}: {len(mirrors)}")
    except EtoroError as exc:
        print(f"No pude leer tus copias: {exc}")
    print("Pégale esta salida a Claude: con ella se arma el copiador automático.")
    return 0


def cmd_elegir_copia(args) -> int:
    """Solo lectura: a quién copiaría y con cuánto, según los filtros de [copia]."""
    from bot_trader.copier import fetch_candidates, parse_mirrors, plan_review, rejection

    settings = _settings(args)
    client = _client(settings)
    p = settings.copy
    candidates = fetch_candidates(client, p)
    portfolio = client.portfolio()
    mirrors = parse_mirrors(portfolio)
    bot = build_bot(settings)
    account = bot.broker.account({})
    bot_invested = sum(pos.amount for pos in account.positions)
    plan = plan_review(candidates, mirrors, account.equity, account.cash, p, bot_invested=bot_invested)
    passing = [c for c in candidates if rejection(c, p) is None]
    print(f"Ranking de eToro (periodo {p.period}): {len(candidates)} inversores revisados, "
          f"{len(passing)} cumplen los filtros.")
    print(f"Cuenta {client.env}: capital {account.equity:,.2f} USD, efectivo {account.cash:,.2f}, "
          f"bot invertido {bot_invested:,.2f}, {len(mirrors)} copia(s) activa(s).")
    print("\nLos mejores que cumplen (ordenados por rendimiento / caída × constancia):")
    for c in sorted(passing, key=lambda c: c.score, reverse=True)[:10]:
        print(f"  {c.score:5.2f}  {c.line()}")
    reasons: dict[str, int] = {}
    for c in candidates:
        r = rejection(c, p)
        if r:
            key = r.split(" ")[0] if not r.startswith("solo") else " ".join(r.split(" ")[:1] + r.split(" ")[2:4])
            reasons[key] = reasons.get(key, 0) + 1
    if reasons:
        print("Descartados por: " + ", ".join(f"{k} ({v})" for k, v in sorted(reasons.items(), key=lambda x: -x[1])))
    print("\nPlan:")
    for c, amount in plan.start:
        print(f"  COPIAR   {c.username} con {amount:,.2f} USD (stop de copia {p.copy_stop * 100:.0f} %)")
    for m, reason in plan.stop:
        print(f"  DEJAR    {m.username}: {reason}")
    for m in plan.keep:
        print(f"  MANTENER {m.username} ({m.value:,.2f} USD, {m.pnl:+,.2f})")
    for n in plan.notes:
        print(f"  nota: {n}")
    if not (plan.start or plan.stop):
        print("  nada que cambiar")
    print("\nNo se ejecutó nada (solo lectura).")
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
    p.set_defaults(fn=cmd_explorar_copy)
    sub.add_parser("elegir-copia").set_defaults(fn=cmd_elegir_copia)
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
