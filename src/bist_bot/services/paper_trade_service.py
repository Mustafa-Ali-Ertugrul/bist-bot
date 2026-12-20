"""Paper trade persistence and lifecycle update helpers."""

from __future__ import annotations

from datetime import UTC, date, datetime
from typing import Any

from bist_bot.app_logging import get_logger
from bist_bot.config.settings import settings as default_settings
from bist_bot.market_calendar import (
    TR,
    bist_eod_time,
    is_bist_holiday,
    missed_session_days,
    session_eod_datetime,
)
from bist_bot.strategy.regime import detect_regime
from bist_bot.strategy.signal_models import Signal, SignalType

logger = get_logger(__name__, component="paper_trade")


def paper_direction_from_signal_type(signal_type: str) -> str:
    """Map a persisted signal type string to the paper trade position direction."""
    try:
        parsed = SignalType(signal_type)
    except ValueError:
        return "long"
    return "short" if parsed.is_sell else "long"


class PaperTradeService:
    def __init__(
        self,
        fetcher,
        db,
        settings: Any | None = None,
        costs: Any | None = None,
        alerter: Any | None = None,
    ) -> None:
        self.fetcher = fetcher
        self.db = db
        self.settings = settings or default_settings
        self.costs = costs
        # B3: ops alert callback (scanner, notifier.send_message ile baglar).
        self._alerter = alerter
        # Faz 3 P2: in-memory trailing extremes (ticker -> max price for long,
        # min price for short). Restart-safe degradation: on restart the map is
        # empty and the original stop applies until prices re-ratchet it.
        self._trail_extremes: dict[str, float] = {}
        # B3: per-ticker consecutive price-miss counters (delist/kirik veri).
        self._price_skip_counts: dict[str, int] = {}
        self._price_skip_warned: set[str] = set()

    @staticmethod
    def _close_price(df: Any, ticker: str) -> float | None:
        """Last close of a price frame, or ``None`` when unusable."""
        if df is None:
            return None
        try:
            if len(df) == 0 or "close" not in df.columns:
                return None
        except Exception:
            return None
        try:
            return float(df["close"].iloc[-1])
        except (TypeError, ValueError, KeyError, IndexError) as exc:
            logger.warning(
                "paper_price_parse_skipped",
                ticker=ticker,
                error_type=type(exc).__name__,
            )
            return None
        except Exception:
            return None

    @staticmethod
    def net_profit_pct(
        entry_price: float,
        exit_price: float,
        costs: Any | None = None,
        direction: str = "long",
    ) -> float:
        """Direction-aware net PnL percentage (fees included).

        Long:  PnL = (exit - entry) / entry,  fees = buy(entry) + sell(exit)
        Short: PnL = (entry - exit) / entry,  fees = sell(entry) + buy(exit)
        """
        from bist_bot.risk.costs import DEFAULT_COSTS, TradingCosts

        trading_costs: TradingCosts = costs if isinstance(costs, TradingCosts) else DEFAULT_COSTS
        if entry_price <= 0:
            return 0.0
        if direction == "short":
            total_fees = trading_costs.round_trip_cost(exit_price, entry_price)
            gross_pct = (entry_price - exit_price) / entry_price * 100
        else:
            total_fees = trading_costs.round_trip_cost(entry_price, exit_price)
            gross_pct = (exit_price - entry_price) / entry_price * 100
        fee_pct = total_fees / entry_price * 100
        return round(gross_pct - fee_pct, 4)

    def _is_in_paper_cooldown(self, ticker: str) -> bool:
        """Check if ticker has been recently closed in paper trade (cooldown period)."""
        cooldown_days = int(getattr(self.settings, "PAPER_COOLDOWN_DAYS", 5))
        if cooldown_days <= 0:
            return False
        try:
            recent = self.db.get_recent_closed_trades(ticker, days=cooldown_days)
            return len(recent) > 0
        except Exception:
            # Cooldown hatasi sessizce engeli kaldirir: her zaman logla.
            logger.exception("paper_cooldown_check_failed", ticker=ticker)
            return False

    def queue_actionable_signals(self, signals) -> bool:
        if not getattr(self.settings, "PAPER_MODE", False):
            return False

        # One open position per ticker: scans run every 15 min and the same
        # actionable signal would otherwise re-open (stack) the position.
        try:
            open_tickers = {trade.ticker for trade in self.db.get_open_paper_trades()}
        except Exception:
            # Fail closed: without the open-position view we cannot rule out stacking.
            logger.exception("paper_open_positions_check_failed")
            return False
        shorts_enabled = bool(getattr(self.settings, "PAPER_SHORTS_ENABLED", False))

        processed = 0
        failed = 0
        for signal in signals:
            if signal.ticker in open_tickers:
                logger.info("paper_trade_skipped_already_open", ticker=signal.ticker)
                continue
            if signal.signal_type.is_sell and not shorts_enabled:
                logger.info("paper_trade_skipped_short_disabled", ticker=signal.ticker)
                continue
            # B3: tek bozuk hisse taramanin kalanini durdurmasin — izole +
            # sayaclanir (processed/failed ozeti logda).
            try:
                self._queue_single_signal(signal)
                open_tickers.add(signal.ticker)
                processed += 1
            except Exception as exc:
                failed += 1
                logger.exception(
                    "paper_trade_queue_signal_failed",
                    ticker=signal.ticker,
                    error_type=type(exc).__name__,
                    error=str(exc),
                )
        if processed or failed:
            logger.info(
                "paper_trade_queue_summary",
                processed=processed,
                failed=failed,
            )
        return failed == 0

    def _queue_single_signal(self, signal) -> None:
        # === Faz 3: cooldown kontrolü ===
        if self._is_in_paper_cooldown(signal.ticker):
            logger.info(
                "paper_trade_cooldown",
                ticker=signal.ticker,
                reason="recently closed within cooldown window",
            )
            return

        regime_frame = self.fetcher.fetch_single(signal.ticker, period="3mo")
        fetch_meta_getter = getattr(self.fetcher, "get_last_history_fetch_meta", None)
        fetch_meta_raw = (
            fetch_meta_getter(signal.ticker, "3mo", getattr(self.settings, "DATA_INTERVAL", "1d"))
            if callable(fetch_meta_getter)
            else None
        )
        fetch_meta = fetch_meta_raw if isinstance(fetch_meta_raw, dict) else {}
        if regime_frame is None:
            logger.warning(
                "paper_trade_regime_data_unavailable",
                ticker=signal.ticker,
                fetch_source=fetch_meta.get("source", "unknown"),
                fetch_status=fetch_meta.get("status", "unknown"),
                fetch_reason=fetch_meta.get("reason"),
            )
        regime_enum = detect_regime(regime_frame)
        regime = regime_enum.value if regime_enum else "UNKNOWN"
        if regime == "UNKNOWN":
            logger.info(
                "paper_trade_regime_unknown",
                ticker=signal.ticker,
                fetch_source=fetch_meta.get("source", "unknown"),
                fetch_status=fetch_meta.get("status", "unknown"),
                fetch_reason=fetch_meta.get("reason"),
                has_frame=regime_frame is not None,
                candle_count=len(regime_frame) if regime_frame is not None else 0,
            )
        direction = "short" if signal.signal_type.is_sell else "long"
        trade_id = self.db.add_paper_trade(
            ticker=signal.ticker,
            signal_type=signal.signal_type.value,
            signal_price=signal.price,
            signal_time=signal.timestamp,
            stop_loss=signal.stop_loss,
            target_price=signal.target_price,
            score=int(signal.score),
            regime=regime,
            direction=direction,
        )
        self._record_ledger_open(trade_id, signal, regime, direction)

    def _record_ledger_open(
        self, paper_trade_id: Any, signal: Signal, regime: str, direction: str
    ) -> None:
        """Sprint 2: dual-write the paper open into the unified trade ledger.

        Failure is isolated — ledger problems must never break paper trading
        (same B3 isolation contract as the rest of the queue path).
        """
        try:
            recorder = getattr(self.db, "record_ledger_open", None)
            if not callable(recorder):
                return
            recorder(
                kind="PAPER",
                ticker=signal.ticker,
                signal_type=signal.signal_type.value,
                direction=direction,
                score=float(signal.score),
                regime=regime,
                entry_price=float(signal.price),
                entry_time=signal.timestamp,
                stop_loss=signal.stop_loss,
                target_price=signal.target_price,
                paper_trade_id=paper_trade_id if isinstance(paper_trade_id, int) else None,
                source="live",
            )
        except Exception as exc:
            logger.warning(
                "ledger_open_write_failed",
                ticker=signal.ticker,
                error_type=type(exc).__name__,
                error=str(exc),
            )

    def _record_ledger_close(
        self,
        trade: Any,
        exit_price: float,
        reason: str,
        direction: str,
        net_pct: float,
        exit_time: datetime | None = None,
    ) -> None:
        """Sprint 2: mirror a paper close into the unified trade ledger.

        Records both gross (fee-free) and net (fee-adjusted) PnL so the
        historical net/gross ambiguity of ``actual_profit_pct`` never recurs.
        """
        try:
            closer = getattr(self.db, "record_ledger_close", None)
            if not callable(closer):
                return
            entry = float(trade.signal_price)
            if entry > 0:
                if direction == "short":
                    gross_pct = (entry - exit_price) / entry * 100.0
                else:
                    gross_pct = (exit_price - entry) / entry * 100.0
                gross_pct = round(gross_pct, 6)
            else:
                gross_pct = None
            closer(
                "PAPER",
                paper_trade_id=getattr(trade, "id", None),
                ticker=trade.ticker,
                exit_price=exit_price,
                close_reason=reason,
                gross_pnl_pct=gross_pct,
                net_pnl_pct=net_pct,
                exit_time=exit_time,
            )
        except Exception as exc:
            logger.warning(
                "ledger_close_write_failed",
                ticker=trade.ticker,
                error_type=type(exc).__name__,
                error=str(exc),
            )

    @staticmethod
    def _trade_direction(trade: Any) -> str:
        """Resolve position direction: persisted column first, signal type for legacy rows."""
        direction = getattr(trade, "direction", None)
        if direction in ("long", "short"):
            return direction
        return paper_direction_from_signal_type(getattr(trade, "signal_type", ""))

    def update_open_trades(
        self, signals: list[Signal] | None = None, *, now: datetime | None = None
    ) -> None:
        """Lifecycle update with direction-aware stop/target checks.

        Long:  stop hits when price <= stop, target when price >= target.
        Short: stop hits when price >= stop, target when price <= target.
        When both levels are crossed by the same price the stop wins (conservative,
        matching the backtest measurement contract).

        Close priority: OPPOSITE_SIGNAL > STOP_HIT > TRAIL_STOP_HIT > TARGET_HIT
        > EOD_CLOSE.

        Faz 3 P1 (EOD discipline): after ``bist_eod_time(date)`` (the safe
        post-auction boundary, half-day aware, holidays excluded) every
        still-open paper position
        closes with reason ``EOD_CLOSE`` — same contract as
        ``SignalOutcomeTracker._is_eod``. ``now`` is injectable for tests;
        defaults to ``datetime.now(UTC)``.

        Faz 3 P2 (trailing stop): when ``TRAILING_STOP_ENABLED`` is true, an
        in-memory extreme (high-water for long / low-water for short, seeded at
        entry price) ratchets a trail at ``TRAILING_STOP_PCT`` percent. The
        trail only ever tightens the original stop; crossing it closes with
        ``TRAIL_STOP_HIT``. In-memory by design: restart degrades safely to the
        original stop.

        Price-source contract (single source of truth):
        current scan ``signals`` are the primary price source (zero-latency);
        only tickers missing from the scan are fetched, one ticker at a time
        via ``fetcher.fetch_single`` when available (whole-watchlist
        ``fetch_all`` is the fallback for whatever stays unresolved). When
        ``signals`` is None/empty the fetch fallback is used for all tickers
        (result identical, only optimization skipped).
        """
        if not getattr(self.settings, "PAPER_MODE", False):
            return

        open_trades = self.db.get_open_paper_trades()
        if not open_trades:
            return

        effective_now = now or datetime.now(UTC)
        trail_enabled = bool(getattr(self.settings, "TRAILING_STOP_ENABLED", False))
        try:
            trail_pct = float(getattr(self.settings, "TRAILING_STOP_PCT", 2.0))
        except (TypeError, ValueError):
            trail_pct = 2.0

        unique_tickers = list({trade.ticker for trade in open_trades})
        unique_set = set(unique_tickers)

        # Primary price source: scan signals (zero-latency); build lookup for
        # opposite-signal check at the same time.
        signal_lookup: dict[str, Signal] = {}
        prices: dict[str, float] = {}
        if signals:
            for sig in signals:
                signal_lookup[sig.ticker] = sig
                if sig.ticker in unique_set:
                    try:
                        prices[sig.ticker] = float(sig.price)
                    except (TypeError, ValueError):
                        pass

        # Fetch only missing tickers (fallback). Prefer per-ticker fetch_single
        # so a handful of open positions never pulls the whole watchlist; fall
        # back to fetch_all for whatever stays unresolved (legacy fetchers
        # without fetch_single, or fetch_all-mocked batches) — documented
        # fallback, result unchanged, only the optimization is skipped.
        missing = [t for t in unique_tickers if t not in prices]
        if missing:
            resolved: dict[str, float] = {}
            fetch_single = getattr(self.fetcher, "fetch_single", None)
            if callable(fetch_single):
                for ticker in missing:
                    try:
                        frame = fetch_single(ticker, period="1d", force=False)
                    except Exception as exc:
                        logger.warning(
                            "paper_price_fetch_single_failed",
                            ticker=ticker,
                            error=str(exc),
                        )
                        continue
                    price = self._close_price(frame, ticker)
                    if price is not None:
                        resolved[ticker] = price
            unresolved = [t for t in missing if t not in resolved]

            if unresolved:
                try:
                    batch = self.fetcher.fetch_all(period="1d", force=False) or {}
                except Exception as exc:
                    logger.error(
                        "paper_price_fetch_empty",
                        error=str(exc),
                        missing_tickers=unresolved,
                    )
                    batch = {}
                for ticker in unresolved:
                    price = self._close_price(batch.get(ticker), ticker)
                    if price is not None:
                        resolved[ticker] = price

            prices.update(resolved)

        # B3: "if not prices: return" erken cikisi kaldirildi — fiyat hic
        # gelmediginde her acik pozisyon miss sayacina dusmeli (sessiz OPEN
        # kalmasin). Dongu bos fiyat sozlugunde de guvenle calisir.
        for trade in open_trades:
            current = prices.get(trade.ticker)
            if current is None:
                # B3: sessiz continue YOK — kirik veri sayaclanir, esik sonrasi
                # bir kez uyarilir (spamsiz), fiyat geri gelince sifirlanir.
                self._record_price_skip(trade.ticker)
                continue

            self._price_skip_counts.pop(trade.ticker, None)
            self._price_skip_warned.discard(trade.ticker)

            direction = self._trade_direction(trade)

            # === Faz 3: Opposite_signal kapanışı (direction-aware) ===
            opposite_signal = False
            if trade.ticker in signal_lookup:
                sig = signal_lookup[trade.ticker]
                if direction == "short":
                    opposite = sig.signal_type.is_buy
                else:
                    opposite = sig.signal_type.is_sell
                # Only close on strong enough opposite signal
                if opposite and abs(sig.score) >= 15:
                    opposite_signal = True

            if opposite_signal:
                self._close_trade(trade, current, "OPPOSITE_SIGNAL", direction)
                self._trail_extremes.pop(trade.ticker, None)
                continue

            # === Faz 3 P2: trailing stop extreme ratchet (in-memory) ===
            trail_stop: float | None = None
            if trail_enabled and trail_pct > 0:
                seeded = self._trail_extremes.get(trade.ticker)
                if seeded is None:
                    seeded = trade.signal_price
                if direction == "short":
                    extreme = min(seeded, current)
                    trail_stop = extreme * (1 + trail_pct / 100.0)
                else:
                    extreme = max(seeded, current)
                    trail_stop = extreme * (1 - trail_pct / 100.0)
                self._trail_extremes[trade.ticker] = extreme

            if direction == "short":
                stop_hit = trade.stop_loss and current >= trade.stop_loss
                target_hit = trade.target_price and current <= trade.target_price
                # Trail only classifies as TRAIL when it is tighter than the
                # original stop; otherwise the original STOP_HIT contract wins.
                trail_hit = (
                    trail_stop is not None
                    and (not trade.stop_loss or trail_stop < trade.stop_loss)
                    and current >= trail_stop
                )
            else:
                stop_hit = trade.stop_loss and current <= trade.stop_loss
                target_hit = trade.target_price and current >= trade.target_price
                trail_hit = (
                    trail_stop is not None
                    and (not trade.stop_loss or trail_stop > trade.stop_loss)
                    and current <= trail_stop
                )

            closed = False
            if stop_hit:
                self._close_trade(trade, current, "STOP_HIT", direction)
                closed = True
            elif trail_hit:
                self._close_trade(trade, current, "TRAIL_STOP_HIT", direction)
                closed = True
            elif target_hit:
                self._close_trade(trade, current, "TARGET_HIT", direction)
                closed = True
            elif self._is_eod(effective_now):
                # === Faz 3 P1: EOD discipline — no intraday position survives
                # the session; mirrors SignalOutcomeTracker's EOD contract.
                self._close_trade(trade, current, "EOD_CLOSE", direction)
                closed = True

            if closed:
                self._trail_extremes.pop(trade.ticker, None)

        logger.info("paper_trade_update_completed", ticker_count=len(prices))

    def reconcile_missed_sessions(
        self, fetcher: Any | None = None, *, now: datetime | None = None
    ) -> dict[str, int]:
        """Bilgisayar kapalıyken kaçırılan seansları tarihsel günlük barla kapat.

        Açılışta bir kez çağrılır. Canlı kontratla birebir (close-only seviye
        kontrolü — paper canlıda da high/low bakmaz): barı bulunan ilk kaçırılmış
        seans pozisyonu kapatır, çıkış zaman damgası o seansın EOD'udur.
        Opposite-signal ve trailing bu replay'de yoktur (scan-anı olaylarıdır;
        stop orijinal seviyeden uygulanır — restart-safe davranışla aynı).
        Asla fiyat uydurulmaz.
        """
        effective_now = now or datetime.now(UTC)
        if effective_now.tzinfo is None:
            effective_now = effective_now.replace(tzinfo=UTC)
        summary = {"stale": 0, "closed": 0, "skipped_no_bars": 0, "errors": 0}
        if not bool(getattr(self.settings, "MISSED_SESSION_RECONCILE", True)):
            return summary
        if not getattr(self.settings, "PAPER_MODE", False):
            return summary
        max_days = int(getattr(self.settings, "MISSED_SESSION_RECONCILE_MAX_DAYS", 10) or 0)
        fetcher = fetcher if fetcher is not None else self.fetcher
        if fetcher is None:
            return summary
        try:
            open_trades = self.db.get_open_paper_trades()
        except Exception as exc:
            logger.warning("paper_reconcile_read_failed", error=str(exc))
            return summary
        for trade in open_trades:
            try:
                signal_time = trade.signal_time
                if not isinstance(signal_time, datetime):
                    raise ValueError("signal_time missing")
                if signal_time.tzinfo is None:
                    signal_time = signal_time.replace(tzinfo=UTC)
                days = missed_session_days(signal_time, effective_now)
            except Exception as exc:
                logger.warning(
                    "paper_reconcile_trade_failed",
                    ticker=getattr(trade, "ticker", "?"),
                    error=str(exc),
                )
                summary["errors"] += 1
                continue
            if max_days > 0:
                days = days[-max_days:]
            if not days:
                continue
            summary["stale"] += 1
            try:
                bars = fetcher.fetch_single(trade.ticker, period="3mo")
            except Exception as exc:
                logger.warning(
                    "paper_reconcile_fetch_failed",
                    ticker=trade.ticker,
                    error=str(exc),
                )
                bars = None
            if self._replay_trade_days(trade, days, bars):
                summary["closed"] += 1
            else:
                summary["skipped_no_bars"] += 1
        logger.info("paper_reconcile_completed", **summary)
        return summary

    def _replay_trade_days(
        self, trade: Any, days: list[date], bars: Any | None
    ) -> bool:
        """Kaçırılan seansları sırayla değerlendir; barı bulunan ilk seans kapatır."""
        if bars is None or getattr(bars, "empty", True):
            return False
        try:
            bar_dates = [d.date() for d in bars.index]
        except (AttributeError, TypeError, ValueError):
            return False
        direction = self._trade_direction(trade)
        for day in days:
            idx = [i for i, d in enumerate(bar_dates) if d == day]
            if not idx:
                continue
            row = bars.iloc[idx[-1]]
            try:
                close = float(row["close"])
            except (KeyError, TypeError, ValueError):
                try:
                    close = float(row["Close"])
                except (KeyError, TypeError, ValueError):
                    continue
            if close <= 0:
                continue
            if direction == "short":
                stop_hit = trade.stop_loss and close >= trade.stop_loss
                target_hit = trade.target_price and close <= trade.target_price
            else:
                stop_hit = trade.stop_loss and close <= trade.stop_loss
                target_hit = trade.target_price and close >= trade.target_price
            if stop_hit:
                reason = "STOP_HIT"
            elif target_hit:
                reason = "TARGET_HIT"
            else:
                reason = "EOD_CLOSE"
            eod_now = session_eod_datetime(day).astimezone(UTC)
            profit_pct = self.net_profit_pct(
                trade.signal_price, close, self.costs, direction
            )
            self._close_trade(
                trade, close, reason, direction, closed_at=eod_now, profit_pct=profit_pct
            )
            self._trail_extremes.pop(trade.ticker, None)
            logger.info(
                "paper_reconciled_close",
                ticker=trade.ticker,
                close_reason=reason,
                exit_price=round(close, 2),
                exit_ts=eod_now.isoformat(),
            )
            return True
        return False

    def _record_price_skip(self, ticker: str) -> None:
        """Count consecutive price misses; alert once past the threshold."""
        from bist_bot.app_metrics import inc_counter

        count = self._price_skip_counts.get(ticker, 0) + 1
        self._price_skip_counts[ticker] = count
        inc_counter("bist_paper_close_skip_total")
        threshold = max(1, int(getattr(self.settings, "PAPER_CLOSE_SKIP_WARN_THRESHOLD", 5)))
        if count >= threshold and ticker not in self._price_skip_warned:
            self._price_skip_warned.add(ticker)
            logger.error(
                "paper_trade_price_missing",
                ticker=ticker,
                consecutive_misses=count,
                hint="delist veya kirik veri — pozisyon kapanamiyor",
            )
            if callable(self._alerter):
                try:
                    self._alerter(
                        f"⚠️ <b>{ticker}</b> için {count} taramadır fiyat gelmiyor "
                        f"(delist/kırık veri?). Paper pozisyonu kapanamıyor — kontrol et!"
                    )
                except Exception:
                    logger.warning("paper_trade_skip_alert_failed", ticker=ticker)

    def _is_eod(self, now: datetime) -> bool:
        """Session-end check — identical contract to SignalOutcomeTracker._is_eod.

        Uses market_calendar.bist_eod_time (half-day aware) and excludes
        holidays/weekends. Any error degrades to "not EOD" (fail-open keeps the
        position under its normal stop/target contract).
        """
        try:
            local_now = now.astimezone(TR)
            d = local_now.date()
            if is_bist_holiday(d):
                return False
            return local_now.time() >= bist_eod_time(d)
        except Exception:
            return False

    def _close_trade(
        self,
        trade: Any,
        current: float,
        reason: str,
        direction: str,
        *,
        closed_at: datetime | None = None,
        profit_pct: float | None = None,
    ) -> None:
        """Close a paper trade with direction-aware net PnL recorded.

        B3: trade.id ile kapatilir — ayni ticker'da iki acik pozisyon varken
        seviyeler/PnL kardes isleme karismaz. ``closed_at`` verilirse (missed
        session replay) çıkış zaman damgası tarihsel olur; yoksa şimdi.
        """
        if profit_pct is None:
            profit_pct = self.net_profit_pct(trade.signal_price, current, self.costs, direction)
        # closed_at yalnızca replay'de verilir; canlı akışta çağrı imzası
        # değişmez (regresyon testleri ve MagicMock assert'leri korunur).
        extra = {"closed_at": closed_at} if closed_at is not None else {}
        self.db.close_paper_trade(
            trade.ticker,
            current,
            reason,
            actual_profit_pct=profit_pct,
            trade_id=getattr(trade, "id", None),
            **extra,
        )
        self._record_ledger_close(
            trade, current, reason, direction, profit_pct, exit_time=closed_at
        )
        event = {
            "STOP_HIT": "paper_trade_stop_hit",
            "TARGET_HIT": "paper_trade_target_hit",
            "OPPOSITE_SIGNAL": "paper_trade_opposite_signal_exit",
            "TRAIL_STOP_HIT": "paper_trade_trail_stop_hit",
            "EOD_CLOSE": "paper_trade_eod_close",
        }.get(reason, "paper_trade_closed")
        logger.info(
            event,
            ticker=trade.ticker,
            current_price=round(current, 2),
            direction=direction,
            actual_profit_pct=profit_pct,
        )
