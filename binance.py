#!/usr/bin/env python3
# -*- coding: utf-8 -*-
import os
import sys
import time
import logging
import importlib
from decimal import Decimal, ROUND_DOWN
from datetime import datetime, date, time as dt_time, timedelta

try:
    from zoneinfo import ZoneInfo
except ImportError:
    from backports.zoneinfo import ZoneInfo

from dotenv import load_dotenv

# Directorio base del script
BASE_DIR = os.path.dirname(os.path.abspath(__file__)) if '__file__' in globals() else os.getcwd()

# Zonas horarias
TZ_BA = ZoneInfo("America/Argentina/Buenos_Aires")
TZ_NY = ZoneInfo("America/New_York")

# 1. Habilitar soporte VT/ANSI en consola Windows
if os.name == 'nt':
    os.system('')
if hasattr(sys.stdout, 'reconfigure'):
    try:
        sys.stdout.reconfigure(encoding='utf-8')
    except Exception:
        pass

# 2. Configuración de Logging a bot.log (mantiene limpia la pantalla)
LOG_PATH = os.path.join(BASE_DIR, "bot.log")
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[
        logging.FileHandler(LOG_PATH, encoding="utf-8")
    ]
)

# 3. Cargar variables de entorno: .envprivado y .envpublico
for env_priv in [".envprivado", "envprivado", "envprivado.env"]:
    priv_path = os.path.join(BASE_DIR, env_priv)
    if os.path.exists(priv_path):
        load_dotenv(priv_path)
    elif os.path.exists(env_priv):
        load_dotenv(env_priv)

for env_pub in [".envpublico", "envpublico", ".env", "env"]:
    pub_path = os.path.join(BASE_DIR, env_pub)
    if os.path.exists(pub_path):
        load_dotenv(pub_path)
    elif os.path.exists(env_pub):
        load_dotenv(env_pub)

# 4. Importar biblioteca python-binance evitando colisión con el nombre de archivo binance.py
local_bin_module = sys.modules.pop('binance', None)
sys_path_bak = list(sys.path)
cwd = os.getcwd()
sys.path = [p for p in sys.path if p not in ('', cwd, BASE_DIR)]
try:
    binance_pkg = importlib.import_module('binance')
    Client = binance_pkg.Client
    BinanceAPIException = binance_pkg.exceptions.BinanceAPIException
finally:
    sys.path = sys_path_bak
    if local_bin_module is not None:
        sys.modules['binance'] = local_bin_module


class BinanceOpeningCandleBot:
    # Columnas en 2 líneas para 2datos.txt (alineadas a la izquierda, comprimidas al máximo, sin líneas de tabla)
    # (cabecera línea 1, cabecera línea 2, ancho mínimo de columna)
    DATA_COLUMNS = [
        ("fecha", "", 10),
        ("hora", "", 8),
        ("verde/", "roja", 6),
        ("cuerpo", "", 7),
        ("mecha", "sup", 7),
        ("mecha", "inf", 7),
        ("compra/", "venta", 7),
        ("duracion", "operacion", 9),
        ("% ganancia", "maximo", 10),
        ("% perdida", "maximo", 9),
        ("PnL", "usdt", 8),
        ("PnL total", "usdt", 9),
        ("PnL", "btc", 7),
        ("PnL total", "btc", 9),
    ]

    def __init__(self, skip_init=False):
        # 6) Claves API desde .envprivado
        self.api_key = os.getenv("BINANCE_API_KEY", "").strip()
        self.api_secret = os.getenv("BINANCE_API_SECRET", "").strip()

        # 6) Parámetros desde .envpublico
        self.symbol = os.getenv("SYMBOL", "BTCUSDT").upper()
        self.mode = os.getenv("MODE", "SPOT").upper()
        self.strategy_name = os.getenv("STRATEGY_NAME", "Vela apertura")
        self.timeframe = os.getenv("TIMEFRAME", "1m")

        # 6 y 7) ROI objetivo (+1% / -1%)
        self.take_profit_pct = float(os.getenv("TAKE_PROFIT_PCT", os.getenv("TP_ROI", "1.0")))
        self.stop_loss_pct = float(os.getenv("STOP_LOSS_PCT", os.getenv("SL_ROI", "1.0")))
        self.fee_rate_pct = float(os.getenv("FEE_RATE_PCT", "0.10"))

        # 4) Horario de apertura de la Bolsa de New York (09:30 hs horario New York)
        self.nyse_open_hour = int(os.getenv("NYSE_OPEN_HOUR", "9"))
        self.nyse_open_minute = int(os.getenv("NYSE_OPEN_MINUTE", "30"))

        # Modos de ejecución
        self.dry_run = os.getenv("DRY_RUN", "False").lower() in ("true", "1", "yes")
        self.use_testnet = os.getenv("USE_TESTNET", "False").lower() in ("true", "1", "yes")
        self.poll_interval = float(os.getenv("POLL_INTERVAL_SEC", "1.0"))

        # Activos base y quote
        if self.symbol.endswith("USDT"):
            self.base_asset = self.symbol[:-4]
            self.quote_asset = "USDT"
        else:
            self.base_asset = "BTC"
            self.quote_asset = "USDT"

        # Cliente Binance Spot y filtros dinámicos
        self.client = None
        self.tick_size_str = "0.01"
        self.step_size_str = "0.00001"
        self.tick_size = 0.01
        self.step_size = 0.00001
        self.min_qty = 0.00001
        self.min_notional = 5.0
        self.price_precision = 2
        self.qty_precision = 5
        self.quote_precision = 8
        self.last_execution_error = None

        # Caché breve de saldos para la cabecera
        self._cached_balances = (0.0, 0.0, 0.0, 0.0)
        self._last_balance_fetch = 0.0

        # Control de velas analizadas (clave: "YYYYMMDD_NYSE")
        self.processed_sessions = set()

        # 3) Estado de operación activa (máximo 1 compra/operación a la vez)
        self.current_position = None  # None, 'COMPRA', 'VENTA'
        self.entry_price = 0.0
        self.position_qty = 0.0
        self.entry_time = None
        self.tp_order_id = None
        self.tp_price = 0.0
        self.sl_price = 0.0
        self.usdt_trade_budget = 0.0

        # Saldos simulados para DRY_RUN
        self.simulated_usdt = float(os.getenv("SIMULATED_USDT", "1000.0"))
        self.simulated_btc = float(os.getenv("SIMULATED_BTC", "0.0100"))

        # Métricas de la operación en curso
        self.max_gain_pct = 0.0
        self.max_loss_pct = 0.0
        self.entry_color = ""
        self.entry_cuerpo = 0.0
        self.entry_mechasup = 0.0
        self.entry_mechainf = 0.0

        # Saldos antes de la operación para cálculo de PnL Spot
        self.usdt_before_entry = 0.0
        self.btc_before_entry = 0.0

        # Métricas acumuladas desde 2datos.txt
        self.winning_trades = 0
        self.losing_trades = 0
        self.cumulative_pnl_usdt = 0.0
        self.cumulative_pnl_btc = 0.0

        self.data_file_path = os.path.join(BASE_DIR, "2datos.txt")

        # Inicialización de archivo 2datos.txt y conexión Spot
        self._init_data_file()
        self._load_historical_metrics()
        if not skip_init:
            self._initialize_client()

    def _header_lines(self):
        h1 = " ".join(col[0].ljust(col[2]) for col in self.DATA_COLUMNS).rstrip()
        h2 = " ".join(col[1].ljust(col[2]) for col in self.DATA_COLUMNS).rstrip()
        return [h1, h2]

    def _header_text(self):
        return "\n".join(self._header_lines()) + "\n"

    def _init_data_file(self):
        """DETALLES 5: Inicializa 2datos.txt con cabecera en 2 líneas alineada a la izquierda y sin líneas de tabla."""
        h_text = self._header_text()
        if not os.path.exists(self.data_file_path) or os.path.getsize(self.data_file_path) == 0:
            try:
                with open(self.data_file_path, "w", encoding="utf-8") as f:
                    f.write(h_text)
            except Exception as e:
                logging.error(f"Error inicializando {self.data_file_path}: {e}")
            return

        # Si el archivo existente no tiene registros de operaciones aún, actualizar a la cabecera de 2 líneas
        try:
            with open(self.data_file_path, "r", encoding="utf-8") as f:
                content = f.read()
            non_empty = [ln for ln in content.splitlines() if ln.strip()]
            has_data_rows = any(ln.strip()[0].isdigit() for ln in non_empty)
            if not has_data_rows and content != h_text:
                with open(self.data_file_path, "w", encoding="utf-8") as f:
                    f.write(h_text)
        except Exception as e:
            logging.warning(f"No se pudo verificar cabecera de {self.data_file_path}: {e}")

    def _load_historical_metrics(self):
        """Carga sumatorias de PnL usdt y PnL btc desde 2datos.txt."""
        self.winning_trades = 0
        self.losing_trades = 0
        self.cumulative_pnl_usdt = 0.0
        self.cumulative_pnl_btc = 0.0

        if not os.path.exists(self.data_file_path):
            return
        try:
            with open(self.data_file_path, "r", encoding="utf-8") as f:
                lines = f.readlines()

            for line in lines:
                stripped = line.strip()
                if not stripped or not stripped[0].isdigit():
                    continue

                parts = []
                pos = 0
                for col in self.DATA_COLUMNS:
                    w = col[2]
                    val = line[pos:pos + w].strip() if pos < len(line) else ""
                    parts.append(val)
                    pos += w + 1

                if len(parts) < 14:
                    continue

                try:
                    op_type = parts[6].strip().lower()
                    pnl_usdt_str = parts[10].replace("USDT", "").replace("+", "").strip()
                    pnl_btc_str = parts[12].replace("BTC", "").replace("+", "").strip()

                    pnl_usdt_val = float(pnl_usdt_str) if pnl_usdt_str else 0.0
                    pnl_btc_val = float(pnl_btc_str) if pnl_btc_str else 0.0

                    self.cumulative_pnl_usdt = round(self.cumulative_pnl_usdt + pnl_usdt_val, 2)
                    self.cumulative_pnl_btc = round(self.cumulative_pnl_btc + pnl_btc_val, 4)

                    if op_type == "venta":
                        is_win = pnl_btc_val >= 0
                    else:
                        is_win = pnl_usdt_val >= 0

                    if is_win:
                        self.winning_trades += 1
                    else:
                        self.losing_trades += 1
                except Exception:
                    pass
        except Exception as e:
            logging.warning(f"Nota al leer métricas históricas: {e}")

    def _initialize_client(self):
        """Inicializa cliente Binance Spot y cierra/cancela órdenes abiertas previas."""
        logging.info("Iniciando Bot Binance Spot Vela apertura (NYSE 09:30 hs New York)...")
        logging.info(f"Símbolo: {self.symbol} | Modo: {self.mode} | ROI TP: +{self.take_profit_pct}% | ROI SL: -{self.stop_loss_pct}%")

        try:
            if self.api_key and self.api_secret:
                if self.use_testnet:
                    self.client = Client(self.api_key, self.api_secret, testnet=True)
                else:
                    self.client = Client(self.api_key, self.api_secret)
            else:
                self.client = Client("", "")

            self._update_symbol_precision()

            if not self.dry_run and self.api_key and self.api_secret:
                self.client.get_account()
                logging.info("Conexión autenticada exitosamente a Binance Spot API con dinero real.")
            else:
                logging.info("Modo de simulación (DRY-RUN) activo.")

            # DETALLES 1: Cerrar posiciones/órdenes abiertas al iniciar bot
            self.close_existing_positions()

        except Exception as e:
            logging.error(f"Error al inicializar cliente Binance Spot: {e}")
            if not self.dry_run:
                logging.info("Cambiando automáticamente a modo DRY-RUN debido a error de autenticación/conexión.")
                self.dry_run = True

    def _update_symbol_precision(self):
        """Obtiene filtros de precio, cantidad y notional para el símbolo desde Binance Spot."""
        try:
            info = self.client.get_symbol_info(self.symbol)
            if not info:
                return
            self.base_asset = info.get("baseAsset", self.base_asset)
            self.quote_asset = info.get("quoteAsset", self.quote_asset)
            self.quote_precision = int(info.get("quoteAssetPrecision", 8))

            for f in info.get("filters", []):
                ftype = f.get("filterType")
                if ftype == "PRICE_FILTER":
                    self.tick_size_str = f["tickSize"]
                    self.tick_size = float(f["tickSize"])
                    self.price_precision = self._precision_from_step(f["tickSize"])
                elif ftype == "LOT_SIZE":
                    self.step_size_str = f["stepSize"]
                    self.step_size = float(f["stepSize"])
                    self.min_qty = float(f["minQty"])
                    self.qty_precision = self._precision_from_step(f["stepSize"])
                elif ftype in ("NOTIONAL", "MIN_NOTIONAL"):
                    self.min_notional = float(f.get("minNotional", self.min_notional))
        except Exception as e:
            logging.warning(f"No se pudieron consultar filtros Spot de {self.symbol} ({e}). Usando valores por defecto.")

    @staticmethod
    def _precision_from_step(step_str):
        d = Decimal(str(step_str)).normalize()
        exp = d.as_tuple().exponent
        return max(0, -exp)

    @staticmethod
    def _quantize_down(value, step_str):
        if value <= 0:
            return Decimal("0")
        d_val = Decimal(str(value))
        d_step = Decimal(str(step_str)).normalize()
        if d_step <= 0:
            return d_val
        steps = (d_val / d_step).to_integral_value(rounding=ROUND_DOWN)
        return (steps * d_step).normalize()

    def _format_price(self, price):
        d = self._quantize_down(price, self.tick_size_str)
        return float(d)

    def _price_str(self, price):
        d = self._quantize_down(price, self.tick_size_str)
        return f"{d:.{self.price_precision}f}"

    def _format_quantity(self, qty):
        """Ajusta cantidad hacia abajo (floor) al stepSize. Devuelve 0.0 si es menor a minQty."""
        d = self._quantize_down(qty, self.step_size_str)
        val = float(d)
        if val < self.min_qty:
            return 0.0
        return val

    def _qty_str(self, qty):
        d = self._quantize_down(qty, self.step_size_str)
        return f"{d:.{self.qty_precision}f}"

    def _quote_str(self, quote_amount):
        step = "1" if self.quote_precision == 0 else "0." + ("0" * (self.quote_precision - 1)) + "1"
        d = self._quantize_down(quote_amount, step)
        return f"{d:.{self.quote_precision}f}".rstrip("0").rstrip(".") or "0"

    def close_existing_positions(self):
        """DETALLES 1: Cancela órdenes abiertas en Spot al iniciar el bot y reinicia el estado de posición."""
        logging.info("DETALLES 1: Verificando y cerrando órdenes abiertas en Binance Spot al iniciar el bot...")
        self.current_position = None
        self.entry_price = 0.0
        self.position_qty = 0.0
        self.entry_time = None
        self.tp_order_id = None
        self.tp_price = 0.0
        self.sl_price = 0.0
        self.usdt_trade_budget = 0.0
        self.max_gain_pct = 0.0
        self.max_loss_pct = 0.0

        if self.dry_run or not self.client or not self.api_key or not self.api_secret:
            return

        try:
            open_orders = self.client.get_open_orders(symbol=self.symbol)
            if not open_orders:
                logging.info(f"Sin órdenes Spot abiertas previas para {self.symbol}.")
                return

            try:
                self.client.cancel_all_open_orders(symbol=self.symbol)
                logging.info(f"Se cancelaron {len(open_orders)} orden(es) Spot abiertas para {self.symbol}.")
            except Exception:
                for ord_item in open_orders:
                    try:
                        self.client.cancel_order(symbol=self.symbol, orderId=ord_item["orderId"])
                    except Exception as ce:
                        logging.warning(f"No se pudo cancelar orden {ord_item.get('orderId')}: {ce}")
        except Exception as e:
            logging.error(f"Error al verificar/cerrar órdenes abiertas en Spot: {e}")

    def get_spot_balances(self, force=False):
        """
        Consulta saldos de la cuenta Spot.
        Retorna: (quote_free, quote_total, base_free, base_total)
        """
        if self.dry_run or not self.client or not self.api_key or not self.api_secret:
            return self.simulated_usdt, self.simulated_usdt, self.simulated_btc, self.simulated_btc

        now = time.time()
        if not force and (now - self._last_balance_fetch) < 2.0:
            return self._cached_balances

        try:
            acc = self.client.get_account()
            quote_free = 0.0
            quote_total = 0.0
            base_free = 0.0
            base_total = 0.0
            for b in acc.get("balances", []):
                asset = b.get("asset")
                if asset == self.quote_asset:
                    quote_free = float(b.get("free", 0.0))
                    quote_total = quote_free + float(b.get("locked", 0.0))
                elif asset == self.base_asset:
                    base_free = float(b.get("free", 0.0))
                    base_total = base_free + float(b.get("locked", 0.0))
            self._cached_balances = (quote_free, quote_total, base_free, base_total)
            self._last_balance_fetch = now
            return self._cached_balances
        except Exception as e:
            logging.error(f"Error consultando saldos Spot: {e}")
            return self._cached_balances

    def get_latest_price(self):
        """Obtiene el precio más reciente en Binance Spot."""
        try:
            ticker = self.client.get_symbol_ticker(symbol=self.symbol)
            return float(ticker["price"])
        except Exception as e:
            logging.error(f"Error al consultar precio Spot de {self.symbol}: {e}")
            return 0.0

    def fetch_opening_candle(self, target_dt_ny):
        """
        2) Obtiene la vela de 1 minuto correspondiente a las 09:30 hs (horario New York).
        target_dt_ny: datetime con TZ_NY del minuto exacto de apertura (09:30:00).
        """
        try:
            start_ts = int(target_dt_ny.timestamp() * 1000)
            end_ts = start_ts + 59999

            klines = self.client.get_klines(
                symbol=self.symbol,
                interval=self.timeframe,
                startTime=start_ts,
                endTime=end_ts,
                limit=2
            )

            if not klines:
                return None

            k = klines[0]
            candle_open_time = int(k[0])
            open_p = float(k[1])
            high_p = float(k[2])
            low_p = float(k[3])
            close_p = float(k[4])
            candle_close_time = int(k[6])

            now_ms = int(time.time() * 1000)
            is_closed = now_ms > candle_close_time

            # 5) cuerpo, mechasup, mechainf en vela apertura 1 min
            cuerpo = abs(open_p - close_p)
            mechasup = abs(high_p - max(open_p, close_p))
            mechainf = abs(low_p - min(open_p, close_p))

            return {
                "open_time": candle_open_time,
                "close_time": candle_close_time,
                "open": open_p,
                "high": high_p,
                "low": low_p,
                "close": close_p,
                "cuerpo": cuerpo,
                "mechasup": mechasup,
                "mechainf": mechainf,
                "is_closed": is_closed
            }
        except Exception as e:
            logging.error(f"Error al obtener vela de apertura Spot para {target_dt_ny}: {e}")
            return None

    @staticmethod
    def _easter_date(year):
        """Calcula el Domingo de Pascua para determinar Viernes Santo."""
        a = year % 19
        b = year // 100
        c = year % 100
        d = b // 4
        e = b % 4
        f = (b + 8) // 25
        g = (b - f + 1) // 3
        h = (19 * a + b - d - g + 15) % 30
        i = c // 4
        k = c % 4
        l = (32 + 2 * e + 2 * i - h - k) % 7
        m = (a + 11 * h + 22 * l) // 451
        month = (h + l - 7 * m + 114) // 31
        day = ((h + l - 7 * m + 114) % 31) + 1
        return date(year, month, day)

    @classmethod
    def get_nyse_holidays(cls, year):
        """Feriados en los que la Bolsa de New York (NYSE) está cerrada."""
        holidays = set()

        def add_observed(d):
            if d.weekday() == 5:
                holidays.add(d - timedelta(days=1))
            elif d.weekday() == 6:
                holidays.add(d + timedelta(days=1))
            else:
                holidays.add(d)

        def nth_weekday(yr, mn, target_weekday, n):
            count = 0
            cur = date(yr, mn, 1)
            while cur.month == mn:
                if cur.weekday() == target_weekday:
                    count += 1
                    if count == n:
                        return cur
                cur += timedelta(days=1)
            return None

        def last_weekday(yr, mn, target_weekday):
            cur = date(yr, mn + 1, 1) - timedelta(days=1) if mn < 12 else date(yr, 12, 31)
            while cur.month == mn:
                if cur.weekday() == target_weekday:
                    return cur
                cur -= timedelta(days=1)
            return None

        # 1. New Year's Day (1 de enero)
        nyd = date(year, 1, 1)
        if nyd.weekday() == 6:
            holidays.add(date(year, 1, 2))
        elif nyd.weekday() < 5:
            holidays.add(nyd)

        # 2. Martin Luther King Jr. Day (3er lunes de enero)
        holidays.add(nth_weekday(year, 1, 0, 3))
        # 3. Washington's Birthday (3er lunes de febrero)
        holidays.add(nth_weekday(year, 2, 0, 3))
        # 4. Good Friday (Viernes Santo)
        holidays.add(cls._easter_date(year) - timedelta(days=2))
        # 5. Memorial Day (Último lunes de mayo)
        holidays.add(last_weekday(year, 5, 0))
        # 6. Juneteenth (19 de junio)
        if year >= 2022:
            add_observed(date(year, 6, 19))
        # 7. Independence Day (4 de julio)
        add_observed(date(year, 7, 4))
        # 8. Labor Day (1er lunes de septiembre)
        holidays.add(nth_weekday(year, 9, 0, 1))
        # 9. Thanksgiving Day (4to jueves de noviembre)
        holidays.add(nth_weekday(year, 11, 3, 4))
        # 10. Christmas Day (25 de diciembre)
        add_observed(date(year, 12, 25))

        return {h for h in holidays if h is not None}

    def is_nyse_open_day(self, date_obj):
        """Verifica si la Bolsa de New York opera en la fecha indicada (Lunes a Viernes y no feriado NYSE)."""
        if date_obj.weekday() >= 5:
            return False
        return date_obj not in self.get_nyse_holidays(date_obj.year)

    def analyze_strategy(self, current_price, ba_now, ny_now=None):
        """
        4) Analizar vela apertura de bolsa de New York 09:30 hs (horario New York)
           únicamente los días que está abierta la bolsa de New York.
        2) Temporalidad 1 min.
        6) Vela roja -> COMPRA (comprar btc con total usdt).
        7) Vela verde -> VENTA (vender total btc obteniendo usdt).
        """
        if ny_now is None:
            ny_now = datetime.now(TZ_NY)
        today_date_ny = ny_now.date()
        target_time = dt_time(self.nyse_open_hour, self.nyse_open_minute, 0)
        target_dt_ny = datetime.combine(today_date_ny, target_time, tzinfo=TZ_NY)
        session_key = f"{today_date_ny.strftime('%Y%m%d')}_NYSE"

        # Buscar próxima sesión NYSE
        candidate_date = today_date_ny
        candidate_dt = target_dt_ny
        if ny_now >= candidate_dt or not self.is_nyse_open_day(candidate_date):
            candidate_date += timedelta(days=1)
            while not self.is_nyse_open_day(candidate_date):
                candidate_date += timedelta(days=1)
            candidate_dt = datetime.combine(candidate_date, target_time, tzinfo=TZ_NY)

        next_session_diff = candidate_dt - ny_now
        next_session = {
            "bolsa": "NEW YORK",
            "target_dt": candidate_dt,
            "diff": next_session_diff
        }

        signal = None
        candle_info = None

        if not self.is_nyse_open_day(today_date_ny):
            return {
                "strategy_name": self.strategy_name,
                "current_price": current_price,
                "ba_now": ba_now,
                "ny_now": ny_now,
                "signal": None,
                "candle_info": None,
                "next_session": next_session
            }

        diff_seconds = (ny_now - target_dt_ny).total_seconds()

        # Ventana de evaluación: entre cierre de vela (09:31:00 = 60s) y 09:35:00 (300s)
        if 60 <= diff_seconds <= 300:
            if session_key not in self.processed_sessions:
                candle = self.fetch_opening_candle(target_dt_ny)
                if candle and candle["is_closed"]:
                    candle_info = candle
                    cuerpo = candle["cuerpo"]
                    mechasup = candle["mechasup"]
                    mechainf = candle["mechainf"]

                    logging.info(
                        f"Vela apertura NYSE 1 min analizada -> Open: {candle['open']}, High: {candle['high']}, "
                        f"Low: {candle['low']}, Close: {candle['close']} | cuerpo: {cuerpo:.2f}, "
                        f"mechasup: {mechasup:.2f}, mechainf: {mechainf:.2f}"
                    )

                    # 6) vela roja -> comprar btc con el total de usdt
                    if candle["close"] < candle["open"]:
                        candle["color"] = "roja"
                        signal = "COMPRA"
                        logging.info(f"Señal COMPRA confirmada: Vela ROJA (cuerpo: {cuerpo:.2f}).")
                    # 7) vela verde -> vender total btc obteniendo usdt
                    elif candle["close"] > candle["open"]:
                        candle["color"] = "verde"
                        signal = "VENTA"
                        logging.info(f"Señal VENTA confirmada: Vela VERDE (cuerpo: {cuerpo:.2f}).")
                    else:
                        candle["color"] = "doji"
                        logging.info(f"Vela de apertura NYSE doji neutral ({candle['open']} == {candle['close']}). No se opera.")

                    self.processed_sessions.add(session_key)

        return {
            "strategy_name": self.strategy_name,
            "current_price": current_price,
            "ba_now": ba_now,
            "ny_now": ny_now,
            "signal": signal,
            "candle_info": candle_info,
            "next_session": next_session
        }

    def _compute_commission(self, order, target_asset):
        total = 0.0
        for fill in order.get("fills", []):
            if fill.get("commissionAsset") == target_asset:
                total += float(fill.get("commission", 0.0))
        return total

    def _place_limit_sell_with_retry(self, qty, price):
        """Coloca orden LIMIT SELL ajustando cantidad si hay diferencia mínima de saldo."""
        q = self._format_quantity(qty)
        if q < self.min_qty:
            return None
        try:
            return self.client.order_limit_sell(
                symbol=self.symbol,
                quantity=self._qty_str(q),
                price=self._price_str(price)
            )
        except BinanceAPIException as e:
            if e.code == -2010:
                q2 = self._format_quantity(q - self.step_size)
                if q2 >= self.min_qty:
                    return self.client.order_limit_sell(
                        symbol=self.symbol,
                        quantity=self._qty_str(q2),
                        price=self._price_str(price)
                    )
            raise

    def _place_limit_buy_with_retry(self, usdt_budget, price):
        """Coloca orden LIMIT BUY garantizando qty * price <= usdt_budget."""
        if price <= 0:
            return None
        q = self._format_quantity(usdt_budget / price)
        while q >= self.min_qty and (q * price) > usdt_budget:
            q = self._format_quantity(q - self.step_size)
        if q < self.min_qty or (q * price) < self.min_notional:
            return None
        try:
            return self.client.order_limit_buy(
                symbol=self.symbol,
                quantity=self._qty_str(q),
                price=self._price_str(price)
            )
        except BinanceAPIException as e:
            if e.code == -2010:
                q2 = self._format_quantity(q - self.step_size)
                if q2 >= self.min_qty and (q2 * price) >= self.min_notional:
                    return self.client.order_limit_buy(
                        symbol=self.symbol,
                        quantity=self._qty_str(q2),
                        price=self._price_str(price)
                    )
            raise

    def open_position(self, side, current_price, candle=None):
        """
        6) COMPRA (vela roja): comprar BTC con el total de USDT + orden LIMIT vender total BTC con ROI +1% o ROI -1%.
        7) VENTA (vela verde): vender total BTC obteniendo USDT + orden LIMIT comprar BTC con total USDT con ROI +1% o ROI -1%.
        """
        usdt_free, usdt_total, btc_free, btc_total = self.get_spot_balances(force=True)

        # Guardar métricas de la vela analizada
        if candle:
            self.entry_color = candle.get("color", "roja" if side == "COMPRA" else "verde")
            self.entry_cuerpo = candle.get("cuerpo", 0.0)
            self.entry_mechasup = candle.get("mechasup", 0.0)
            self.entry_mechainf = candle.get("mechainf", 0.0)
        else:
            self.entry_color = "roja" if side == "COMPRA" else "verde"
            self.entry_cuerpo = 0.0
            self.entry_mechasup = 0.0
            self.entry_mechainf = 0.0

        self.usdt_before_entry = usdt_total
        self.btc_before_entry = btc_total
        self.max_gain_pct = 0.0
        self.max_loss_pct = 0.0

        if side == "COMPRA":
            if usdt_free < self.min_notional:
                err = f"Saldo USDT insuficiente para COMPRA ({usdt_free:.2f} USDT < mínimo {self.min_notional:.2f} USDT)"
                logging.error(err)
                self.last_execution_error = err
                return False

            if self.dry_run:
                fee = usdt_free * (self.fee_rate_pct / 100.0)
                bought_btc = self._format_quantity((usdt_free - fee) / current_price)
                if bought_btc < self.min_qty:
                    return False
                self.simulated_usdt = 0.0
                self.simulated_btc += bought_btc
                self.current_position = "COMPRA"
                self.entry_price = current_price
                self.position_qty = self._format_quantity(self.simulated_btc)
                self.tp_price = self._format_price(current_price * (1.0 + self.take_profit_pct / 100.0))
                self.sl_price = self._format_price(current_price * (1.0 - self.stop_loss_pct / 100.0))
                self.entry_time = datetime.now()
                self.last_execution_error = None
                logging.info(f"[DRY-RUN] COMPRA ejecutada: {bought_btc:.5f} {self.base_asset} @ ${current_price:.2f} | TP LIMIT: ${self.tp_price:.2f} | SL: ${self.sl_price:.2f}")
                return True

            try:
                quote_str = self._quote_str(usdt_free)
                try:
                    entry_order = self.client.order_market_buy(symbol=self.symbol, quoteOrderQty=quote_str)
                except BinanceAPIException as e:
                    if e.code == -2010:
                        quote_str = self._quote_str(usdt_free * 0.999)
                        entry_order = self.client.order_market_buy(symbol=self.symbol, quoteOrderQty=quote_str)
                    else:
                        raise

                exec_qty = float(entry_order.get("executedQty", 0.0))
                cumm_quote = float(entry_order.get("cummulativeQuoteQty", 0.0))
                entry_price = (cumm_quote / exec_qty) if exec_qty > 0 else current_price
                btc_fee = self._compute_commission(entry_order, self.base_asset)
                net_btc_bought = max(0.0, exec_qty - btc_fee)

                logging.info(f"COMPRA Spot ejecutada: OrderID={entry_order.get('orderId')} | {exec_qty} {self.base_asset} @ ${entry_price:.2f} (gasto {cumm_quote:.2f} USDT)")

                # Verificar saldo BTC libre total tras la compra
                time.sleep(0.3)
                _, _, btc_free_after, _ = self.get_spot_balances(force=True)
                qty_to_sell = self._format_quantity(btc_free_after)

                if qty_to_sell < self.min_qty:
                    logging.error(f"Cantidad BTC insuficiente tras compra para colocar orden LIMIT de salida ({btc_free_after}).")
                    return False

                tp_price = self._format_price(entry_price * (1.0 + self.take_profit_pct / 100.0))
                sl_price = self._format_price(entry_price * (1.0 - self.stop_loss_pct / 100.0))

                self.current_position = "COMPRA"
                self.entry_price = entry_price
                self.position_qty = qty_to_sell
                self.tp_price = tp_price
                self.sl_price = sl_price
                self.entry_time = datetime.now()
                self.last_execution_error = None

                # Colocar orden LIMIT de venta para TP (+1%)
                tp_order = self._place_limit_sell_with_retry(qty_to_sell, tp_price)
                if tp_order:
                    self.tp_order_id = tp_order.get("orderId")
                    logging.info(f"Orden LIMIT VENTA TP (+{self.take_profit_pct}%) colocada: OrderID={self.tp_order_id} | {qty_to_sell} {self.base_asset} @ ${tp_price:.2f}")
                    if tp_order.get("status") == "FILLED":
                        self._finalize_trade(tp_price, f"TP LIMIT ejecutada inmediatamente @ ${tp_price:.2f}")
                return True

            except Exception as e:
                self.last_execution_error = f"Error Spot COMPRA: {e}"
                logging.error(f"Error ejecutando COMPRA Spot: {e}")
                self._reset_position_state()
                return False

        elif side == "VENTA":
            sell_qty = self._format_quantity(btc_free)
            if sell_qty < self.min_qty or (sell_qty * current_price) < self.min_notional:
                err = f"Saldo BTC insuficiente para VENTA ({btc_free:.6f} BTC < mínimo requerido)"
                logging.error(err)
                self.last_execution_error = err
                return False

            if self.dry_run:
                gross_usdt = sell_qty * current_price
                fee = gross_usdt * (self.fee_rate_pct / 100.0)
                usdt_obtained = gross_usdt - fee
                self.simulated_btc = max(0.0, self.simulated_btc - sell_qty)
                self.simulated_usdt += usdt_obtained
                self.current_position = "VENTA"
                self.entry_price = current_price
                self.position_qty = sell_qty
                self.usdt_trade_budget = self.simulated_usdt
                self.tp_price = self._format_price(current_price * (1.0 - self.take_profit_pct / 100.0))
                self.sl_price = self._format_price(current_price * (1.0 + self.stop_loss_pct / 100.0))
                self.entry_time = datetime.now()
                self.last_execution_error = None
                logging.info(f"[DRY-RUN] VENTA ejecutada: {sell_qty:.5f} {self.base_asset} @ ${current_price:.2f} (obtenido {usdt_obtained:.2f} USDT) | TP LIMIT: ${self.tp_price:.2f} | SL: ${self.sl_price:.2f}")
                return True

            try:
                entry_order = self.client.order_market_sell(
                    symbol=self.symbol,
                    quantity=self._qty_str(sell_qty)
                )
                exec_qty = float(entry_order.get("executedQty", 0.0))
                cumm_quote = float(entry_order.get("cummulativeQuoteQty", 0.0))
                entry_price = (cumm_quote / exec_qty) if exec_qty > 0 else current_price
                usdt_fee = self._compute_commission(entry_order, self.quote_asset)
                net_usdt_obtained = max(0.0, cumm_quote - usdt_fee)

                logging.info(f"VENTA Spot ejecutada: OrderID={entry_order.get('orderId')} | {exec_qty} {self.base_asset} @ ${entry_price:.2f} (obtenido {net_usdt_obtained:.2f} USDT)")

                time.sleep(0.3)
                usdt_free_after, _, _, _ = self.get_spot_balances(force=True)
                usdt_to_use = usdt_free_after

                tp_price = self._format_price(entry_price * (1.0 - self.take_profit_pct / 100.0))
                sl_price = self._format_price(entry_price * (1.0 + self.stop_loss_pct / 100.0))

                self.current_position = "VENTA"
                self.entry_price = entry_price
                self.position_qty = exec_qty
                self.usdt_trade_budget = usdt_to_use
                self.tp_price = tp_price
                self.sl_price = sl_price
                self.entry_time = datetime.now()
                self.last_execution_error = None

                # Colocar orden LIMIT de compra para TP (+1%)
                tp_order = self._place_limit_buy_with_retry(usdt_to_use, tp_price)
                if tp_order:
                    self.tp_order_id = tp_order.get("orderId")
                    logging.info(f"Orden LIMIT COMPRA TP (+{self.take_profit_pct}%) colocada: OrderID={self.tp_order_id} | {tp_order.get('origQty')} {self.base_asset} @ ${tp_price:.2f}")
                    if tp_order.get("status") == "FILLED":
                        self._finalize_trade(tp_price, f"TP LIMIT ejecutada inmediatamente @ ${tp_price:.2f}")
                return True

            except Exception as e:
                self.last_execution_error = f"Error Spot VENTA: {e}"
                logging.error(f"Error ejecutando VENTA Spot: {e}")
                self._reset_position_state()
                return False

        return False

    def calculate_roi_pct(self, current_price):
        if not self.current_position or self.entry_price <= 0:
            return 0.0
        if self.current_position == "COMPRA":
            return ((current_price - self.entry_price) / self.entry_price) * 100.0
        return ((self.entry_price - current_price) / self.entry_price) * 100.0

    def _execute_sl_limit_exit(self, current_price):
        """Cancela la orden LIMIT de TP y ejecuta la salida por SL mediante orden LIMIT al precio actual."""
        side = self.current_position
        if not side:
            return

        if self.dry_run:
            if side == "COMPRA":
                sell_qty = self._format_quantity(self.simulated_btc)
                gross_usdt = sell_qty * current_price
                fee = gross_usdt * (self.fee_rate_pct / 100.0)
                self.simulated_btc = max(0.0, self.simulated_btc - sell_qty)
                self.simulated_usdt += (gross_usdt - fee)
            else:
                usdt_budget = self.simulated_usdt
                fee_btc = (usdt_budget / current_price) * (self.fee_rate_pct / 100.0)
                bought_btc = max(0.0, (usdt_budget / current_price) - fee_btc)
                self.simulated_usdt = 0.0
                self.simulated_btc += bought_btc
            self._finalize_trade(current_price, f"SL LIMIT alcanzado @ ${current_price:.2f}")
            return

        # 1. Cancelar orden LIMIT TP abierta (verificando si se llenó justo antes)
        if self.tp_order_id is not None:
            try:
                self.client.cancel_order(symbol=self.symbol, orderId=self.tp_order_id)
            except Exception:
                pass
            try:
                ord_info = self.client.get_order(symbol=self.symbol, orderId=self.tp_order_id)
                if ord_info.get("status") == "FILLED":
                    self._finalize_trade(self.tp_price, f"TP LIMIT ejecutada antes de cancelar @ ${self.tp_price:.2f}")
                    return
            except Exception as e:
                logging.warning(f"Error verificando orden TP tras cancelación: {e}")

        time.sleep(0.3)
        usdt_free, _, btc_free, _ = self.get_spot_balances(force=True)

        # 2. Colocar orden LIMIT de salida por SL con el total de BTC o total de USDT
        exit_order = None
        try:
            if side == "COMPRA":
                qty_to_sell = self._format_quantity(btc_free)
                if qty_to_sell >= self.min_qty and (qty_to_sell * current_price) >= self.min_notional:
                    limit_px = self._format_price(current_price * 0.999)
                    exit_order = self._place_limit_sell_with_retry(qty_to_sell, limit_px)
                    exit_order = self._wait_limit_fill_or_market_fallback(exit_order, "SELL", qty_to_sell, None)
            else:
                usdt_avail = usdt_free
                if usdt_avail >= self.min_notional:
                    limit_px = self._format_price(current_price * 1.001)
                    exit_order = self._place_limit_buy_with_retry(usdt_avail, limit_px)
                    exit_order = self._wait_limit_fill_or_market_fallback(exit_order, "BUY", None, usdt_avail)
        except Exception as e:
            logging.error(f"Error ejecutando salida LIMIT por SL: {e}")

        exit_px = current_price
        if exit_order and float(exit_order.get("executedQty", 0.0)) > 0:
            exit_px = float(exit_order.get("cummulativeQuoteQty", 0.0)) / float(exit_order.get("executedQty"))

        self._finalize_trade(exit_px, f"SL LIMIT alcanzado @ ${exit_px:.2f}")

    def _wait_limit_fill_or_market_fallback(self, order, side, sell_qty, buy_usdt_budget):
        """Espera brevemente a que la orden LIMIT de SL se ejecute; si queda abierta, cancela y cierra a mercado."""
        if not order:
            return None
        order_id = order.get("orderId")
        for _ in range(5):
            if order.get("status") == "FILLED":
                return order
            time.sleep(0.5)
            try:
                order = self.client.get_order(symbol=self.symbol, orderId=order_id)
            except Exception:
                break

        if order and order.get("status") != "FILLED":
            try:
                self.client.cancel_order(symbol=self.symbol, orderId=order_id)
                time.sleep(0.3)
            except Exception:
                pass
            try:
                order = self.client.get_order(symbol=self.symbol, orderId=order_id)
                if order.get("status") == "FILLED":
                    return order
            except Exception:
                pass

            # Completar remanente si la orden LIMIT no alcanzó a llenarse
            usdt_free, _, btc_free, _ = self.get_spot_balances(force=True)
            if side == "SELL":
                rem_qty = self._format_quantity(min(btc_free, sell_qty or btc_free))
                if rem_qty >= self.min_qty:
                    return self.client.order_market_sell(symbol=self.symbol, quantity=self._qty_str(rem_qty))
            else:
                rem_usdt = min(usdt_free, buy_usdt_budget or usdt_free)
                if rem_usdt >= self.min_notional:
                    return self.client.order_market_buy(symbol=self.symbol, quoteOrderQty=self._quote_str(rem_usdt))
        return order

    def monitor_active_position(self, current_price):
        """Monitorea orden LIMIT TP abierta y condición de SL (-1% ROI)."""
        if not self.current_position:
            return

        roi_pct = self.calculate_roi_pct(current_price)
        if roi_pct > self.max_gain_pct:
            self.max_gain_pct = roi_pct
        if roi_pct < self.max_loss_pct:
            self.max_loss_pct = roi_pct

        # En DRY_RUN simulamos TP y SL contra el precio actual
        if self.dry_run:
            if roi_pct >= self.take_profit_pct:
                if self.current_position == "COMPRA":
                    sell_qty = self._format_quantity(self.simulated_btc)
                    gross_usdt = sell_qty * self.tp_price
                    fee = gross_usdt * (self.fee_rate_pct / 100.0)
                    self.simulated_btc = max(0.0, self.simulated_btc - sell_qty)
                    self.simulated_usdt += (gross_usdt - fee)
                else:
                    usdt_budget = self.simulated_usdt
                    fee_btc = (usdt_budget / self.tp_price) * (self.fee_rate_pct / 100.0)
                    bought_btc = max(0.0, (usdt_budget / self.tp_price) - fee_btc)
                    self.simulated_usdt = 0.0
                    self.simulated_btc += bought_btc
                self._finalize_trade(self.tp_price, f"[DRY-RUN] TP LIMIT alcanzado @ ${self.tp_price:.2f}")
                return

            if roi_pct <= -abs(self.stop_loss_pct):
                self._execute_sl_limit_exit(current_price)
                return
            return

        # En modo real: verificar si la orden LIMIT de TP ya se ejecutó en Binance
        if self.tp_order_id is not None:
            try:
                tp_info = self.client.get_order(symbol=self.symbol, orderId=self.tp_order_id)
                status = tp_info.get("status")
                if status == "FILLED":
                    exec_qty = float(tp_info.get("executedQty", 0.0))
                    cumm_quote = float(tp_info.get("cummulativeQuoteQty", 0.0))
                    fill_px = (cumm_quote / exec_qty) if exec_qty > 0 else self.tp_price
                    self._finalize_trade(fill_px, f"TP LIMIT ejecutada @ ${fill_px:.2f}")
                    return
                elif status in ("CANCELED", "REJECTED", "EXPIRED"):
                    logging.warning(f"Orden TP LIMIT {self.tp_order_id} terminó con estado {status}.")
                    self._finalize_trade(current_price, f"Orden TP {status}")
                    return
            except Exception as e:
                logging.error(f"Error consultando orden TP LIMIT {self.tp_order_id}: {e}")

        # Verificar Stop Loss por ROI (-1%)
        if roi_pct <= -abs(self.stop_loss_pct):
            self._execute_sl_limit_exit(current_price)

    def _finalize_trade(self, exit_price, reason=""):
        """Calcula PnL real en USDT y BTC, registra en 2datos.txt y limpia la posición."""
        if not self.current_position:
            return

        side = self.current_position
        exit_time = datetime.now()
        dur_secs = (exit_time - self.entry_time).total_seconds() if self.entry_time else 0.0

        logging.info(f"CERRANDO OPERACION {side} ({reason}) @ ${exit_price:.2f}")

        if not self.dry_run:
            time.sleep(0.5)

        _, usdt_total_after, _, btc_total_after = self.get_spot_balances(force=True)

        # 5) PnL usdt (2 decimales) y PnL btc (4 decimales)
        pnl_usdt = round(usdt_total_after - self.usdt_before_entry, 2)
        pnl_btc = round(btc_total_after - self.btc_before_entry, 4)

        self.cumulative_pnl_usdt = round(self.cumulative_pnl_usdt + pnl_usdt, 2)
        self.cumulative_pnl_btc = round(self.cumulative_pnl_btc + pnl_btc, 4)

        self._record_trade_data(
            exit_time=exit_time,
            color=self.entry_color,
            cuerpo=self.entry_cuerpo,
            mechasup=self.entry_mechasup,
            mechainf=self.entry_mechainf,
            op_side=side.lower(),
            dur_secs=dur_secs,
            max_gain_pct=self.max_gain_pct,
            max_loss_pct=self.max_loss_pct,
            pnl_usdt=pnl_usdt,
            pnl_total_usdt=self.cumulative_pnl_usdt,
            pnl_btc=pnl_btc,
            pnl_total_btc=self.cumulative_pnl_btc
        )

        self._reset_position_state()

    def _reset_position_state(self):
        self.current_position = None
        self.entry_price = 0.0
        self.position_qty = 0.0
        self.entry_time = None
        self.tp_order_id = None
        self.tp_price = 0.0
        self.sl_price = 0.0
        self.usdt_trade_budget = 0.0
        self.max_gain_pct = 0.0
        self.max_loss_pct = 0.0
        self.entry_color = ""
        self.entry_cuerpo = 0.0
        self.entry_mechasup = 0.0
        self.entry_mechainf = 0.0

    def _record_trade_data(
        self,
        exit_time,
        color,
        cuerpo,
        mechasup,
        mechainf,
        op_side,
        dur_secs,
        max_gain_pct,
        max_loss_pct,
        pnl_usdt,
        pnl_total_usdt,
        pnl_btc,
        pnl_total_btc,
    ):
        """
        DETALLES 5: Graba en 2datos.txt con columnas alineadas a la izquierda, cabecera en 1 línea y sin líneas de tabla:
        fecha, hora, verde/roja, cuerpo, mechasup, mechainf, compra/venta, duracion operacion, % ganancia maximo, % perdida maximo, PnL usdt, PnL total usdt, PnL btc, PnL total btc
        """
        if op_side == "venta":
            is_win = pnl_btc >= 0
        else:
            is_win = pnl_usdt >= 0

        if is_win:
            self.winning_trades += 1
        else:
            self.losing_trades += 1

        fecha_str = exit_time.strftime("%Y-%m-%d")
        hora_str = exit_time.strftime("%H:%M:%S")
        color_str = str(color).lower()
        cuerpo_str = f"{cuerpo:.2f}"
        mechasup_str = f"{mechasup:.2f}"
        mechainf_str = f"{mechainf:.2f}"
        op_side_str = str(op_side).lower()

        mins = int(dur_secs // 60)
        secs = int(dur_secs % 60)
        dur_str = f"{mins:02d}m {secs:02d}s"

        gain_max_str = f"+{max_gain_pct:.2f}%"
        loss_max_str = f"{max_loss_pct:.2f}%" if max_loss_pct <= 0 else f"-{max_loss_pct:.2f}%"

        pnl_usdt_str = f"+{pnl_usdt:.2f}" if pnl_usdt >= 0 else f"{pnl_usdt:.2f}"
        pnl_total_usdt_str = f"+{pnl_total_usdt:.2f}" if pnl_total_usdt >= 0 else f"{pnl_total_usdt:.2f}"
        pnl_btc_str = f"+{pnl_btc:.4f}" if pnl_btc >= 0 else f"{pnl_btc:.4f}"
        pnl_total_btc_str = f"+{pnl_total_btc:.4f}" if pnl_total_btc >= 0 else f"{pnl_total_btc:.4f}"

        row = [
            fecha_str,
            hora_str,
            color_str,
            cuerpo_str,
            mechasup_str,
            mechainf_str,
            op_side_str,
            dur_str,
            gain_max_str,
            loss_max_str,
            pnl_usdt_str,
            pnl_total_usdt_str,
            pnl_btc_str,
            pnl_total_btc_str,
        ]

        line = " ".join(val.ljust(col[2]) for val, col in zip(row, self.DATA_COLUMNS)).rstrip() + "\n"

        try:
            with open(self.data_file_path, "a", encoding="utf-8") as f:
                f.write(line)
            logging.info(f"Operación registrada en 2datos.txt: {line.strip()}")
        except Exception as e:
            logging.error(f"Error escribiendo en {self.data_file_path}: {e}")

    def get_recent_data_lines(self, limit=10):
        """Obtiene la cabecera de 2datos.txt (2 líneas) y los últimos `limit` registros."""
        default_headers = self._header_lines()
        if not os.path.exists(self.data_file_path):
            return default_headers

        try:
            with open(self.data_file_path, "r", encoding="utf-8") as f:
                raw_lines = [ln.rstrip("\r\n") for ln in f.readlines() if ln.strip()]
            if not raw_lines:
                return default_headers

            header_lines = [ln for ln in raw_lines if not ln.lstrip()[0].isdigit()]
            if not header_lines:
                header_lines = default_headers
            rows = [ln for ln in raw_lines if ln.lstrip()[0].isdigit()]
            return header_lines + rows[-limit:]
        except Exception as e:
            logging.warning(f"No se pudo leer {self.data_file_path} para pantalla: {e}")
            return default_headers

    def build_screen_lines(self, strat_data, roi_pct, dur_secs):
        """
        Construye las líneas monocromas para cabecera (Detalles 2), estado actual (Detalles 3)
        y cabecera de 2datos.txt con los últimos 10 registros.
        """
        _, usdt_total, _, btc_total = self.get_spot_balances()
        curr_price = strat_data["current_price"]

        if self.current_position and self.entry_price > 0:
            mins = int(dur_secs // 60)
            secs = int(dur_secs % 60)
            dur_str = f"{mins:02d}m {secs:02d}s"
            pnl_sign = "+" if roi_pct >= 0 else ""
            pos_line = (
                f"{self.current_position} | Cantidad: {self.position_qty:.5f} {self.base_asset} | "
                f"Entrada: ${self.entry_price:.2f} | ROI: {pnl_sign}{roi_pct:.2f}% | "
                f"TP LIMIT: ${self.tp_price:.2f} (+{self.take_profit_pct:.1f}%) | "
                f"SL: ${self.sl_price:.2f} (-{self.stop_loss_pct:.1f}%) | "
                f"Duracion: {dur_str}"
            )
        else:
            pos_line = "SIN POSICION"

        ba_now = strat_data["ba_now"]
        now_str = ba_now.strftime("%Y-%m-%d %H:%M:%S")
        next_sess = strat_data.get("next_session")
        if next_sess:
            rem_secs = max(0, int(next_sess["diff"].total_seconds()))
            h = rem_secs // 3600
            m = (rem_secs % 3600) // 60
            s = rem_secs % 60
            countdown_fmt = f"{h:02d}:{m:02d}:{s:02d}"
            target_str = next_sess["target_dt"].strftime("%Y-%m-%d %H:%M")
            horario_line = f"{now_str} (BA) | Proxima apertura NYSE 09:30 NY ({target_str}): cuenta regresiva {countdown_fmt}"
        else:
            horario_line = f"{now_str} (BA)"

        lines = [
            # Detalles 2: Formato de cabecera
            "BOT DE TRADING AUTOMATICO BINANCE - ESTRATEGIA VELA APERTURA",
            f"simbolo: {self.symbol} | modo: {self.mode}",
            f"saldo spot usdt: {usdt_total:.2f} USDT | saldo spot btc: {btc_total:.4f} BTC",
            "dias y horarios: Lunes a Viernes dias habiles de bolsa de New York a las 09:30 hs (horario New York por la mañana)",
            (
                f"reglas: Vela apertura 1 min | roja -> comprar btc con total usdt, limit vender total btc ROI +{self.take_profit_pct:.1f}%/-{self.stop_loss_pct:.1f}% | "
                f"verde -> vender total btc, limit comprar btc con total usdt ROI +{self.take_profit_pct:.1f}%/-{self.stop_loss_pct:.1f}% | max 1 compra a la vez"
            ),
            "",
            # Detalles 3: Formato del estado actual para estrategia
            f"nombre de estrategia: {strat_data['strategy_name']}",
            f"precio: ${curr_price:.2f}",
            f"horario: {horario_line}",
            f"posicion: {pos_line}",
            "",
        ]
        # Visualizar en pantalla: cabecera de 2datos.txt y últimos 10 registros
        lines.extend(self.get_recent_data_lines(limit=10))
        return lines

    def render_screen(self, strat_data, roi_pct, dur_secs):
        """
        DETALLES 4:
        - Cabecera siempre visible en pantalla.
        - Únicamente el estado actual visible.
        - Sin colores en todo el texto visualizado.
        - Reposicionar el cursor al inicio (\033[H) en vez de borrar toda la pantalla.
        """
        lines = self.build_screen_lines(strat_data, roi_pct, dur_secs)
        output_buffer = "\033[H" + "\n".join(f"{ln}\033[K" for ln in lines) + "\n\033[J"
        sys.stdout.write(output_buffer)
        sys.stdout.flush()

    def run(self):
        """Bucle principal de ejecución del bot Spot."""
        logging.info("Bucle principal de monitoreo Spot Vela apertura iniciado.")

        os.system("cls" if os.name == "nt" else "clear")

        while True:
            try:
                ba_now = datetime.now(TZ_BA)
                curr_price = self.get_latest_price()

                if curr_price == 0.0:
                    time.sleep(self.poll_interval)
                    continue

                # 1. Monitorear posición activa (TP LIMIT y SL -1% ROI)
                if self.current_position:
                    self.monitor_active_position(curr_price)

                roi_pct = 0.0
                dur_secs = 0.0
                if self.current_position and self.entry_price > 0:
                    dur_secs = (datetime.now() - self.entry_time).total_seconds() if self.entry_time else 0.0
                    roi_pct = self.calculate_roi_pct(curr_price)

                # 2. Analizar vela apertura NYSE 09:30 hs (horario New York)
                strat_data = self.analyze_strategy(curr_price, ba_now)

                # 3. Renderizar pantalla monocroma
                self.render_screen(strat_data=strat_data, roi_pct=roi_pct, dur_secs=dur_secs)

                # 4. Lógica de entradas (máximo 1 operación a la vez)
                if self.current_position is None and strat_data["signal"]:
                    self.open_position(
                        side=strat_data["signal"],
                        current_price=curr_price,
                        candle=strat_data.get("candle_info")
                    )

                time.sleep(self.poll_interval)

            except KeyboardInterrupt:
                print("\n[!] Bot detenido por el usuario.")
                logging.info("Bot detenido manualmente por el usuario (KeyboardInterrupt).")
                break
            except Exception as e:
                logging.error(f"Excepción en bucle principal: {e}")
                time.sleep(self.poll_interval)


if __name__ == "__main__":
    bot = BinanceOpeningCandleBot()
    bot.run()
