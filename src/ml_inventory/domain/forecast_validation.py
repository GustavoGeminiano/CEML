"""Diagnostic walk-forward comparison of demand forecasts."""

from __future__ import annotations

import math
from collections import Counter, defaultdict
from dataclasses import dataclass, replace
from datetime import date, timedelta
from typing import Callable, Iterable

from .enums import CanalLogistico, NivelSeguranca, StatusDisponibilidade
from .forecasting import (
    DailyDemandPoint,
    SkuForecastInput,
    discrete_poisson_quantile,
    forecast_catalog_demand,
    forecast_horizon_quantile,
)

_MIN_TRAINING_DAYS = 28


def _channel_units(point: DailyDemandPoint, channel: CanalLogistico) -> int:
    return max(0, point.demanda_casa if channel == CanalLogistico.CASA else point.demanda_full)


def _availability(point: DailyDemandPoint, channel: CanalLogistico) -> StatusDisponibilidade:
    return point.status_casa if channel == CanalLogistico.CASA else point.status_full


def _is_available(point: DailyDemandPoint, channel: CanalLogistico) -> bool:
    return _availability(point, channel) == StatusDisponibilidade.DISPONIVEL


def _channels(sku: SkuForecastInput) -> tuple[CanalLogistico, ...]:
    return (CanalLogistico.CASA, CanalLogistico.FULL) if sku.has_full_channel else (CanalLogistico.CASA,)


def _features(day: date, *, annual: bool) -> tuple[tuple[int, float], ...]:
    weekly = ((0, 1.0), (1 + day.weekday(), 1.0))
    if not annual:
        return weekly
    angle = math.tau * (day.timetuple().tm_yday - 1) / 365.2425
    return (*weekly, (7 + day.month, 1.0), (20, math.sin(angle)), (21, math.cos(angle)))


def _fit_poisson(points: list[tuple[date, int]], *, annual: bool) -> Callable[[date], float]:
    """Fit regularized calendar effects on available training days."""
    mean = sum(units for _, units in points) / len(points)
    if not mean:
        return lambda _: 0.0

    def predict(features: tuple[tuple[int, float], ...], coefficients: list[float]) -> float:
        log_rate = sum(coefficients[index] * value for index, value in features)
        return math.exp(max(-12.0, min(12.0, log_rate)))

    rows = [(_features(day, annual=annual), units) for day, units in points]
    coefficients = [math.log(mean)] + [0.0] * (21 if annual else 7)
    step = 0.15 / (1.0 + mean)
    for _ in range(400):
        gradient = [0.0] + [0.1 * coefficient for coefficient in coefficients[1:]]
        for features, units in rows:
            error = (predict(features, coefficients) - units) / len(rows)
            for index, value in features:
                gradient[index] += error * value
        updates = [step * partial for partial in gradient]
        coefficients = [value - update for value, update in zip(coefficients, updates)]
        if max(map(abs, updates)) < 1e-7:
            break

    return lambda day: predict(_features(day, annual=annual), coefficients)


def _annual_training_months(points: list[tuple[date, int]]) -> set[tuple[int, int]]:
    days = [day for day, _ in points]
    if (max(days) - min(days)).days < 365:
        return set()
    month_counts = Counter((day.year, day.month) for day in days)
    covered = {year_month for year_month, count in month_counts.items() if count >= 7}
    return covered if len({month for _, month in covered}) == 12 else set()


def _availability_coverage(
    skus: list[SkuForecastInput], period_days: int
) -> dict[str, dict[str, int]]:
    coverage: dict[str, Counter] = defaultdict(Counter)
    for sku in skus:
        for channel in _channels(sku):
            counts = coverage[channel.value]
            counts["products"] += 1
            counts["missing_days"] += period_days - len(sku.daily_points)
            for point in sku.daily_points:
                status = _availability(point, channel)
                counts[status.value] += 1
                if status != StatusDisponibilidade.DISPONIVEL:
                    counts["recorded_units_on_censored_days"] += _channel_units(point, channel)
    return {channel: dict(counts) for channel, counts in coverage.items()}


@dataclass
class _Metrics:
    windows: int = 0
    actual: int = 0
    absolute_error: float = 0.0
    signed_error: float = 0.0
    below_p80: int = 0
    below_p90: int = 0

    def add(self, actual: int, expected: float, p80: int, p90: int) -> None:
        self.windows += 1
        self.actual += actual
        self.absolute_error += abs(expected - actual)
        self.signed_error += expected - actual
        self.below_p80 += int(actual <= p80)
        self.below_p90 += int(actual <= p90)

    def as_dict(self) -> dict:
        return {
            "windows": self.windows,
            "actual": self.actual,
            "wmape": self.absolute_error / self.actual if self.actual else None,
            "bias": self.signed_error / self.actual if self.actual else None,
            "coverage_p80": self.below_p80 / self.windows,
            "coverage_p90": self.below_p90 / self.windows,
        }


def run_backtest(
    series: Iterable[SkuForecastInput],
    *,
    horizons: tuple[int, ...] = (7, 14, 21, 28),
    max_folds: int = 8,
) -> dict:
    """Compare both models on the same complete, available test windows."""
    horizons = tuple(dict.fromkeys(horizons))
    if not horizons or any(type(days) is not int or days < 1 for days in horizons):
        raise ValueError("Informe horizontes de pelo menos um dia.")
    if type(max_folds) is not int or max_folds < 1:
        raise ValueError("Informe pelo menos uma janela.")
    skus = list(series)
    if len({sku.produto_id for sku in skus}) != len(skus):
        raise ValueError("Há produtos duplicados na série.")
    observations = {}
    for sku in skus:
        lookup = {point.data: point for point in sku.daily_points}
        if len(lookup) != len(sku.daily_points):
            raise ValueError("Há datas duplicadas na série de um produto.")
        observations[sku.produto_id] = lookup

    all_dates = [day for lookup in observations.values() for day in lookup]
    report = {
        "diagnostic_only": True,
        "period_start": min(all_dates).isoformat() if all_dates else None,
        "period_end": max(all_dates).isoformat() if all_dates else None,
        "coverage_limit": (
            "Dias sem disponibilidade confirmada são excluídos da comparação. "
            "As métricas dependem da cobertura das vendas e dos vínculos confirmados no período."
        ),
        "turnover_groups": "Média diária disponível no treino: baixo < 1, médio < 5, alto ≥ 5.",
        "availability_coverage": {},
        "annual_seasonality": {
            "evaluated_windows": 0,
            "status": "insufficient_evidence",
            "rule": (
                "O treino precisa cobrir um intervalo de ao menos 365 dias e todos os 12 meses "
                "do calendário, com pelo menos 7 dias disponíveis em uma ocorrência de cada mês. "
                "Para cada mês da janela de teste, o mesmo mês do ano anterior precisa "
                "ter pelo menos 7 dias disponíveis no treino."
            ),
        },
        "fold_cutoffs": [],
        "results": [],
        "skipped": {},
    }
    if not all_dates:
        return report

    totals = defaultdict(_Metrics)
    skipped: dict[str, int] = defaultdict(int)
    first, last = min(all_dates), max(all_dates)
    report["availability_coverage"] = _availability_coverage(skus, (last - first).days + 1)
    stride = max(horizons)
    for fold in range(max_folds):
        first_window = max(1, min(stride, (last - first).days + 1 - _MIN_TRAINING_DAYS))
        offset = first_window + fold * stride
        if offset > (last - first).days:
            break
        cutoff = last - timedelta(days=offset)
        report["fold_cutoffs"].append(cutoff.isoformat())
        training = [
            replace(sku, daily_points=tuple(point for point in sku.daily_points if point.data <= cutoff))
            for sku in skus
        ]
        summaries, profile = forecast_catalog_demand(training, reference_date=cutoff)
        for sku in training:
            lookup = observations[sku.produto_id]
            for channel in _channels(sku):
                points = [
                    (point.data, _channel_units(point, channel))
                    for point in sku.daily_points if _is_available(point, channel)
                ]
                if len(points) < _MIN_TRAINING_DAYS:
                    skipped["insufficient_history"] += len(horizons)
                    continue
                rate = sum(units for _, units in points) / len(points)
                group = "baixo" if rate < 1 else "medio" if rate < 5 else "alto"
                annual_months = _annual_training_months(points)
                models = {}
                for horizon in horizons:
                    dates = [cutoff + timedelta(days=i) for i in range(1, horizon + 1)]
                    if any(day not in lookup for day in dates):
                        skipped["incomplete_window"] += 1
                        continue
                    if any(not _is_available(lookup[day], channel) for day in dates):
                        skipped["censored_window"] += 1
                        continue
                    annual = all((day.year - 1, day.month) in annual_months for day in dates)
                    if annual:
                        report["annual_seasonality"]["evaluated_windows"] += 1
                    if annual not in models:
                        models[annual] = _fit_poisson(points, annual=annual)
                    actual = sum(_channel_units(lookup[day], channel) for day in dates)
                    baseline_args = {
                        "channel": channel.value, "start_date": cutoff,
                        "horizon_days": horizon, "profile": profile,
                    }
                    summary = summaries[sku.produto_id]
                    p80, expected, _ = forecast_horizon_quantile(
                        summary, nivel_seguranca=NivelSeguranca.NORMAL, **baseline_args
                    )
                    p90, _, _ = forecast_horizon_quantile(
                        summary, nivel_seguranca=NivelSeguranca.CONSERVADOR, **baseline_args
                    )
                    challenger = sum(models[annual](day) for day in dates)
                    key = (channel.value, group, horizon, "annual" if annual else "weekly")
                    totals[(*key, "baseline")].add(actual, expected, p80, p90)
                    totals[(*key, "poisson")].add(
                        actual, challenger,
                        discrete_poisson_quantile(challenger, quantile=0.8),
                        discrete_poisson_quantile(challenger, quantile=0.9),
                    )

    report["results"] = [
        {"channel": channel, "turnover_group": group, "horizon": horizon, "calendar": calendar,
         "model": model, **values.as_dict()}
        for (channel, group, horizon, calendar, model), values in sorted(totals.items())
    ]
    report["skipped"] = dict(skipped)
    if report["annual_seasonality"]["evaluated_windows"]:
        report["annual_seasonality"]["status"] = "evaluated"
    return report
