"""Pure-Python censored demand forecasting and discrete quantile protection (Phase 6A)."""

from __future__ import annotations

import hashlib
import math
import random
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, timedelta
from statistics import NormalDist
from typing import Sequence

from ml_inventory.domain.enums import NivelSeguranca, StatusDisponibilidade
from ml_inventory.domain.normalization import normalize_code


@dataclass(frozen=True)
class DailyDemandPoint:
    """Single day of net demand and availability state for one physical SKU."""

    data: date
    demanda_casa: int
    demanda_full: int
    status_casa: StatusDisponibilidade
    status_full: StatusDisponibilidade
    demanda_pre_corte: int = 0

    @property
    def demanda_total(self) -> int:
        return max(0, self.demanda_casa) + max(0, self.demanda_full)


@dataclass(frozen=True)
class SkuForecastInput:
    """Historical demand + availability series and hierarchy attributes for one SKU."""

    produto_id: int
    codigo_interno: str
    nome: str
    modelo: str | None = None
    cor: str | None = None
    tamanho: str | None = None
    has_full_channel: bool = False
    daily_points: tuple[DailyDemandPoint, ...] = ()


@dataclass(frozen=True)
class CalendarProfile:
    """Multiplicative weekday and month-band demand profiles."""

    weekday_multipliers: tuple[float, ...]
    month_band_multipliers: dict[str, float]


@dataclass(frozen=True)
class ChannelShareResult:
    """Estimated Full vs Casa demand split from simultaneous-availability days."""

    share_full: float
    share_casa: float
    simultaneous_days: int
    base: str


@dataclass(frozen=True)
class SkuForecastSummary:
    """Forecast rates and diagnostics for one physical SKU."""

    produto_id: int
    codigo_interno: str
    taxa_diaria_bruta: float
    taxa_diaria_ajustada: float
    taxa_diaria_full: float
    taxa_diaria_casa: float
    dias_disponiveis_total: int
    dias_disponiveis_casa: int
    dias_disponiveis_full: int
    dias_disponiveis_simultaneos: int
    dias_ruptura_casa: int
    dias_ruptura_full: int
    dias_ruptura_full_ultimos_14: int
    share_full: float
    share_casa: float
    base_share: str
    base_previsao: str
    observacoes_disponiveis: tuple[float, ...]
    observacoes_full: tuple[float, ...]
    observacoes_casa: tuple[float, ...]
    perfil_medio_recente: float
    dispersao: float
    datas_observadas_total: tuple[date, ...]
    datas_observadas_full: tuple[date, ...]
    datas_observadas_casa: tuple[date, ...]


def month_band(d: date) -> str:
    """Classify a calendar day into Brazilian retail pay-cycle bands."""
    if d.day <= 10:
        return "INICIO"
    if d.day <= 20:
        return "MEIO"
    return "FIM"


def compute_censored_ewma(
    observations: Sequence[tuple[date, float, bool]],
    *,
    reference_date: date | None = None,
    half_life_days: float = 14.0,
) -> tuple[float, int]:
    """Compute calendar-decayed EWMA strictly over available (`available=True`) days."""
    avail = [(d, max(0.0, float(val))) for d, val, ok in observations if ok]
    if not avail:
        return 0.0, 0
    if half_life_days <= 0:
        return sum(v for _, v in avail) / len(avail), len(avail)

    ref = reference_date or max(d for d, _ in avail)
    weighted_sum = 0.0
    weight_total = 0.0
    for d, val in avail:
        age = max(0, (ref - d).days)
        w = 0.5 ** (age / half_life_days)
        weighted_sum += w * val
        weight_total += w

    if weight_total <= 0:
        return 0.0, len(avail)
    return weighted_sum / weight_total, len(avail)


def _norm_key(val: str | None) -> str:
    return normalize_code(val) or "_SEM_"


def _extract_sku_availability_windows(
    sku: SkuForecastInput,
) -> tuple[
    list[tuple[date, float, bool]],
    list[tuple[date, float, bool]],
    list[tuple[date, float, bool]],
    list[tuple[date, DailyDemandPoint]],
    str,
]:
    """Use confirmed availability for each active channel and for the network total."""
    points = sorted(sku.daily_points, key=lambda point: point.data)
    total_obs = []
    casa_obs = []
    full_obs = []
    simultaneous = []
    for point in points:
        casa_open = point.status_casa == StatusDisponibilidade.DISPONIVEL
        full_open = point.status_full == StatusDisponibilidade.DISPONIVEL
        casa_obs.append((point.data, float(point.demanda_casa), casa_open))
        full_obs.append((point.data, float(point.demanda_full), full_open))
        if casa_open and full_open:
            simultaneous.append((point.data, point))
        total_open = casa_open and (full_open or not sku.has_full_channel)
        total_obs.append((point.data, float(point.demanda_total), total_open))

    base = "DIAS_DISPONIVEIS" if any(ok for _, _, ok in total_obs) else "SEM_HISTORICO"
    return total_obs, casa_obs, full_obs, simultaneous, base


def _historical_sales_prior(sku: SkuForecastInput, reference_date: date) -> float:
    """Conservative sales rate over the span of recorded pre-opening sales."""
    sales = [
        (point.data, point.demanda_pre_corte)
        for point in sku.daily_points
        if point.data <= reference_date and point.demanda_pre_corte > 0
    ]
    if not sales:
        return 0.0
    span_days = (max(day for day, _ in sales) - min(day for day, _ in sales)).days + 1
    return sum(qty for _, qty in sales) / max(28, span_days)


def compute_calendar_profiles(
    skus: Sequence[SkuForecastInput],
    *,
    min_days_for_seasonality: int = 14,
) -> CalendarProfile:
    """Estimate normalized weekday and month-band demand multipliers across available days."""
    dow_ratios: list[list[float]] = [[] for _ in range(7)]
    band_ratios: dict[str, list[float]] = {"INICIO": [], "MEIO": [], "FIM": []}
    total_obs_count = 0

    for sku in skus:
        total_obs, _, _, _, base_kind = _extract_sku_availability_windows(sku)
        if base_kind == "SEM_HISTORICO":
            continue
        avail = [(d, val) for d, val, ok in total_obs if ok]
        if len(avail) < 7:
            continue
        mean_val = sum(val for _, val in avail) / len(avail)
        if mean_val <= 0:
            continue
        for d, val in avail:
            ratio = val / mean_val
            dow_ratios[d.weekday()].append(ratio)
            band_ratios[month_band(d)].append(ratio)
            total_obs_count += 1

    if total_obs_count < min_days_for_seasonality:
        return CalendarProfile(
            weekday_multipliers=(1.0,) * 7,
            month_band_multipliers={"INICIO": 1.0, "MEIO": 1.0, "FIM": 1.0},
        )

    raw_dow: list[float] = []
    for ratios in dow_ratios:
        n = len(ratios)
        if n == 0:
            raw_dow.append(1.0)
        else:
            avg = sum(ratios) / n
            shrunk = (n * avg + 28.0 * 1.0) / (n + 28.0)
            raw_dow.append(min(1.8, max(0.5, shrunk)))
    dow_mean = sum(raw_dow) / 7.0
    norm_dow = tuple(v / dow_mean for v in raw_dow)

    raw_band: dict[str, float] = {}
    for band in ("INICIO", "MEIO", "FIM"):
        ratios = band_ratios[band]
        n = len(ratios)
        if n == 0:
            raw_band[band] = 1.0
        else:
            avg = sum(ratios) / n
            shrunk = (n * avg + 30.0 * 1.0) / (n + 30.0)
            raw_band[band] = min(1.6, max(0.6, shrunk))
    band_mean = sum(raw_band.values()) / 3.0
    norm_band = {k: v / band_mean for k, v in raw_band.items()}

    return CalendarProfile(
        weekday_multipliers=norm_dow,
        month_band_multipliers=norm_band,
    )


def compute_channel_share(
    sku: SkuForecastInput,
    *,
    simultaneous_points: Sequence[tuple[date, DailyDemandPoint]],
    group_simultaneous_totals: tuple[float, float] = (0.0, 0.0),
    global_simultaneous_totals: tuple[float, float] = (0.0, 0.0),
    ewma_casa: float = 0.0,
    ewma_full: float = 0.0,
    reference_date: date | None = None,
    half_life_days: float = 14.0,
) -> ChannelShareResult:
    """Compute Full/Casa split primarily on days when both channels had stock."""
    if not sku.has_full_channel:
        return ChannelShareResult(0.0, 1.0, 0, "CASA")

    if simultaneous_points:
        ref = reference_date or max(d for d, _ in simultaneous_points)
        sum_full = 0.0
        sum_casa = 0.0
        for d, pt in simultaneous_points:
            age = max(0, (ref - d).days)
            w = 0.5 ** (age / half_life_days) if half_life_days > 0 else 1.0
            sum_full += w * max(0, pt.demanda_full)
            sum_casa += w * max(0, pt.demanda_casa)
        if sum_full + sum_casa > 0:
            sf = sum_full / (sum_full + sum_casa)
            return ChannelShareResult(
                share_full=sf,
                share_casa=1.0 - sf,
                simultaneous_days=len(simultaneous_points),
                base="SIMULTANEA_SKU",
            )

    grp_full, grp_casa = group_simultaneous_totals
    if grp_full + grp_casa > 0:
        sf = grp_full / (grp_full + grp_casa)
        return ChannelShareResult(
            share_full=sf,
            share_casa=1.0 - sf,
            simultaneous_days=len(simultaneous_points),
            base="SIMULTANEA_GRUPO",
        )

    glb_full, glb_casa = global_simultaneous_totals
    if glb_full + glb_casa > 0 and sku.has_full_channel:
        sf = glb_full / (glb_full + glb_casa)
        return ChannelShareResult(
            share_full=sf,
            share_casa=1.0 - sf,
            simultaneous_days=len(simultaneous_points),
            base="SIMULTANEA_GRUPO",
        )

    # Disjoint availability or pre-cutoff fallback (non-rupture days)
    non_rupt_full = 0.0
    non_rupt_casa = 0.0
    for pt in sku.daily_points:
        if (
            pt.status_casa != StatusDisponibilidade.RUPTURA_CONFIRMADA
            and pt.status_full != StatusDisponibilidade.RUPTURA_CONFIRMADA
        ):
            non_rupt_full += max(0, pt.demanda_full)
            non_rupt_casa += max(0, pt.demanda_casa)
    if non_rupt_full + non_rupt_casa > 0:
        sf = non_rupt_full / (non_rupt_full + non_rupt_casa)
        return ChannelShareResult(
            share_full=sf,
            share_casa=1.0 - sf,
            simultaneous_days=len(simultaneous_points),
            base="HISTORICO_NAO_RUPTURA",
        )

    if ewma_full + ewma_casa > 0:
        sf = ewma_full / (ewma_full + ewma_casa)
        return ChannelShareResult(
            share_full=sf,
            share_casa=1.0 - sf,
            simultaneous_days=len(simultaneous_points),
            base="HISTORICO_NAO_RUPTURA",
        )

    return ChannelShareResult(
        share_full=0.5,
        share_casa=0.5,
        simultaneous_days=0,
        base="PADRAO_NEUTRO",
    )


def bootstrap_discrete_quantile(
    daily_observations: Sequence[float],
    expected_daily_rates: Sequence[float],
    *,
    quantile: float,
    seed_key: str,
    block_size: int = 7,
    num_replicates: int = 1000,
    observation_dates: Sequence[date] | None = None,
) -> int:
    """Deterministic 7-day block bootstrap returning a discrete non-negative integer quantile."""
    horizon = len(expected_daily_rates)
    if horizon <= 0:
        return 0
    obs = [max(0.0, float(v)) for v in daily_observations]
    obs_mean = sum(obs) / len(obs) if obs else 0.0
    if len(obs) < block_size or obs_mean <= 0:
        return discrete_poisson_quantile(sum(expected_daily_rates), quantile=quantile)

    ratios = [v / obs_mean for v in obs]
    blocks = [
        ratios[i : i + block_size]
        for i in range(len(ratios) - block_size + 1)
        if observation_dates is None
        or (observation_dates[i + block_size - 1] - observation_dates[i]).days == block_size - 1
    ]
    if not blocks:
        return discrete_poisson_quantile(sum(expected_daily_rates), quantile=quantile)

    seed_bytes = hashlib.sha256(seed_key.encode("utf-8")).digest()[:8]
    rng = random.Random(int.from_bytes(seed_bytes, "big"))

    weighted_blocks = []
    for offset in range(0, horizon, block_size):
        rates = [max(0.0, rate) for rate in expected_daily_rates[offset:offset + block_size]]
        weighted_blocks.append([
            sum(rate * multiplier for rate, multiplier in zip(rates, block))
            for block in blocks
        ])
    totals = [
        sum(values[rng.randrange(len(values))] for values in weighted_blocks)
        for _ in range(num_replicates)
    ]
    totals.sort()
    idx = min(num_replicates - 1, max(0, math.ceil(quantile * num_replicates) - 1))
    return max(0, math.ceil(totals[idx] - 1e-9))


def discrete_poisson_quantile(
    mean_total: float,
    *,
    quantile: float,
    dispersion: float = 1.0,
) -> int:
    """Exact discrete Poisson (or Negative Binomial when overdispersed) quantile in pure Python."""
    mu = max(0.0, float(mean_total))
    if mu <= 0.0:
        return 0
    q = min(0.9999, max(0.0, float(quantile)))
    if q == 0:
        return 0

    # Negative Binomial when variance/mean > 1.05
    if dispersion > 1.05:
        r = mu / (dispersion - 1.0)
        p = r / (r + mu)
        if 0.0 < p < 1.0 and r > 0.0:
            pmf = p ** r
            if pmf < 1e-300:
                return max(0, round(mu + NormalDist().inv_cdf(q) * math.sqrt(mu * dispersion)))
            cdf = pmf
            k = 0
            max_k = max(50, int(mu + 15.0 * math.sqrt(mu * dispersion) + 20))
            while cdf < q and k < max_k:
                pmf = pmf * ((k + r) / (k + 1)) * (1.0 - p)
                cdf += pmf
                k += 1
            return k

    # Poisson exact recurrence
    if mu > 700.0:
        # Normal-continuity fallback only for extreme Poisson mean (> 700) to avoid exp(-mu) underflow
        return max(0, round(mu + NormalDist().inv_cdf(q) * math.sqrt(mu)))

    pmf = math.exp(-mu)
    cdf = pmf
    k = 0
    max_k = max(50, int(mu + 12.0 * math.sqrt(mu) + 20))
    while cdf < q and k < max_k:
        pmf = pmf * (mu / (k + 1))
        cdf += pmf
        k += 1
    return k


def forecast_catalog_demand(
    skus: Sequence[SkuForecastInput],
    *,
    reference_date: date,
    half_life_days: float = 14.0,
    shrinkage_k: float = 14.0,
) -> tuple[dict[int, SkuForecastSummary], CalendarProfile]:
    """Compute censored EWMA, hierarchical (modelo,cor) x size shrinkage, and shares for all SKUs."""
    if not skus:
        return {}, CalendarProfile(
            weekday_multipliers=(1.0,) * 7,
            month_band_multipliers={"INICIO": 1.0, "MEIO": 1.0, "FIM": 1.0},
        )

    profile = compute_calendar_profiles(skus)
    extracted: dict[
        int,
        tuple[
            list[tuple[date, float, bool]],
            list[tuple[date, float, bool]],
            list[tuple[date, float, bool]],
            list[tuple[date, DailyDemandPoint]],
            str,
        ],
    ] = {}

    raw_rates: dict[int, float] = {}
    avail_counts: dict[int, int] = {}
    casa_rates: dict[int, tuple[float, int]] = {}
    full_rates: dict[int, tuple[float, int]] = {}

    # Track simultaneous totals per (modelo, cor) and globally
    group_sim_totals: dict[tuple[str, str], list[float]] = defaultdict(lambda: [0.0, 0.0])
    global_sim_totals = [0.0, 0.0]

    for sku in skus:
        total_obs, casa_obs, full_obs, sim_pts, base_kind = _extract_sku_availability_windows(sku)
        extracted[sku.produto_id] = (total_obs, casa_obs, full_obs, sim_pts, base_kind)

        rate_tot, n_tot = compute_censored_ewma(
            total_obs, reference_date=reference_date, half_life_days=half_life_days
        )
        rate_c, n_c = compute_censored_ewma(
            casa_obs, reference_date=reference_date, half_life_days=half_life_days
        )
        rate_f, n_f = compute_censored_ewma(
            full_obs, reference_date=reference_date, half_life_days=half_life_days
        )

        if n_tot == 0 and (n_c or n_f):
            # The channels can have evidence on different dates.
            rate_tot = rate_c + rate_f
            n_tot = max(n_c, n_f)
            extracted[sku.produto_id] = (total_obs, casa_obs, full_obs, sim_pts, "DIAS_DISPONIVEIS")

        raw_rates[sku.produto_id] = rate_tot
        avail_counts[sku.produto_id] = n_tot
        casa_rates[sku.produto_id] = (rate_c, n_c)
        full_rates[sku.produto_id] = (rate_f, n_f)

        mc_key = (_norm_key(sku.modelo), _norm_key(sku.cor))
        for _d, pt in sim_pts:
            group_sim_totals[mc_key][0] += max(0, pt.demanda_full)
            group_sim_totals[mc_key][1] += max(0, pt.demanda_casa)
            global_sim_totals[0] += max(0, pt.demanda_full)
            global_sim_totals[1] += max(0, pt.demanda_casa)

    # Size curve from SKUs with available observations
    size_weighted: dict[str, list[float]] = defaultdict(lambda: [0.0, 0.0])
    for sku in skus:
        sz = normalize_code(sku.tamanho)
        n = avail_counts[sku.produto_id]
        if sz and n > 0:
            size_weighted[sz][0] += raw_rates[sku.produto_id] * n
            size_weighted[sz][1] += n

    size_avgs = {
        sz: vals[0] / vals[1] for sz, vals in size_weighted.items() if vals[1] > 0
    }
    positive_size_avgs = [v for v in size_avgs.values() if v > 0]
    mean_size_avg = (
        sum(positive_size_avgs) / len(positive_size_avgs) if positive_size_avgs else 0.0
    )
    size_curve: dict[str, float] = {}
    if mean_size_avg > 0:
        for sz, avg in size_avgs.items():
            ratio = avg / mean_size_avg if avg > 0 else 1.0
            size_curve[sz] = min(4.0, max(0.25, ratio))

    def _size_factor(tamanho: str | None) -> float:
        sz = normalize_code(tamanho)
        return size_curve.get(sz, 1.0) if sz else 1.0

    # Hierarchical deseasonalized group means: (modelo, cor) -> modelo -> global
    mc_agg: dict[tuple[str, str], list[float]] = defaultdict(lambda: [0.0, 0.0])
    mod_agg: dict[str, list[float]] = defaultdict(lambda: [0.0, 0.0])
    glob_agg = [0.0, 0.0]

    for sku in skus:
        n = avail_counts[sku.produto_id]
        if n <= 0:
            continue
        sf = _size_factor(sku.tamanho)
        deseasoned = raw_rates[sku.produto_id] / sf
        mc_key = (_norm_key(sku.modelo), _norm_key(sku.cor))
        m_key = _norm_key(sku.modelo)
        mc_agg[mc_key][0] += deseasoned * n
        mc_agg[mc_key][1] += n
        mod_agg[m_key][0] += deseasoned * n
        mod_agg[m_key][1] += n
        glob_agg[0] += deseasoned * n
        glob_agg[1] += n

    summaries: dict[int, SkuForecastSummary] = {}
    for sku in skus:
        pid = sku.produto_id
        total_obs, casa_obs, full_obs, sim_pts, base_kind = extracted[pid]
        raw_r = raw_rates[pid]
        n_avail = avail_counts[pid]

        mc_key = (_norm_key(sku.modelo), _norm_key(sku.cor))
        m_key = _norm_key(sku.modelo)

        size_factor = _size_factor(sku.tamanho)
        own_weighted_rate = raw_r * n_avail / size_factor
        mu_base = None
        for group_total, group_count in (mc_agg[mc_key], mod_agg[m_key], glob_agg):
            peer_count = group_count - n_avail
            if peer_count > 0:
                mu_base = max(0.0, (group_total - own_weighted_rate) / peer_count)
                break

        old_rate = _historical_sales_prior(sku, reference_date)
        prior_r = mu_base * size_factor if mu_base is not None else raw_r
        if n_avail < 14 and old_rate > 0:
            prior_r = (prior_r + old_rate) / 2 if mu_base is not None else old_rate
            base_kind = "HISTORICO_PRE_CORTE"
        if n_avail == 0:
            adj_r = prior_r
            final_base = (
                "HISTORICO_PRE_CORTE" if old_rate > 0
                else "HIERARQUICO" if prior_r > 0 else "SEM_HISTORICO"
            )
        else:
            w_sku = n_avail / (n_avail + shrinkage_k)
            adj_r = w_sku * raw_r + (1.0 - w_sku) * prior_r
            final_base = base_kind

        rate_c, n_c = casa_rates[pid]
        rate_f, n_f = full_rates[pid]
        share_res = compute_channel_share(
            sku,
            simultaneous_points=sim_pts,
            group_simultaneous_totals=(group_sim_totals[mc_key][0], group_sim_totals[mc_key][1]),
            global_simultaneous_totals=(global_sim_totals[0], global_sim_totals[1]),
            ewma_casa=rate_c,
            ewma_full=rate_f,
            reference_date=reference_date,
            half_life_days=half_life_days,
        )

        avail_vals = tuple(val for _, val, ok in total_obs if ok)
        avail_dates = [d for d, _, ok in total_obs if ok]
        if avail_dates:
            mults = [
                profile.weekday_multipliers[d.weekday()]
                * profile.month_band_multipliers[month_band(d)]
                for d in avail_dates
            ]
            perfil_medio = sum(mults) / len(mults)
        else:
            perfil_medio = 1.0

        # Empirical dispersion (variance / mean) over available observations
        dispersion = 1.0
        if len(avail_vals) >= 2:
            m_obs = sum(avail_vals) / len(avail_vals)
            if m_obs > 0:
                var_obs = sum((x - m_obs) ** 2 for x in avail_vals) / (len(avail_vals) - 1)
                dispersion = max(1.0, min(5.0, var_obs / m_obs))

        rupt_casa = sum(
            1
            for pt in sku.daily_points
            if pt.status_casa == StatusDisponibilidade.RUPTURA_CONFIRMADA
        )
        rupt_full = sum(
            1
            for pt in sku.daily_points
            if pt.status_full == StatusDisponibilidade.RUPTURA_CONFIRMADA
        )

        summaries[pid] = SkuForecastSummary(
            produto_id=pid,
            codigo_interno=sku.codigo_interno,
            taxa_diaria_bruta=raw_r,
            taxa_diaria_ajustada=adj_r,
            taxa_diaria_full=adj_r * share_res.share_full,
            taxa_diaria_casa=adj_r * share_res.share_casa,
            dias_disponiveis_total=n_avail,
            dias_disponiveis_casa=n_c,
            dias_disponiveis_full=n_f,
            dias_disponiveis_simultaneos=share_res.simultaneous_days,
            dias_ruptura_casa=rupt_casa,
            dias_ruptura_full=rupt_full,
            dias_ruptura_full_ultimos_14=sum(
                pt.status_full == StatusDisponibilidade.RUPTURA_CONFIRMADA
                and 0 <= (reference_date - pt.data).days < 14
                for pt in sku.daily_points
            ),
            share_full=share_res.share_full,
            share_casa=share_res.share_casa,
            base_share=share_res.base,
            base_previsao=final_base,
            observacoes_disponiveis=avail_vals,
            observacoes_full=tuple(val for _, val, ok in full_obs if ok),
            observacoes_casa=tuple(val for _, val, ok in casa_obs if ok),
            perfil_medio_recente=max(0.25, perfil_medio),
            dispersao=dispersion,
            datas_observadas_total=tuple(avail_dates),
            datas_observadas_full=tuple(d for d, _, ok in full_obs if ok),
            datas_observadas_casa=tuple(d for d, _, ok in casa_obs if ok),
        )

    return summaries, profile


def build_horizon_daily_rates(
    base_daily_rate: float,
    *,
    start_date: date,
    horizon_days: int,
    profile: CalendarProfile,
    perfil_medio_recente: float = 1.0,
) -> list[float]:
    """Project day-by-day expected demand rates over `[start_date + 1 .. start_date + horizon_days]`."""
    if horizon_days <= 0 or base_daily_rate <= 0:
        return [0.0] * max(0, horizon_days)
    denom = max(0.25, perfil_medio_recente)
    rates: list[float] = []
    for offset in range(1, horizon_days + 1):
        d = start_date + timedelta(days=offset)
        mult = (
            profile.weekday_multipliers[d.weekday()]
            * profile.month_band_multipliers[month_band(d)]
        )
        rates.append(max(0.0, base_daily_rate * (mult / denom)))
    return rates


def forecast_horizon_quantile(
    summary: SkuForecastSummary,
    *,
    channel: str,  # "TOTAL" | "FULL" | "CASA"
    start_date: date,
    horizon_days: int,
    nivel_seguranca: NivelSeguranca,
    profile: CalendarProfile,
    block_size: int = 7,
    num_replicates: int = 1000,
) -> tuple[int, float, str]:
    """Compute discrete protection quantile (`P80`/`P90`) and expected sum for a horizon."""
    if horizon_days <= 0:
        return 0, 0.0, "QUANTIL_DISCRETO"

    if channel == "FULL":
        rate = summary.taxa_diaria_full
        obs = summary.observacoes_full
        dates = summary.datas_observadas_full
    elif channel == "CASA":
        rate = summary.taxa_diaria_casa
        obs = summary.observacoes_casa
        dates = summary.datas_observadas_casa
    else:
        rate = summary.taxa_diaria_ajustada
        obs = summary.observacoes_disponiveis
        dates = summary.datas_observadas_total

    daily_rates = build_horizon_daily_rates(
        rate,
        start_date=start_date,
        horizon_days=horizon_days,
        profile=profile,
        perfil_medio_recente=summary.perfil_medio_recente,
    )
    expected_sum = sum(daily_rates)
    if expected_sum <= 0:
        return 0, 0.0, "QUANTIL_DISCRETO"

    q = 0.80 if nivel_seguranca == NivelSeguranca.NORMAL else 0.90
    obs_mean = sum(obs) / len(obs) if obs else 0.0
    has_consecutive_block = any(
        (dates[i + block_size - 1] - dates[i]).days == block_size - 1
        for i in range(len(dates) - block_size + 1)
    )
    if has_consecutive_block and obs_mean > 0:
        seed_key = (
            f"{summary.produto_id}|{channel}|{start_date.isoformat()}|"
            f"{horizon_days}"
        )
        qty = bootstrap_discrete_quantile(
            obs,
            daily_rates,
            quantile=q,
            seed_key=seed_key,
            block_size=block_size,
            num_replicates=num_replicates,
            observation_dates=dates,
        )
        return qty, expected_sum, "BOOTSTRAP_BLOCOS_7"

    qty = discrete_poisson_quantile(
        expected_sum,
        quantile=q,
        dispersion=summary.dispersao,
    )
    return qty, expected_sum, "QUANTIL_DISCRETO"
