"""The text the preview and quote-audit commands print."""

from collections import Counter
from collections.abc import Sequence

from evbot.adapters.alpaca_market_data import occ_symbol
from evbot.app.quote_audit import (
    AuditReport,
    ContractAudit,
    SignalAudit,
    summarize,
)
from evbot.app.scanner import MARKET_DATA, QUOTE_FRESHNESS, ScanUniverse
from evbot.domain.events import EarningsEvent, ReportTiming
from evbot.domain.market_time import NEW_YORK
from evbot.domain.scans import ScanRecord
from evbot.domain.signals import FilterResult, ReasonCode, Signal, Verdict

REPORT_TIMINGS = (ReportTiming.BMO, ReportTiming.AMC, ReportTiming.UNKNOWN)


def format_audit(report: AuditReport) -> str:
    lines = [
        f"Quote audit {report.day}: trades {report.start.astimezone(NEW_YORK):%H:%M} to "
        f"{report.end.astimezone(NEW_YORK):%H:%M} New York, {len(report.signals)} calendars",
    ]
    if not report.signals:
        lines.append("No RECOMMENDED signal with a spread that day (or none for --symbols).")
    for audited in report.signals:
        for contract in (audited.front, audited.back):
            lines += ["", *_contract_lines(contract)]
        lines += ["", *_calendar_lines(audited)]
    lines += ["", *_width_table(report.signals)]
    return "\n".join(lines)


def _contract_lines(audited: ContractAudit) -> list[str]:
    lines = [f"=== {audited.name}  {occ_symbol(audited.contract)}"]
    for recorded in audited.recorded:
        q = recorded.prices
        width = q.ask - q.bid
        share = f" ({width / q.mid:.1%})" if q.mid else ""
        lines.append(
            f"  recorded {recorded.scan:<19} ({recorded.verdict.value:<11}) bid {q.bid:.2f} "
            f"ask {q.ask:.2f} mid {q.mid:.3f} width {width:.2f}{share}"
        )
    if audited.trades is None:
        return [*lines, f"  trades unavailable: {audited.error}"]
    if not audited.trades:
        return [*lines, "  no trades in the window"]
    for trade in audited.trades:
        moment = trade.traded_at.astimezone(NEW_YORK)
        lines.append(f"  trade {moment:%H:%M:%S}  {trade.price:.2f} x{trade.size}")
    summary = summarize(audited.trades)
    lines.append(
        f"  summary: {summary.count} trades, {summary.contracts} contracts, "
        f"min {summary.low:.2f} max {summary.high:.2f} median {summary.median:.2f}"
    )
    for recorded in audited.recorded:
        lines.append(
            f"    vs {recorded.scan:<19} median - mid {summary.median - recorded.prices.mid:+.3f}; "
            f"inside bid/ask {summary.inside(recorded.prices)}, "
            f"outside {summary.outside(recorded.prices)}"
        )
    return lines


def _calendar_lines(audited: SignalAudit) -> list[str]:
    recorded = ", ".join(f"{scan} {debit:.2f}" for scan, debit in audited.recorded_debits)
    lines = [f"--- {audited.symbol} calendar: recorded debit_mid {recorded or '-'}"]
    if not audited.prints:
        return [*lines, "  no calendar prints (front and back in the same second and size)"]
    for printed in audited.prints:
        versus = ", ".join(
            f"recorded {debit:.2f} ({printed.debit - debit:+.2f})"
            for _, debit in audited.recorded_debits
        )
        lines.append(
            f"  calendar print {printed.traded_at.astimezone(NEW_YORK):%H:%M:%S} x{printed.size}: "
            f"debit {printed.debit:.2f} (front {printed.front_price:.2f}, "
            f"back {printed.back_price:.2f}); {versus or 'nothing recorded'}"
        )
    return lines


def _width_table(signals: Sequence[SignalAudit]) -> list[str]:
    lines = [
        f"{'CONTRACT':<12}{'OCC SYMBOL':<22}{'RECORDED WIDTH':>16}{'TRADE RANGE':>20}{'TRADES':>8}"
    ]
    for audited in signals:
        for contract in (audited.front, audited.back):
            widths = [r.prices.ask - r.prices.bid for r in contract.recorded]
            recorded = (
                "-"
                if not widths
                else f"{min(widths):.2f}"
                if min(widths) == max(widths)
                else f"{min(widths):.2f}-{max(widths):.2f}"
            )
            if not contract.trades:
                observed, count = ("n/a" if contract.trades is None else "-"), 0
            else:
                s = summarize(contract.trades)
                observed, count = f"{s.high - s.low:.2f} ({s.low:.2f}-{s.high:.2f})", s.count
            lines.append(
                f"{contract.name:<12}{occ_symbol(contract.contract):<22}"
                f"{recorded:>16}{observed:>20}{count:>8}"
            )
    return lines


def format_universe(universe: ScanUniverse) -> str:
    return "\n".join(
        [
            f"{universe.today} (today): {_timing_counts(universe.today_events)}",
            f"{universe.next_session} (next session): "
            f"{_timing_counts(universe.next_session_events)}",
            f"Selected: {len(universe.selected)} (AMC today + BMO and UNKNOWN next session)",
        ]
    )


def _timing_counts(events: Sequence[EarningsEvent]) -> str:
    counts = Counter(event.timing for event in events)
    return ", ".join(f"{timing.name} {counts[timing]}" for timing in REPORT_TIMINGS)


def format_report(scan: ScanRecord) -> str:
    if not scan.signals:
        return "No earnings reports selected."
    header = (
        f"{'SYMBOL':<8}{'TIMING':<9}{'VERDICT':<13}{'AVG VOL':>13}{'IV/RV':>8}"
        f"{'SLOPE':>11}{'STALE':>7}  NOTE"
    )
    return "\n".join([header, *map(_row, scan.signals)])


def _row(signal: Signal) -> str:
    symbol, timing = signal.event.symbol, signal.event.timing.value
    metrics = signal.metrics
    volume = f"{metrics.avg_volume_30d:,.0f}" if metrics else "-"
    ratio = f"{metrics.iv30_rv30:.2f}" if metrics else "-"
    slope = f"{metrics.term_slope:.5f}" if metrics else "-"
    freshness = next((r for r in signal.filters if r.name == QUOTE_FRESHNESS), None)
    dropped = dict(freshness.numbers).get("stale_quotes_dropped") if freshness else None
    stale = "-" if dropped is None else f"{dropped:.0f}"
    note = ", ".join(_reason_text(r, metrics is None) for r in signal.failed())
    return (
        f"{symbol:<8}{timing:<9}{signal.verdict.value:<13}{volume:>13}{ratio:>8}"
        f"{slope:>11}{stale:>7}  {note}"
    )


# Display only: the records keep the codes.
REASON_TEXT = {
    ReasonCode.NO_FRONT_EXPIRY: "no expiry holds the report",
    ReasonCode.NO_MONTHLY_BACK: "no standard monthly far enough after the front",
    ReasonCode.MONTHLY_NOT_LISTED: "the monthly back is not in the chain",
    ReasonCode.NO_COMMON_STRIKE: "no strike in both expiries",
    ReasonCode.LOCKED_CONTRACT_UNQUOTED: "a locked contract has no fresh quote",
    ReasonCode.REPORT_TIMING_UNKNOWN: "report timing not supplied",
    ReasonCode.NO_CONTRACTS_NEAR_SPOT: "no contracts within strike range",
    ReasonCode.NO_CONTRACTS_LISTED: "no option contracts available",
    ReasonCode.NO_FRESH_QUOTES: "no fresh option quotes",
    ReasonCode.MARKET_DATA_ERROR: "market data error",
    ReasonCode.UNRELIABLE_QUOTES: "front quotes too wide for IV",
    ReasonCode.METRICS_ERROR: "metrics could not be computed",
}


def _reason_text(result: FilterResult, without_metrics: bool) -> str:
    """A failed check for the table: its detail when there is one (it is more precise),
    else its code as short text, else its name."""
    if without_metrics and result.detail:
        return result.detail
    if result.code is not None:
        return REASON_TEXT[result.code]
    return result.detail if without_metrics else result.name


def format_summary(scan: ScanRecord, alpaca_requests: int, earnings_requests: int) -> str:
    verdicts = Counter(signal.verdict for signal in scan.signals)
    failures = sum(any(r.name == MARKET_DATA for r in signal.failed()) for signal in scan.signals)
    seconds = (scan.finished_at - scan.started_at).total_seconds()
    on_time = {True: "yes", False: "NO", None: "n/a"}[scan.finished_before_entry]
    return (
        f"{scan.kind.value} scan of {scan.started_at:%Y-%m-%d %H:%M %Z} done in {seconds:.1f}s: "
        f"{len(scan.signals)} signals ({verdicts[Verdict.RECOMMENDED]} recommended, "
        f"{verdicts[Verdict.CONSIDER]} consider, {verdicts[Verdict.AVOID]} avoid, "
        f"of which {failures} data failures); "
        f"{alpaca_requests + earnings_requests} requests (alpaca {alpaca_requests}, "
        f"earnings {earnings_requests}); finished before entry: {on_time}"
        f"{_rate_text(scan)}"
    )


def _rate_text(scan: ScanRecord) -> str:
    if scan.risk_free_rate is None:
        return ""
    return f"; rate {scan.risk_free_rate:.2%} ({scan.rate_source})"


def format_audit_summary(name: str, report: AuditReport) -> str:
    contracts = [c for audited in report.signals for c in (audited.front, audited.back)]
    traded = sum(bool(c.trades) for c in contracts)
    failed = sum(c.trades is None for c in contracts)
    prints = sum(len(audited.prints) for audited in report.signals)
    return (
        f"quote audit {report.day} {name} {report.start.astimezone(NEW_YORK):%H:%M}-"
        f"{report.end.astimezone(NEW_YORK):%H:%M}: {len(report.signals)} calendars, "
        f"{traded} of {len(contracts)} contracts traded ({failed} unreadable), "
        f"{prints} calendar prints saved"
    )
