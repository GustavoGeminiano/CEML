"""Pure-Python censored demand forecasting and discrete quantile protection (Phase 6A)."""

from __future__ import annotations

import hashlib
import math
import random
import re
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
    dias_sem_venda_pre_corte: int | None = None


def month_band(d: date) -> str:
    """Classify a calendar day into Brazilian retail pay-cycle bands."""
    if d.day <= 10:
        return "INICIO"
    if d.day <= 20:
        return "MEIO"
    return "FIM"


def _compute_censored_ewma_with_eff(
    observations: Sequence[tuple[date, float, bool]],
    *,
    reference_date: date | None = None,
    half_life_days: float = 14.0,
) -> tuple[float, int, float]:
    """Compute calendar-decayed EWMA and effective sample weight strictly over available days."""
    avail = [(d, max(0.0, float(val))) for d, val, ok in observations if ok]
    if not avail:
        return 0.0, 0, 0.0
    if half_life_days <= 0:
        return sum(v for _, v in avail) / len(avail), len(avail), float(len(avail))

    ref = reference_date or max(d for d, _ in avail)
    weighted_sum = 0.0
    weight_total = 0.0
    for d, val in avail:
        age = max(0, (ref - d).days)
        w = 0.5 ** (age / half_life_days)
        weighted_sum += w * val
        weight_total += w

    if weight_total <= 0:
        return 0.0, len(avail), 0.0
    return weighted_sum / weight_total, len(avail), weight_total


def compute_censored_ewma(
    observations: Sequence[tuple[date, float, bool]],
    *,
    reference_date: date | None = None,
    half_life_days: float = 14.0,
) -> tuple[float, int]:
    """Compute calendar-decayed EWMA strictly over available (`available=True`) days."""
    rate, count, _ = _compute_censored_ewma_with_eff(
        observations,
        reference_date=reference_date,
        half_life_days=half_life_days,
    )
    return rate, count


def _norm_key(val: str | None) -> str:
    return normalize_code(val) or "_SEM_"


_SIZE_TOKEN_RE = re.compile(r"\b(XGG|XG|GG|PP|P|M|G)\b")


def _infer_hierarchy_attrs(sku: SkuForecastInput) -> tuple[str | None, str | None, str | None]:
    """Use stored `(modelo, cor, tamanho)` with safe size extraction fallback from name."""
    modelo = sku.modelo
    cor = sku.cor
    tamanho = sku.tamanho
    if not normalize_code(tamanho) and sku.nome:
        matches = _SIZE_TOKEN_RE.findall(normalize_code(sku.nome))
        if matches:
            tamanho = matches[-1]
    return modelo, cor, tamanho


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


def _historical_sales_prior(
    sku: SkuForecastInput,
    pre_cutoff_end: date,
) -> tuple[float, int | None, bool]:
    """Recency-weighted pre-opening sales rate anchored at `pre_cutoff_end`, with 90d dormancy guard."""
    sales_pts = [
        pt
        for pt in sku.daily_points
        if pt.data <= pre_cutoff_end and pt.demanda_pre_corte > 0
    ]
    if not sales_pts:
        return 0.0, None, False

    first_sale = min(pt.data for pt in sales_pts)
    last_sale = max(pt.data for pt in sales_pts)
    days_since_last = max(0, (pre_cutoff_end - last_sale).days)
    if days_since_last >= 90:
        return 0.0, days_since_last, True

    gamma = (90 - days_since_last) / 30.0 if days_since_last >= 60 else 1.0
    d_start = max(first_sale, pre_cutoff_end - timedelta(days=364))

    pre_tot_by_day: dict[date, float] = defaultdict(float)
    pre_casa_by_day: dict[date, float] = defaultdict(float)
    pre_full_by_day: dict[date, float] = defaultdict(float)
    for pt in sales_pts:
        if pt.data < d_start:
            continue
        qty = float(pt.demanda_pre_corte)
        pre_tot_by_day[pt.data] += qty
        dc = float(max(0, pt.demanda_casa))
        df = float(max(0, pt.demanda_full))
        chan_tot = dc + df
        if chan_tot > 0:
            pre_casa_by_day[pt.data] += qty * (dc / chan_tot)
            pre_full_by_day[pt.data] += qty * (df / chan_tot)
        else:
            pre_casa_by_day[pt.data] += qty

    half_life_pre = 45.0
    num_tot = num_casa = num_full = den = 0.0
    sum_tot = sum_casa = sum_full = 0.0
    span_count = (pre_cutoff_end - d_start).days + 1
    for offset in range(span_count):
        day = d_start + timedelta(days=offset)
        age = (pre_cutoff_end - day).days
        w = 0.5 ** (age / half_life_pre)
        q_tot = pre_tot_by_day.get(day, 0.0)
        q_c = pre_casa_by_day.get(day, 0.0)
        q_f = pre_full_by_day.get(day, 0.0)
        den += w
        num_tot += w * q_tot
        num_casa += w * q_c
        num_full += w * q_f
        sum_tot += q_tot
        sum_casa += q_c
        sum_full += q_f

    min_den = sum(0.5 ** (j / half_life_pre) for j in range(28))
    eff_den = max(den, min_den)
    ewma_tot = gamma * (num_tot / eff_den)
    ewma_casa = num_casa / eff_den
    ewma_full = num_full / eff_den

    long_den = float(max(28, span_count))
    avg_tot = sum_tot / long_den
    avg_casa = sum_casa / long_den
    avg_full = sum_full / long_den

    # Unilateral stockout protection (e.g. Casa steady while Full dropped near pre-cutoff end)
    if sku.has_full_channel and span_count >= 60 and avg_casa > 0 and avg_full > 0:
        total_ch = avg_casa + avg_full
        share_casa_avg = avg_casa / total_ch
        share_full_avg = avg_full / total_ch
        if ewma_casa >= 0.80 * avg_casa and ewma_full < 0.35 * avg_full:
            reconstructed = min(avg_tot, ewma_casa / max(0.25, share_casa_avg))
            ewma_tot = max(ewma_tot, gamma * reconstructed)
        elif ewma_full >= 0.80 * avg_full and ewma_casa < 0.35 * avg_casa:
            reconstructed = min(avg_tot, ewma_full / max(0.25, share_full_avg))
            ewma_tot = max(ewma_tot, gamma * reconstructed)

    return ewma_tot, days_since_last, False


def compute_calendar_profiles(
    skus: Sequence[SkuForecastInput],
    *,
    min_days_for_seasonality: int = 28,
) -> CalendarProfile:
    """Estimate volume-weighted weekday and month-band multipliers over unique calendar dates."""
    dow_num = [0.0] * 7
    dow_den = [0.0] * 7
    dow_dates: list[set[date]] = [set() for _ in range(7)]
    band_num = {"INICIO": 0.0, "MEIO": 0.0, "FIM": 0.0}
    band_den = {"INICIO": 0.0, "MEIO": 0.0, "FIM": 0.0}
    band_dates: dict[str, set[date]] = {"INICIO": set(), "MEIO": set(), "FIM": set()}
    unique_dates: set[date] = set()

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
            unique_dates.add(d)
            wd = d.weekday()
            dow_num[wd] += val
            dow_den[wd] += mean_val
            dow_dates[wd].add(d)
            band = month_band(d)
            band_num[band] += val
            band_den[band] += mean_val
            band_dates[band].add(d)

    if len(unique_dates) < max(28, min_days_for_seasonality):
        return CalendarProfile(
            weekday_multipliers=(1.0,) * 7,
            month_band_multipliers={"INICIO": 1.0, "MEIO": 1.0, "FIM": 1.0},
        )

    raw_dow: list[float] = []
    for wd in range(7):
        n_u = len(dow_dates[wd])
        if n_u == 0 or dow_den[wd] <= 0:
            raw_dow.append(1.0)
        else:
            avg = dow_num[wd] / dow_den[wd]
            shrunk = (n_u * avg + 28.0 * 1.0) / (n_u + 28.0)
            raw_dow.append(min(1.8, max(0.5, shrunk)))
    dow_mean = sum(raw_dow) / 7.0
    norm_dow = tuple(v / dow_mean for v in raw_dow)

    if len(unique_dates) < 56:
        norm_band = {"INICIO": 1.0, "MEIO": 1.0, "FIM": 1.0}
    else:
        raw_band: dict[str, float] = {}
        for band in ("INICIO", "MEIO", "FIM"):
            n_u = len(band_dates[band])
            if n_u == 0 or band_den[band] <= 0:
                raw_band[band] = 1.0
            else:
                avg = band_num[band] / band_den[band]
                shrunk = (n_u * avg + 30.0 * 1.0) / (n_u + 30.0)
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
    pre_cutoff_end: date | None = None,
    half_life_days: float = 14.0,
) -> ChannelShareResult:
    """Compute regularized Full/Casa split from simultaneous days with recency-weighted pre-cutoff fallback."""
    if not sku.has_full_channel:
        return ChannelShareResult(0.0, 1.0, 0, "CASA")

    grp_full, grp_casa = group_simultaneous_totals
    glb_full, glb_casa = global_simultaneous_totals
    p_group = grp_full / (grp_full + grp_casa) if (grp_full + grp_casa) > 0 else None
    p_global = glb_full / (glb_full + glb_casa) if (glb_full + glb_casa) > 0 else None
    p0 = p_group if p_group is not None else (p_global if p_global is not None else 0.5)

    valid_non_rupt = [
        pt
        for pt in sku.daily_points
        if pt.status_casa != StatusDisponibilidade.RUPTURA_CONFIRMADA
        and pt.status_full != StatusDisponibilidade.RUPTURA_CONFIRMADA
    ]
    cutoff = pre_cutoff_end or reference_date or (max((pt.data for pt in valid_non_rupt), default=None))
    first_full_dt = min((pt.data for pt in valid_non_rupt if pt.demanda_full > 0), default=None)
    share_start = None
    if first_full_dt is not None:
        share_start = (
            max(first_full_dt, cutoff - timedelta(days=180))
            if cutoff is not None
            else first_full_dt
        )

    non_rupt_full = 0.0
    non_rupt_casa = 0.0
    for pt in valid_non_rupt:
        if share_start is not None and pt.data < share_start:
            continue
        if cutoff is not None and pt.data > cutoff:
            continue
        w = 0.5 ** (max(0, (cutoff - pt.data).days) / 90.0) if cutoff is not None else 1.0
        non_rupt_full += w * max(0, pt.demanda_full)
        non_rupt_casa += w * max(0, pt.demanda_casa)

    s_pre: float | None = None
    if non_rupt_full + non_rupt_casa > 0:
        if p_group is not None or p_global is not None:
            s_pre = (non_rupt_full + 6.0 * p0) / (non_rupt_full + non_rupt_casa + 6.0)
        else:
            s_pre = non_rupt_full / (non_rupt_full + non_rupt_casa)

    if simultaneous_points:
        ref = reference_date or max(d for d, _ in simultaneous_points)
        sum_full = 0.0
        sum_casa = 0.0
        raw_sim_units = 0
        for d, pt in simultaneous_points:
            age = max(0, (ref - d).days)
            w = 0.5 ** (age / half_life_days) if half_life_days > 0 else 1.0
            df = max(0, pt.demanda_full)
            dc = max(0, pt.demanda_casa)
            raw_sim_units += df + dc
            sum_full += w * df
            sum_casa += w * dc
        if len(simultaneous_points) >= 7 and raw_sim_units >= 10 and (sum_full + sum_casa) > 0:
            sf = sum_full / (sum_full + sum_casa)
        else:
            prior_sim = s_pre if s_pre is not None else p0
            sf = (sum_full + 6.0 * prior_sim) / (sum_full + sum_casa + 6.0)
        return ChannelShareResult(
            share_full=sf,
            share_casa=1.0 - sf,
            simultaneous_days=len(simultaneous_points),
            base="SIMULTANEA_SKU",
        )

    if p_group is not None:
        return ChannelShareResult(
            share_full=p_group,
            share_casa=1.0 - p_group,
            simultaneous_days=0,
            base="SIMULTANEA_GRUPO",
        )

    if p_global is not None:
        return ChannelShareResult(
            share_full=p_global,
            share_casa=1.0 - p_global,
            simultaneous_days=0,
            base="SIMULTANEA_GRUPO",
        )

    if s_pre is not None:
        return ChannelShareResult(
            share_full=s_pre,
            share_casa=1.0 - s_pre,
            simultaneous_days=0,
            base="HISTORICO_NAO_RUPTURA",
        )

    if ewma_full + ewma_casa > 0:
        sf = ewma_full / (ewma_full + ewma_casa)
        return ChannelShareResult(
            share_full=sf,
            share_casa=1.0 - sf,
            simultaneous_days=0,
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
    pre_cutoff_end: date | None = None,
    half_life_days: float = 14.0,
    shrinkage_k: float = 14.0,
) -> tuple[dict[int, SkuForecastSummary], CalendarProfile]:
    """Compute censored EWMA, hierarchical (modelo,cor) x size shrinkage, and shares for all SKUs."""
    if not skus:
        return {}, CalendarProfile(
            weekday_multipliers=(1.0,) * 7,
            month_band_multipliers={"INICIO": 1.0, "MEIO": 1.0, "FIM": 1.0},
        )

    cutoff_pre = pre_cutoff_end or reference_date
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
    eff_counts: dict[int, float] = {}
    single_channel_flags: dict[int, bool] = {}
    casa_rates: dict[int, tuple[float, int, float]] = {}
    full_rates: dict[int, tuple[float, int, float]] = {}
    inferred_attrs: dict[int, tuple[str | None, str | None, str | None]] = {}

    # Track simultaneous totals per (modelo, cor) and globally
    group_sim_totals: dict[tuple[str, str], list[float]] = defaultdict(lambda: [0.0, 0.0])
    global_sim_totals = [0.0, 0.0]

    for sku in skus:
        inferred_attrs[sku.produto_id] = _infer_hierarchy_attrs(sku)
        modelo, cor, _ = inferred_attrs[sku.produto_id]
        total_obs, casa_obs, full_obs, sim_pts, base_kind = _extract_sku_availability_windows(sku)
        extracted[sku.produto_id] = (total_obs, casa_obs, full_obs, sim_pts, base_kind)

        rate_tot, n_tot, n_eff_tot = _compute_censored_ewma_with_eff(
            total_obs, reference_date=reference_date, half_life_days=half_life_days
        )
        rate_c, n_c, n_eff_c = _compute_censored_ewma_with_eff(
            casa_obs, reference_date=reference_date, half_life_days=half_life_days
        )
        rate_f, n_f, n_eff_f = _compute_censored_ewma_with_eff(
            full_obs, reference_date=reference_date, half_life_days=half_life_days
        )

        single_channel_only = n_tot == 0 and ((n_f > 0) != (n_c > 0))
        single_channel_flags[sku.produto_id] = single_channel_only
        if n_tot == 0 and (n_c > 0 and n_f > 0):
            # Disjoint availability dates for both channels.
            rate_tot = rate_c + rate_f
            n_tot = max(n_c, n_f)
            n_eff_tot = max(n_eff_c, n_eff_f)
            extracted[sku.produto_id] = (total_obs, casa_obs, full_obs, sim_pts, "DIAS_DISPONIVEIS")
        elif single_channel_only:
            rate_tot = rate_f if n_f > 0 else rate_c
            n_tot = n_f if n_f > 0 else n_c
            n_eff_tot = n_eff_f if n_f > 0 else n_eff_c
            extracted[sku.produto_id] = (total_obs, casa_obs, full_obs, sim_pts, "DIAS_DISPONIVEIS")

        raw_rates[sku.produto_id] = rate_tot
        avail_counts[sku.produto_id] = n_tot
        eff_counts[sku.produto_id] = n_eff_tot
        casa_rates[sku.produto_id] = (rate_c, n_c, n_eff_c)
        full_rates[sku.produto_id] = (rate_f, n_f, n_eff_f)

        mc_key = (_norm_key(modelo), _norm_key(cor))
        for _d, pt in sim_pts:
            group_sim_totals[mc_key][0] += max(0, pt.demanda_full)
            group_sim_totals[mc_key][1] += max(0, pt.demanda_casa)
            global_sim_totals[0] += max(0, pt.demanda_full)
            global_sim_totals[1] += max(0, pt.demanda_casa)

    # Size curve from SKUs with complete simultaneous/single-channel observations
    size_weighted: dict[str, list[float]] = defaultdict(lambda: [0.0, 0.0])
    for sku in skus:
        if single_channel_flags[sku.produto_id]:
            continue
        _, _, tamanho = inferred_attrs[sku.produto_id]
        sz = normalize_code(tamanho)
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
        if single_channel_flags[sku.produto_id]:
            continue
        n = avail_counts[sku.produto_id]
        if n <= 0:
            continue
        modelo, cor, tamanho = inferred_attrs[sku.produto_id]
        sf = _size_factor(tamanho)
        deseasoned = raw_rates[sku.produto_id] / sf
        mc_key = (_norm_key(modelo), _norm_key(cor))
        m_key = _norm_key(modelo)
        mc_agg[mc_key][0] += deseasoned * n
        mc_agg[mc_key][1] += n
        mod_agg[m_key][0] += deseasoned * n
        mod_agg[m_key][1] += n
        glob_agg[0] += deseasoned * n
        glob_agg[1] += n

    summaries: dict[int, SkuForecastSummary] = {}
    for sku in skus:
        pid = sku.produto_id
        modelo, cor, tamanho = inferred_attrs[pid]
        total_obs, casa_obs, full_obs, sim_pts, base_kind = extracted[pid]
        raw_r = raw_rates[pid]
        n_avail = avail_counts[pid]
        n_eff = eff_counts[pid]
        single_channel_only = single_channel_flags[pid]
        pool_n = 0 if single_channel_only else n_avail

        mc_key = (_norm_key(modelo), _norm_key(cor))
        m_key = _norm_key(modelo)

        size_factor = _size_factor(tamanho)
        own_weighted_rate = (raw_r * pool_n / size_factor) if pool_n > 0 else 0.0
        mu_base = None
        for group_total, group_count in (mc_agg[mc_key], mod_agg[m_key], glob_agg):
            peer_count = group_count - pool_n
            if peer_count > 0:
                mu_base = max(0.0, (group_total - own_weighted_rate) / peer_count)
                break

        rate_c, n_c, n_eff_c = casa_rates[pid]
        rate_f, n_f, n_eff_f = full_rates[pid]
        share_res = compute_channel_share(
            sku,
            simultaneous_points=sim_pts,
            group_simultaneous_totals=(group_sim_totals[mc_key][0], group_sim_totals[mc_key][1]),
            global_simultaneous_totals=(global_sim_totals[0], global_sim_totals[1]),
            ewma_casa=rate_c,
            ewma_full=rate_f,
            reference_date=reference_date,
            pre_cutoff_end=cutoff_pre,
            half_life_days=half_life_days,
        )

        old_rate, days_since_pre, dormant_pre = _historical_sales_prior(sku, cutoff_pre)
        mu_hier = mu_base * size_factor if mu_base is not None else None

        if dormant_pre and n_avail == 0 and n_c == 0 and n_f == 0:
            adj_r = 0.0
            taxa_full = 0.0
            taxa_casa = 0.0
            final_base = "SEM_VENDAS_RECENTES"
        else:
            if old_rate > 0:
                w_pre = 14.0 / (n_avail + 14.0)
                if mu_hier is not None and mu_hier > 0:
                    prior_r = w_pre * old_rate + (1.0 - w_pre) * mu_hier
                else:
                    prior_r = old_rate
                if n_avail < 14:
                    base_kind = "HISTORICO_PRE_CORTE"
            else:
                prior_r = mu_hier if mu_hier is not None else raw_r

            if single_channel_only:
                if n_f > 0:
                    w_ch = n_eff_f / (n_eff_f + shrinkage_k)
                    prior_ch = prior_r * share_res.share_full
                    taxa_full = (w_ch * rate_f + (1.0 - w_ch) * prior_ch) if prior_r > 0 else rate_f
                    taxa_casa = prior_r * share_res.share_casa
                else:
                    w_ch = n_eff_c / (n_eff_c + shrinkage_k)
                    prior_ch = prior_r * share_res.share_casa
                    taxa_casa = (w_ch * rate_c + (1.0 - w_ch) * prior_ch) if prior_r > 0 else rate_c
                    taxa_full = prior_r * share_res.share_full
                adj_r = taxa_full + taxa_casa
                final_base = base_kind if base_kind != "SEM_HISTORICO" else "DIAS_DISPONIVEIS"
            elif n_avail == 0:
                adj_r = prior_r
                final_base = (
                    "HISTORICO_PRE_CORTE" if old_rate > 0
                    else "HIERARQUICO" if prior_r > 0 else "SEM_HISTORICO"
                )
                taxa_full = adj_r * share_res.share_full
                taxa_casa = adj_r * share_res.share_casa
            else:
                w_sku = n_eff / (n_eff + shrinkage_k)
                adj_r = w_sku * raw_r + (1.0 - w_sku) * prior_r
                final_base = base_kind
                taxa_full = adj_r * share_res.share_full
                taxa_casa = adj_r * share_res.share_casa

        avail_vals = tuple(val for _, val, ok in total_obs if ok)
        avail_dates = [d for d, _, ok in total_obs if ok]
        if avail_dates:
            if half_life_days > 0:
                weighted_m = 0.0
                weight_sum = 0.0
                for d in avail_dates:
                    age = max(0, (reference_date - d).days)
                    w = 0.5 ** (age / half_life_days)
                    mult = (
                        profile.weekday_multipliers[d.weekday()]
                        * profile.month_band_multipliers[month_band(d)]
                    )
                    weighted_m += w * mult
                    weight_sum += w
                perfil_medio = weighted_m / weight_sum if weight_sum > 0 else 1.0
            else:
                mults = [
                    profile.weekday_multipliers[d.weekday()]
                    * profile.month_band_multipliers[month_band(d)]
                    for d in avail_dates
                ]
                perfil_medio = sum(mults) / len(mults)
        else:
            perfil_medio = 1.0

        # Regularized empirical dispersion (variance / mean) anchored at 1.15
        base_disp = 1.15
        dispersion = base_disp
        if len(avail_vals) >= 7:
            m_obs = sum(avail_vals) / len(avail_vals)
            if m_obs > 0:
                var_obs = sum((x - m_obs) ** 2 for x in avail_vals) / (len(avail_vals) - 1)
                emp_disp = max(1.0, min(4.0, var_obs / m_obs))
                dispersion = (len(avail_vals) * emp_disp + 14.0 * base_disp) / (len(avail_vals) + 14.0)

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
            taxa_diaria_full=taxa_full,
            taxa_diaria_casa=taxa_casa,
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
            dias_sem_venda_pre_corte=days_since_pre,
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
    consecutive_blocks = sum(
        1
        for i in range(len(dates) - block_size + 1)
        if (dates[i + block_size - 1] - dates[i]).days == block_size - 1
    )
    if consecutive_blocks >= 21 and obs_mean > 0:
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

    chan_share = (
        summary.share_full
        if channel == "FULL"
        else (summary.share_casa if channel == "CASA" else 1.0)
    )
    chan_disp = 1.0 + chan_share * (summary.dispersao - 1.0)
    qty = discrete_poisson_quantile(
        expected_sum,
        quantile=q,
        dispersion=chan_disp,
    )
    return qty, expected_sum, "QUANTIL_DISCRETO"
