"""Indicator definitions and the build step that turns raw tables into
published, tidy datasets under data/published/."""

from __future__ import annotations

import csv
import io
import itertools
import json
import re
import zipfile
from collections.abc import Iterable, Iterator, Sequence
from pathlib import Path
from typing import Any

import requests

from . import breaks
from .catalogue import ROOT
from .fetch import RAW_DIR, TIMEOUT, USER_AGENT

PUBLISHED_DIR = ROOT / "data" / "published"
REFERENCE_DIR = ROOT / "data" / "reference"

STANDARD_FIELDS = ["ref_date", "sex", "characteristic", "value", "uom", "standard"]

REGION_FIELDS = [
    "ref_date",
    "region",
    "region_level",
    "sex",
    "indicator",
    "cause",
    "characteristic",
    "value",
    "uom",
    "status",
]

ALL_AGES = "Age at time of death, all ages"

#: Default dimension-label lookups, keyed by the tidy column they fill.
DEFAULT_DIMENSIONS: dict[str, str] = {
    "age_group": "Age at time of death",
    "sex": "Sex",
    "characteristic": "Characteristics",
}

INDICATORS: dict[str, dict[str, Any]] = {
    "mortality_rates_bc": {
        "title": "Mortality rates, British Columbia",
        "domain": "Mortality",
        "source_key": "statcan_wds",
        "source_table": "13-10-0710-01",
        "source_table_url": "https://www150.statcan.gc.ca/t1/tbl1/en/tv.action?pid=1310071001",
        "geo": "British Columbia, place of residence",
        "age_group": None,
        "sexes": ["Both sexes", "Males", "Females"],
        "all_ages": "Age at time of death, all ages",
        "output": PUBLISHED_DIR / "mortality_rates_bc.csv",
        "standard_population": REFERENCE_DIR / "who_standard_population.csv",
        "standard_name": "WHO World Standard Population (2000-2025)",
        "trajectory_characteristic": "Mortality rate per 1,000 population",
        "breakdown_label": "crude",
        "definition": (
            "Deaths and the crude mortality rate (deaths per 1,000 population), "
            "all ages, by sex (both sexes, males, females), resident in "
            "British Columbia, plus an age-standardised rate per sex using "
            "the WHO World Standard Population."
        ),
        "caveats": (
            "Crude rate: not adjusted to a standard population, so it reflects "
            "both real change and shifts in the age structure of the population. "
            "Sex categories are those of the source (both sexes, males, "
            "females). Recent years include the COVID-19 period."
        ),
    },
    "life_expectancy_bc": {
        "title": "Life expectancy at birth, British Columbia",
        "domain": "Mortality",
        "source_key": "statcan_life_tables",
        "source_table": "13-10-0837-01",
        "source_table_url": (
            "https://www150.statcan.gc.ca/t1/tbl1/en/tv.action?pid=1310083701"
        ),
        "dimensions": {
            "age_group": "Age group",
            "sex": "Sex",
            "characteristic": "Element",
        },
        "geo": "British Columbia",
        "age_group": "0 years",
        "sexes": ["Both sexes", "Males", "Females"],
        "output": PUBLISHED_DIR / "life_expectancy_bc.csv",
        "trajectory_characteristic": "Life expectancy (in years) at age x (ex)",
        "breakdown_label": "levels",
        "definition": (
            "Life expectancy at birth (age 0), in years, by sex (both sexes, "
            "males, females), resident in British Columbia. Derived from the "
            "complete life table of Statistics Canada table 13-10-0837-01."
        ),
        "caveats": (
            "Life expectancy is a period measure: it is the average length of "
            "life a synthetic cohort would experience if it lived its whole "
            "life under the age-specific death rates of the reference year. It "
            "reports nothing about the health of those alive. Single-year "
            "estimates are subject to revision, and the 2020-2022 period "
            "reflects the COVID-19 mortality shock."
        ),
    },
}

CCHS_DIMENSIONS: dict[str, str] = {
    "age_group": "Age group",
    "sex": "Sex",
    "characteristic": "Characteristics",
}

#: Reference period rows available for every CCHS indicator (table 13-10-0905-01).
CCHS_START, CCHS_END = 2015, 2024


def _cchs_indicator(
    key: str,
    title: str,
    domain: str,
    measure: str,
    definition: str,
    caveats: str,
) -> tuple[str, dict[str, Any]]:
    """Build a spec for one British Columbia series in table 13-10-0905-01.

    Every series is the survey "Percent" estimate for the population aged 18
    and over, both sexes, at provincial resolution.
    """
    return key, {
        "title": title,
        "domain": domain,
        "source_key": "statcan_health_indicators",
        "source_table": "13-10-0905-01",
        "source_table_url": (
            "https://www150.statcan.gc.ca/t1/tbl1/en/tv.action?pid=1310090501"
        ),
        "dimensions": CCHS_DIMENSIONS,
        "filters": {"Indicators": measure, "Characteristics": "Percent"},
        "measure": measure,
        "geo": "British Columbia",
        "age_group": "Total, 18 years and over",
        "sexes": ["Both sexes", "Males", "Females"],
        "all_ages": "Total, 18 years and over",
        "output": PUBLISHED_DIR / f"{key}.csv",
        "trajectory_characteristic": "Percent",
        "breakdown_label": "levels",
        "definition": definition,
        "caveats": caveats,
    }


CCHS_CAVEAT = (
    "Survey estimate (Canadian Community Health Survey): carries sampling "
    "error and a coefficient-of-variation release policy, so some cells are "
    "suppressed or flagged. The collection frame changed over the series and "
    "2020-2021 collection was disrupted by the pandemic, so part of any "
    "apparent change is measurement change. Reported for the population aged "
    "18 and over, both sexes, at provincial resolution."
)

_CCHS_SPECS = [
    _cchs_indicator(
        "life_satisfaction_bc",
        "Life satisfaction, British Columbia",
        "Subjective wellbeing",
        "Life satisfaction, satisfied or very satisfied",
        "Percent of British Columbians aged 18 and over who report being "
        "satisfied or very satisfied with life, annual 2015-2024.",
        CCHS_CAVEAT,
    ),
    _cchs_indicator(
        "perceived_health_fair_poor_bc",
        "Perceived health, fair or poor, British Columbia",
        "Subjective wellbeing",
        "Perceived health, fair or poor",
        "Percent of British Columbians aged 18 and over who rate their own "
        "health as fair or poor, annual 2015-2024.",
        CCHS_CAVEAT,
    ),
    _cchs_indicator(
        "perceived_mental_health_fair_poor_bc",
        "Perceived mental health, fair or poor, British Columbia",
        "Mental health",
        "Perceived mental health, fair or poor",
        "Percent of British Columbians aged 18 and over who rate their own "
        "mental health as fair or poor, annual 2015-2024.",
        CCHS_CAVEAT,
    ),
    _cchs_indicator(
        "sense_of_belonging_bc",
        "Sense of belonging to local community, British Columbia",
        "Social wellbeing",
        "Sense of belonging to local community, somewhat strong or very strong",
        "Percent of British Columbians aged 18 and over who report a somewhat "
        "strong or very strong sense of belonging to their local community, "
        "annual 2015-2024.",
        CCHS_CAVEAT,
    ),
    _cchs_indicator(
        "anxiety_disorder_bc",
        "Anxiety disorder, British Columbia",
        "Mental health",
        "Anxiety disorder",
        "Percent of British Columbians aged 18 and over who report an anxiety "
        "disorder, annual 2015-2024.",
        CCHS_CAVEAT,
    ),
    _cchs_indicator(
        "mood_disorder_bc",
        "Mood disorder, British Columbia",
        "Mental health",
        "Mood disorder",
        "Percent of British Columbians aged 18 and over who report a mood "
        "disorder, annual 2015-2024.",
        CCHS_CAVEAT,
    ),
    _cchs_indicator(
        "diabetes_bc",
        "Diabetes, British Columbia",
        "Physical morbidity",
        "Diabetes",
        "Percent of British Columbians aged 18 and over who report diabetes, "
        "annual 2015-2024.",
        CCHS_CAVEAT,
    ),
    _cchs_indicator(
        "high_blood_pressure_bc",
        "High blood pressure, British Columbia",
        "Physical morbidity",
        "High blood pressure",
        "Percent of British Columbians aged 18 and over who report high blood "
        "pressure, annual 2015-2024.",
        CCHS_CAVEAT,
    ),
    _cchs_indicator(
        "has_regular_provider_bc",
        "Has a regular healthcare provider, British Columbia",
        "Functional status",
        "Has a regular healthcare provider",
        "Percent of British Columbians aged 18 and over who report having a "
        "regular healthcare provider, annual 2015-2024.",
        CCHS_CAVEAT,
    ),
    _cchs_indicator(
        "smoker_daily_bc",
        "Current daily smoker, British Columbia",
        "Physical morbidity",
        "Current smoker, daily",
        "Percent of British Columbians aged 18 and over who report smoking "
        "daily, annual 2015-2024.",
        CCHS_CAVEAT,
    ),
]

INDICATORS.update(dict(_CCHS_SPECS))

INDICATORS["mortality_inequality_bc"] = {
    "title": "Mortality inequality across BC health regions",
    "domain": "Mortality",
    "mode": "cross_section",
    "source_key": "statcan_health_regions",
    "source_table": "13-10-0931-01",
    "source_table_url": (
        "https://www150.statcan.gc.ca/t1/tbl1/en/tv.action?pid=1310093101"
    ),
    "province": "British Columbia",
    "sexes": ["Both sexes", "Males", "Females"],
    "indicators": ["Mortality"],
    "causes": [
        "Premature mortality",
        "Potentially avoidable mortality",
        "Mortality from preventable causes",
        "Mortality from treatable causes",
    ],
    "trajectory_characteristic": "Age-standardized rate",
    "output": PUBLISHED_DIR / "mortality_inequality_bc.csv",
    "breakdown_label": "dispersion",
    "definition": (
        "Age-standardised premature and potentially avoidable mortality "
        "rates (per 100,000 population) for the five BC health authorities "
        "and 16 health service delivery areas, both sexes (and by sex), from "
        "Statistics Canada table 13-10-0931-01. The published view reports "
        "the cross-regional spread in the most recent three-year period."
    ),
    "caveats": (
        "Three-year averages, so this is a cross-sectional inequality "
        "snapshot, not a year-by-year trajectory; rate confidence intervals "
        "overlap between neighbouring regions and small-area counts may be "
        "suppressed. Health-region boundaries changed across table vintages "
        "(2023 boundaries used here). Provincial resolution is available for "
        "trend; this source is for the regional gap."
    ),
}

INDICATORS["life_expectancy_bc_regions"] = {
    "title": "Life expectancy across BC health regions",
    "domain": "Mortality",
    "mode": "regional_timeseries",
    "source_key": "statcan_life_tables_regions",
    "source_table": "13-10-0389-01",
    "source_table_url": (
        "https://www150.statcan.gc.ca/t1/tbl1/en/tv.action?pid=1310038901"
    ),
    "province": "British Columbia",
    "sexes": ["Both sexes", "Males", "Females"],
    "age_groups": ["At birth", "At age 65"],
    "characteristics": ["Life expectancy"],
    "headline_sex": "Both sexes",
    "output": PUBLISHED_DIR / "life_expectancy_bc_regions.csv",
    "breakdown_label": "by_region",
    "definition": (
        "Life expectancy at birth and at age 65, in years, by sex, for BC's "
        "five health authorities and 16 health service delivery areas, with "
        "a trend summary per region, from Statistics Canada table "
        "13-10-0389-01. The published view compares regional levels and "
        "trajectories across the five three-year periods the table covers."
    ),
    "caveats": (
        "Overlapping three-year averages ending at 2015/2017, on 2018 "
        "health-region boundaries: this is the only sub-provincial life "
        "expectancy for BC, but it predates the pandemic and the 2023 "
        "boundary set used by the mortality-inequality indicator, so the "
        "two regional views are not like-for-like. Each period shares two "
        "of its three years with the next, so the ten points are strongly "
        "autocorrelated and the trend and break tests are overpowered — a "
        "'nonstationary' label here means a real rise over the window, "
        "not independent annual evidence. Small-area estimates carry wide "
        "confidence intervals."
    ),
}

CCHS_REGIONAL_MEASURES = [
    "Life satisfaction, satisfied or very satisfied",
    "Perceived health, fair or poor",
    "Perceived mental health, fair or poor",
    "Sense of belonging to local community, somewhat strong or very strong",
    "Anxiety disorder",
    "Mood disorder",
    "Diabetes",
    "High blood pressure",
    "Current smoker, daily",
]

INDICATORS["cchs_bc_regions"] = {
    "title": "Health survey indicators across BC health service delivery areas",
    "domain": "Mixed domains",
    "mode": "regional_timeseries",
    "source_key": "statcan_health_regions_cchs",
    "source_table": "13-10-0972-01",
    "source_table_url": (
        "https://www150.statcan.gc.ca/t1/tbl1/en/tv.action?pid=1310097201"
    ),
    "province": "British Columbia",
    "sexes": ["Both sexes", "Males", "Females"],
    "age_groups": ["Total, 18 years and over"],
    "characteristics": ["Percent"],
    "indicators": CCHS_REGIONAL_MEASURES,
    "headline_sex": "Both sexes",
    "output": PUBLISHED_DIR / "cchs_bc_regions.csv",
    "breakdown_label": "by_region",
    "definition": (
        "Percent of the population aged 18 and over reporting each measured "
        "characteristic, for BC's 16 health service delivery areas, by sex, "
        "with a trend summary per area, from Statistics Canada table "
        "13-10-0972-01 (Canadian Community Health Survey). The nine measures "
        "mirror the provincial survey family, minus 'has a regular "
        "healthcare provider', which the table does not carry."
    ),
    "caveats": (
        "Survey estimates at health-region level carry sampling error and a "
        "coefficient-of-variation based release policy, so some cells are "
        "suppressed and cells flagged 'E' (too unreliable to publish) are "
        "kept in the tidy file but excluded from the published summaries; "
        "published as pooled two-year periods, so the five "
        "periods over 2015-2024 support a slope but not regime dating — the "
        "stationarity label is normally 'undetermined'. The pandemic-"
        "disrupted 2020/2021 collection falls inside the window as one "
        "pooled period. Health-authority rows are not published in this "
        "table; the BC geography is health service delivery areas only, "
        "and anxiety disorder is absent from the 2023/2024 period."
    ),
}

AGE_GROUPS_MORTALITY = [
    "Age at time of death, under 1 year",
    "Age at time of death, 1 to 4 years",
    "Age at time of death, 5 to 9 years",
    "Age at time of death, 10 to 14 years",
    "Age at time of death, 15 to 19 years",
    "Age at time of death, 20 to 24 years",
    "Age at time of death, 25 to 29 years",
    "Age at time of death, 30 to 34 years",
    "Age at time of death, 35 to 39 years",
    "Age at time of death, 40 to 44 years",
    "Age at time of death, 45 to 49 years",
    "Age at time of death, 50 to 54 years",
    "Age at time of death, 55 to 59 years",
    "Age at time of death, 60 to 64 years",
    "Age at time of death, 65 to 69 years",
    "Age at time of death, 70 to 74 years",
    "Age at time of death, 75 to 79 years",
    "Age at time of death, 80 to 84 years",
    "Age at time of death, 85 to 89 years",
    "Age at time of death, 90 years and over",
]

INDICATORS["mortality_age_specific_bc"] = {
    "title": "Mortality rates by age group, British Columbia",
    "domain": "Mortality",
    "mode": "age_specific",
    "source_key": "statcan_wds",
    "source_table": "13-10-0710-01",
    "source_table_url": (
        "https://www150.statcan.gc.ca/t1/tbl1/en/tv.action?pid=1310071001"
    ),
    "geo": "British Columbia, place of residence",
    "sexes": ["Both sexes", "Males", "Females"],
    "age_groups": AGE_GROUPS_MORTALITY,
    "n_permutations": 199,
    "trajectory_characteristic": "Mortality rate per 1,000 population",
    "output": PUBLISHED_DIR / "mortality_age_specific_bc_by_age_trend.json",
    "breakdown_label": "by_age",
    "definition": (
        "Crude mortality rate (deaths per 1,000 population) for each "
        "five-year age group from under 1 to 90 and over, by sex, resident "
        "in British Columbia, with a formal trend and regime summary per age "
        "group. Extracted from the same Statistics Canada table "
        "13-10-0710-01 as the all-ages indicator."
    ),
    "caveats": (
        "Crude rates within broad age bands: the bands themselves are wide "
        "(the oldest is open-ended), so a within-band age shift is invisible. "
        "Small counts in young age groups make their rates volatile and their "
        "regimes weakly identified. Rates are not age-standardised within "
        "band. Recent years are subject to revision."
    ),
}

TIDY_FIELDS = [
    "ref_date",
    "geo",
    "age_group",
    "sex",
    "characteristic",
    "measure",
    "value",
    "uom",
    "status",
]


class IndicatorError(ValueError):
    """Raised when an indicator cannot be built."""


def wds_download_json(source_key: str, table_id: str | None = None) -> Path:
    """Path to a WDS download manifest for a source (and optional table).

    Args:
        source_key: Catalogue key of the WDS source.
        table_id: Table id used to name the manifest file; when omitted,
            the single ``*-download.json`` manifest in the directory is
            used (the layout of a single-table source).
    """
    directory = RAW_DIR / source_key
    if table_id is None:
        return directory / "13100710-download.json"
    digits = table_id.split("-")
    stem = "".join(digits[:3]) if len(digits) >= 3 else re.sub(r"\D", "", table_id)
    return directory / f"{stem}-download.json"


def wds_zip_url(manifest_path: Path) -> str:
    """Read a WDS download JSON and return the full-table zip URL."""
    if not manifest_path.exists():
        raise IndicatorError(
            f"missing WDS download JSON: {manifest_path}. Run "
            f"'python -m sohbc fetch <source>' first."
        )
    payload = json.loads(manifest_path.read_text(encoding="utf-8"))
    url = payload.get("object")
    if not url:
        raise IndicatorError(f"no download URL in {manifest_path}: {payload!r}")
    return url


def fetch_wds_zip(url: str) -> bytes:
    """Download a WDS full-table zip and return its bytes.

    Raises:
        IndicatorError: If the download fails or the response is not a zip
            archive (for example an HTML error page during an outage).
    """
    try:
        response = requests.get(url, timeout=TIMEOUT, headers={"User-Agent": USER_AGENT})
        response.raise_for_status()
    except requests.RequestException as exc:
        raise IndicatorError(f"could not download {url}: {exc}") from exc
    content = response.content
    if not content.startswith(b"PK"):
        content_type = response.headers.get("Content-Type", "unknown content type")
        raise IndicatorError(
            f"download from {url} is not a zip archive ({content_type}); "
            "the upstream service may be unavailable"
        )
    return content


def iter_table_rows(zip_bytes: bytes, table_id: str) -> Iterator[dict[str, str]]:
    """Yield rows from the data CSV inside a WDS full-table zip.

    Rows are streamed out of the archive rather than read into a list, so a
    full-table archive of more than a million rows can be filtered without
    holding every parsed row in memory.

    Args:
        zip_bytes: Contents of a WDS full-table zip archive.
        table_id: Table id, used only in error messages.

    Yields:
        dict[str, str]: One row per CSV record.

    Raises:
        IndicatorError: If the archive has no data CSV.
    """
    with zipfile.ZipFile(io.BytesIO(zip_bytes)) as archive:
        member = next(
            (
                name
                for name in archive.namelist()
                if name.endswith(".csv") and "_MetaData" not in name
            ),
            None,
        )
        if member is None:
            raise IndicatorError(f"no data CSV in WDS archive for table {table_id}")
        with archive.open(member) as handle:
            text = io.TextIOWrapper(handle, encoding="utf-8-sig", newline="")
            yield from csv.DictReader(text)


def table_rows(zip_bytes: bytes, table_id: str) -> list[dict[str, str]]:
    """Return rows from the data CSV inside a WDS full-table zip."""
    return list(iter_table_rows(zip_bytes, table_id))


def select_rows(
    rows: Iterable[dict[str, str]],
    geo: str,
    age_group: str | None,
    sex: str | None,
    dimensions: dict[str, str] | None = None,
    filters: dict[str, str] | None = None,
) -> list[dict[str, str]]:
    labels = dimensions or DEFAULT_DIMENSIONS
    age_field = labels.get("age_group")
    sex_field = labels.get("sex")
    required = filters or {}
    selected = []
    for row in rows:
        if row.get("GEO") != geo:
            continue
        if (
            age_group is not None
            and age_field is not None
            and row.get(age_field) != age_group
        ):
            continue
        if sex is not None and sex_field is not None and row.get(sex_field) != sex:
            continue
        if any(row.get(column) != value for column, value in required.items()):
            continue
        if not row.get("VALUE"):
            continue
        selected.append(row)
    return selected


def tidy(
    rows: Iterable[dict[str, str]],
    dimensions: dict[str, str] | None = None,
    measure: str | None = None,
) -> list[dict[str, Any]]:
    labels = dimensions or DEFAULT_DIMENSIONS
    age_field = labels.get("age_group")
    sex_field = labels.get("sex")
    characteristic_field = labels.get("characteristic", "Characteristics")
    tidy_rows: list[dict[str, Any]] = []
    for row in rows:
        value = float(row["VALUE"])
        if value.is_integer():
            value = int(value)
        tidy_rows.append(
            {
                "ref_date": row.get("REF_DATE", ""),
                "geo": row.get("GEO", ""),
                "age_group": row.get(age_field, "") if age_field else "",
                "sex": row.get(sex_field, "") if sex_field else "",
                "characteristic": row.get(characteristic_field, ""),
                "measure": measure if measure is not None else "",
                "value": value,
                "uom": row.get("UOM", ""),
                "status": row.get("STATUS", ""),
            }
        )
    tidy_rows.sort(key=lambda r: (r["ref_date"], r["characteristic"], r["sex"]))
    return tidy_rows


def write_published(rows: list[dict[str, Any]], output: Path) -> Path:
    output.parent.mkdir(parents=True, exist_ok=True)
    with output.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=TIDY_FIELDS)
        writer.writeheader()
        writer.writerows(rows)
    return output


def ols_slope(points: Sequence[tuple[float, float]]) -> tuple[float, float, float]:
    """Ordinary least squares for y = a + b x; return (slope, intercept, sse)."""
    n = len(points)
    if n < 2:
        raise IndicatorError("need at least two points to fit a slope")
    mean_x = sum(x for x, _ in points) / n
    mean_y = sum(y for _, y in points) / n
    sxx = sum((x - mean_x) ** 2 for x, _ in points)
    if sxx == 0:
        raise IndicatorError("cannot fit a slope through identical x values")
    sxy = sum((x - mean_x) * (y - mean_y) for x, y in points)
    slope = sxy / sxx
    intercept = mean_y - slope * mean_x
    sse = sum((y - (intercept + slope * x)) ** 2 for x, y in points)
    return slope, intercept, sse


def trajectory(
    points: list[tuple[int, float]],
    min_segment: int = 5,
    n_permutations: int = breaks.N_PERMUTATIONS,
    seed: int = breaks.SEED,
) -> dict[str, Any]:
    """Summarise a series: overall slope, formally tested regimes, trend.

    The regime dating and the tests behind it come from
    :mod:`sohbc.breaks`; this function only selects the headline break and
    the segment slopes for reporting.
    """
    points = sorted(points)
    years = [x for x, _ in points]
    slope, _, _ = ols_slope(points)
    result: dict[str, Any] = {
        "start": years[0],
        "end": years[-1],
        "n": len(points),
        "overall": {
            "slope_per_year": round(slope, 4),
            "slope_per_decade": round(slope * 10, 4),
        },
        "change_point": None,
        "change_points": [],
        "segments": [],
        "slope_change_tests": [],
    }
    tested = breaks.summarise(
        [(float(x), float(y)) for x, y in points],
        min_segment=min_segment,
        n_permutations=n_permutations,
        seed=seed,
    )
    result["break_test"] = tested["break_test"]
    result["trend_test"] = tested["trend_test"]
    result["stationarity"] = tested["stationarity"]
    result["regime_selection"] = tested["breaks"]
    if len(points) < 2 * min_segment or tested["breaks"] is None:
        return result

    break_years = tested["breaks"]["years"]
    result["change_points"] = break_years
    starts = [0]
    for year in break_years:
        starts.append(next(i for i, (x, _) in enumerate(points) if x >= year))
    starts.append(len(points))
    if len(break_years) == 1:
        labels = ["before", "after"]
    else:
        labels = [f"regime {i + 1}" for i in range(len(starts) - 1)]
    slopes: list[float] = []
    intercepts: list[float] = []
    for label, (start, end) in zip(labels, itertools.pairwise(starts)):
        segment = points[start:end]
        segment_slope, segment_intercept, _ = ols_slope(segment)
        slopes.append(segment_slope)
        intercepts.append(segment_intercept)
        first_year, last_year = segment[0][0], segment[-1][0]
        fitted_start = segment_intercept + segment_slope * first_year
        fitted_end = segment_intercept + segment_slope * last_year
        result["segments"].append(
            {
                "label": label,
                "start": first_year,
                "end": last_year,
                "slope_per_year": round(segment_slope, 4),
                "slope_per_decade": round(segment_slope * 10, 4),
                "fitted_start": round(fitted_start, 4),
                "fitted_end": round(fitted_end, 4),
                "change_within": round(fitted_end - fitted_start, 4),
            }
        )
    if len(slopes) > 1:
        changes = [abs(slopes[i] - slopes[i - 1]) for i in range(1, len(slopes))]
        result["change_point"] = break_years[changes.index(max(changes))]

    jumps: list[dict[str, Any]] = []
    for i, year in enumerate(break_years):
        previous_level = intercepts[i] + slopes[i] * year
        next_level = intercepts[i + 1] + slopes[i + 1] * year
        jump = next_level - previous_level
        jumps.append(
            {
                "year": year,
                "previous_level": round(previous_level, 4),
                "next_level": round(next_level, 4),
                "jump": round(jump, 4),
            }
        )
    result["jumps"] = jumps

    within = sum(
        segment["change_within"] for segment in result["segments"]
    )
    between = sum(jump["jump"] for jump in jumps)
    observed = points[-1][1] - points[0][1]
    result["decomposition"] = {
        "observed_change": round(observed, 4),
        "within_regime_change": round(within, 4),
        "between_regime_change": round(between, 4),
        "interpretation": (
            "within = change from the trend inside each regime; "
            "between = level jumps at the dated breaks"
        ),
    }

    slope_tests: list[dict[str, Any]] = []
    for year in break_years:
        try:
            slope_tests.append(
                breaks.slope_change_test(
                    [(float(x), float(y)) for x, y in points], float(year)
                )
            )
        except breaks.BreakError:
            continue
    result["slope_change_tests"] = slope_tests
    if slope_tests:
        result["decomposition"]["slope_change_significant"] = any(
            test["significant"] for test in slope_tests
        )
    return result


def series_points(
    rows: list[dict[str, Any]],
    characteristic: str,
    age_group: str | None = None,
    sex: str | None = None,
) -> list[tuple[int, float]]:
    points = []
    for row in rows:
        if row["characteristic"] != characteristic:
            continue
        if age_group is not None and row["age_group"] != age_group:
            continue
        if sex is not None and row["sex"] != sex:
            continue
        points.append((int(str(row["ref_date"])[:4]), float(row["value"])))
    return points


AGE_PREFIX = "Age at time of death, "


def age_label_to_standard(label: str) -> str | None:
    """Map a StatCan age label to a WHO standard-population age-group id."""
    if not label.startswith(AGE_PREFIX):
        return None
    rest = label[len(AGE_PREFIX) :].strip()
    if rest == "under 1 year":
        return "0-4"
    if rest.endswith("years and over"):
        low = rest.split(" ", 1)[0]
        return f"{low}+"
    match = re.match(r"^(\d+)\s+to\s+(\d+)\s+years$", rest)
    if match:
        low, high = match.group(1), match.group(2)
        if int(low) <= 4 and int(high) <= 4:
            return "0-4"
        return f"{low}-{high}"
    return None


def load_standard_population(path: Path) -> dict[str, float]:
    weights: dict[str, float] = {}
    with path.open(encoding="utf-8") as handle:
        for row in csv.DictReader(handle):
            weights[row["age_group"]] = float(row["proportion"])
    if not weights:
        raise IndicatorError(f"empty standard population file: {path}")
    return weights


def age_standardise(
    rows: list[dict[str, Any]],
    characteristic: str,
    weights: dict[str, float],
    sex: str | None = None,
) -> list[dict[str, Any]]:
    """Direct age-standardisation of age-specific rates to a standard population.

    Args:
        rows: Tidy rows as produced by :func:`tidy`.
        characteristic: The rate characteristic to standardise.
        weights: Standard-population weights by age-group id.
        sex: Restrict to one sex category; ``None`` keeps every sex,
            standardising each separately.
    """
    deaths: dict[tuple[str, str, str], float] = {}
    for row in rows:
        if row.get("characteristic") != "Number of deaths":
            continue
        row_sex = row.get("sex", "")
        if sex is not None and row_sex != sex:
            continue
        deaths[(str(row["ref_date"]), row_sex, row.get("age_group", ""))] = float(
            row["value"]
        )

    by_year: dict[tuple[str, str], dict[str, list[tuple[str, float]]]] = {}
    for row in rows:
        if row["characteristic"] != characteristic:
            continue
        row_sex = row.get("sex", "")
        if sex is not None and row_sex != sex:
            continue
        group = age_label_to_standard(row["age_group"])
        if group is None or group not in weights:
            continue
        by_year.setdefault((str(row["ref_date"]), row_sex), {}).setdefault(
            group, []
        ).append((row.get("age_group", ""), float(row["value"])))

    results: list[dict[str, Any]] = []
    for (ref_date, row_sex), groups in sorted(by_year.items()):
        combined: dict[str, float] = {}
        for group, components in groups.items():
            if len(components) == 1:
                combined[group] = components[0][1]
                continue
            total_deaths = 0.0
            total_population = 0.0
            can_combine = True
            for age_label, rate_value in components:
                death_count = deaths.get((ref_date, row_sex, age_label))
                if death_count is None or rate_value == 0:
                    can_combine = False
                    break
                total_deaths += death_count
                total_population += death_count / rate_value * 1000
            if can_combine and total_population > 0:
                combined[group] = total_deaths / total_population * 1000
            else:
                # Fallback: average component rates when deaths are unavailable.
                combined[group] = sum(value for _, value in components) / len(components)

        total_weight = sum(weights[group] for group in combined)
        if total_weight == 0:
            continue
        rate = (
            sum(weights[group] * value for group, value in combined.items())
            / total_weight
        )
        results.append(
            {"ref_date": ref_date, "sex": row_sex, "value": round(rate, 4)}
        )
    return results


def sex_breakdown(
    rows: list[dict[str, Any]],
    characteristic: str,
    sexes: Sequence[str],
    age_group: str | None = None,
) -> dict[str, Any]:
    """Trajectory summary per sex category for one series.

    Args:
        rows: Tidy rows as produced by :func:`tidy`.
        characteristic: The characteristic to summarise.
        sexes: Sex categories to report, in display order.
        age_group: Restrict to one age group; ``None`` keeps all ages.

    Returns:
        dict: Sex category to :func:`trajectory` result, in the order
        requested; categories absent from the data are omitted.
    """
    breakdown: dict[str, Any] = {}
    for sex in sexes:
        points = series_points(rows, characteristic, age_group=age_group, sex=sex)
        if points:
            breakdown[sex] = trajectory(points)
    return breakdown


def age_group_trends(
    rows: list[dict[str, Any]],
    characteristic: str,
    age_groups: Sequence[str],
    sex: str,
    n_permutations: int = breaks.N_PERMUTATIONS,
) -> dict[str, Any]:
    """Trajectory summary per age group for one series and sex.

    Args:
        rows: Tidy rows as produced by :func:`tidy`.
        characteristic: The characteristic to summarise.
        age_groups: Age-group labels to report, in display order.
        sex: The sex category to hold fixed.
        n_permutations: Permutation count for the break test; the
            age-specific mode lowers this for speed across many groups.

    Returns:
        dict: Age-group label to :func:`trajectory` result, in the order
        requested; groups absent from the data are omitted.
    """
    trends: dict[str, Any] = {}
    for group in age_groups:
        points = series_points(rows, characteristic, age_group=group, sex=sex)
        if points:
            trends[group] = trajectory(points, n_permutations=n_permutations)
    return trends


def region_level(geo: str) -> str:
    """Classify a health-region geography name for a tidy dataset."""
    name = geo.split(",")[0].strip()
    if name.endswith("Health Authority"):
        return "health_authority"
    if name.endswith("Health Service Delivery Area"):
        return "health_service_delivery_area"
    return "province"


def tidy_regions(
    rows: Iterable[dict[str, str]],
    province: str,
    sexes: Sequence[str],
    indicators: Sequence[str] | None = None,
) -> list[dict[str, Any]]:
    """Tidy sub-provincial health-region rows, keeping the geography name."""
    keep = set(indicators) if indicators else None
    tidy_rows: list[dict[str, Any]] = []
    for row in rows:
        geo = row.get("GEO", "")
        name = geo.split(",")[0].strip()
        if province not in geo or name == province:
            continue
        if row.get("Sex") not in sexes:
            continue
        if keep is not None and row.get("Indicators") not in keep:
            continue
        value_raw = row.get("VALUE")
        if not value_raw:
            continue
        value = float(value_raw)
        if value.is_integer():
            value = int(value)
        tidy_rows.append(
            {
                "ref_date": row.get("REF_DATE", ""),
                "region": name,
                "region_level": region_level(geo),
                "sex": row.get("Sex", ""),
                "indicator": row.get("Indicators", ""),
                "cause": row.get("Selected causes of death", ""),
                "characteristic": row.get("Characteristics", ""),
                "value": value,
                "uom": row.get("UOM", ""),
                "status": row.get("STATUS", ""),
            }
        )
    tidy_rows.sort(
        key=lambda r: (r["ref_date"], r["cause"], r["sex"], r["region"])
    )
    return tidy_rows


def dispersion(
    rows: list[dict[str, Any]],
    cause: str,
    characteristic: str,
    sex: str,
    indicator: str = "Mortality",
    level: str = "health_service_delivery_area",
) -> dict[str, Any] | None:
    """Summarise the spread of one cross-sectional indicator across regions.

    Returns the sorted regional values for the most recent reference period,
    with the highest and lowest regions, their ratio, and the range. Only
    regions at ``level`` are compared, so authorities are not double-counted
    alongside the service delivery areas they contain.
    """
    selected = [
        r
        for r in rows
        if r["cause"] == cause
        and r["characteristic"] == characteristic
        and r["sex"] == sex
        and r["indicator"] == indicator
        and r["region_level"] == level
    ]
    if not selected:
        return None
    latest = max(r["ref_date"] for r in selected)
    period = sorted(
        (r for r in selected if r["ref_date"] == latest),
        key=lambda r: r["region"],
    )
    values = [(r["region"], float(r["value"])) for r in period]
    if not values:
        return None
    values.sort(key=lambda item: item[1])
    low_region, low_value = values[0]
    high_region, high_value = values[-1]
    mean = sum(v for _, v in values) / len(values)
    return {
        "ref_date": latest,
        "level": level,
        "n_regions": len(values),
        "regions": [{"region": name, "value": value} for name, value in values],
        "lowest": {"region": low_region, "value": low_value},
        "highest": {"region": high_region, "value": high_value},
        "ratio": round(high_value / low_value, 3) if low_value else None,
        "range": round(high_value - low_value, 3),
        "mean": round(mean, 3),
    }


REGIONAL_TIMESERIES_FIELDS = [
    "ref_date",
    "region",
    "region_level",
    "sex",
    "indicator",
    "age_group",
    "characteristic",
    "value",
    "uom",
    "status",
]


def tidy_regional_timeseries(
    rows: Iterable[dict[str, str]],
    province: str,
    sexes: Sequence[str],
    indicators: Sequence[str] | None = None,
    age_groups: Sequence[str] | None = None,
    characteristics: Sequence[str] | None = None,
) -> list[dict[str, Any]]:
    """Tidy sub-provincial multi-period rows, keeping the province row.

    Unlike :func:`tidy_regions`, the province's own row is kept (labelled
    at province level) so regional trajectories can be compared against
    the provincial series, and each region contributes one row per
    reference period.

    Args:
        rows: Raw rows as read from a WDS table CSV.
        province: Province name; rows whose geography is the province or
            ends with ``", <province>"`` are kept.
        sexes: Sex categories to keep, in display order.
        indicators: Indicator names to keep (from the table's
            ``Indicators`` dimension); ``None`` keeps all.
        age_groups: Age-group labels to keep; ``None`` keeps all.
        characteristics: Characteristic labels to keep; ``None`` keeps all.
    """
    keep_indicators = set(indicators) if indicators else None
    keep_ages = set(age_groups) if age_groups else None
    keep_characteristics = set(characteristics) if characteristics else None
    keep_sexes = set(sexes)
    tidy_rows: list[dict[str, Any]] = []
    for row in rows:
        geo = row.get("GEO", "")
        name = geo.split(",")[0].strip()
        if geo != province and not geo.endswith(f", {province}"):
            continue
        if row.get("Sex") not in keep_sexes:
            continue
        indicator = row.get("Indicators", "")
        if keep_indicators is not None and indicator not in keep_indicators:
            continue
        age_group = row.get("Age group", "")
        if keep_ages is not None and age_group not in keep_ages:
            continue
        characteristic = row.get("Characteristics", "")
        if keep_characteristics is not None and characteristic not in keep_characteristics:
            continue
        value_raw = row.get("VALUE")
        if not value_raw:
            continue
        value = float(value_raw)
        if value.is_integer():
            value = int(value)
        tidy_rows.append(
            {
                "ref_date": row.get("REF_DATE", ""),
                "region": name,
                "region_level": region_level(geo),
                "sex": row.get("Sex", ""),
                "indicator": indicator,
                "age_group": age_group,
                "characteristic": characteristic,
                "value": value,
                "uom": row.get("UOM", ""),
                "status": row.get("STATUS", ""),
            }
        )
    tidy_rows.sort(
        key=lambda r: (
            r["ref_date"],
            r["indicator"],
            r["age_group"],
            r["sex"],
            r["region"],
        )
    )
    return tidy_rows


def _regional_match(
    row: dict[str, Any],
    level: str,
    sex: str,
    indicator: str | None,
    age_group: str | None,
) -> bool:
    # Estimates flagged too unreliable to publish never feed a summary.
    if row.get("status") == "E":
        return False
    if row["region_level"] != level or row["sex"] != sex:
        return False
    if indicator is not None and row["indicator"] != indicator:
        return False
    return not (age_group is not None and row["age_group"] != age_group)


def regional_spread(
    rows: list[dict[str, Any]],
    level: str,
    sex: str,
    indicator: str | None = None,
    age_group: str | None = None,
) -> dict[str, Any]:
    """Spread of one series slice across regions, per reference period.

    Like :func:`dispersion` but for multi-period regional series: returns
    a dict keyed by reference period, each entry holding the sorted
    regional values, the extremes, the ratio, the range, and the mean at
    the given region level. Province rows are never counted.
    """
    by_period: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        if row["region_level"] == "province":
            continue
        if not _regional_match(row, level, sex, indicator, age_group):
            continue
        by_period.setdefault(str(row["ref_date"]), []).append(row)
    spread: dict[str, Any] = {}
    for period, period_rows in sorted(by_period.items()):
        values = sorted(
            ((r["region"], float(r["value"])) for r in period_rows),
            key=lambda item: item[1],
        )
        if not values:
            continue
        low_region, low_value = values[0]
        high_region, high_value = values[-1]
        mean = sum(v for _, v in values) / len(values)
        spread[period] = {
            "n_regions": len(values),
            "regions": [{"region": name, "value": value} for name, value in values],
            "lowest": {"region": low_region, "value": low_value},
            "highest": {"region": high_region, "value": high_value},
            "ratio": round(high_value / low_value, 3) if low_value else None,
            "range": round(high_value - low_value, 3),
            "mean": round(mean, 3),
        }
    return spread


def regional_trajectories(
    rows: list[dict[str, Any]],
    level: str,
    sex: str,
    indicator: str | None = None,
    age_group: str | None = None,
) -> dict[str, Any]:
    """Trajectory summary per region for one slice of a regional series.

    Args:
        rows: Tidy rows as produced by :func:`tidy_regional_timeseries`.
        level: Region level whose regions to summarise.
        sex: The sex category to hold fixed.
        indicator: Indicator name to hold fixed; ``None`` keeps rows with
            no indicator dimension.
        age_group: Age group to hold fixed; ``None`` keeps all.

    Returns:
        dict: Region name to :func:`trajectory` result, in sorted order;
        regions absent from the data are omitted. Pooled multi-year
        periods usually give five points, so the trajectory carries the
        overall slope and the stationarity verdict (normally
        ``undetermined``), not dated regimes.
    """
    by_region: dict[str, list[tuple[int, float]]] = {}
    for row in rows:
        if not _regional_match(row, level, sex, indicator, age_group):
            continue
        year = int(str(row["ref_date"])[:4])
        by_region.setdefault(row["region"], []).append((year, float(row["value"])))
    return {
        region: trajectory(points) for region, points in sorted(by_region.items())
    }


def build_regional_timeseries(spec: dict[str, Any]) -> dict[str, Any]:
    """Build a sub-provincial multi-period regional indicator.

    Unlike the cross-section mode, each region contributes a row per
    reference period and gets a trajectory summary; unlike the provincial
    time-series modes, the periods are pooled averages (two- or
    three-year), so regime dating is left to the stationarity machinery,
    which reports ``undetermined`` when the series is too short.

    The summary JSON holds, for every series slice (each indicator and
    age group at the headline sex), the across-region spread per period
    and the per-region trajectories, at every region level present plus
    the province.
    """
    table_id = spec["source_table"]
    zip_url = wds_zip_url(wds_download_json(spec["source_key"], table_id=table_id))
    rows = iter_table_rows(fetch_wds_zip(zip_url), table_id)
    sexes: list[str] = list(spec.get("sexes") or ["Both sexes"])
    tidy_rows = tidy_regional_timeseries(
        rows,
        spec["province"],
        sexes,
        indicators=spec.get("indicators"),
        age_groups=spec.get("age_groups"),
        characteristics=spec.get("characteristics"),
    )
    if not tidy_rows:
        raise IndicatorError("regional time-series selected no rows")
    output = spec["output"]
    output.parent.mkdir(parents=True, exist_ok=True)
    with output.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=REGIONAL_TIMESERIES_FIELDS)
        writer.writeheader()
        writer.writerows(tidy_rows)

    headline_sex = spec.get("headline_sex", sexes[0])
    levels = sorted({r["region_level"] for r in tidy_rows} - {"province"})
    ages: list[str | None] = list(spec.get("age_groups") or [None])
    slices: list[dict[str, Any]] = []
    for indicator in spec.get("indicators") or [None]:
        for age_group in ages:
            slices.append({"indicator": indicator, "age_group": age_group})

    series = [
        {
            **key,
            "sex": headline_sex,
            "spread": {
                level: regional_spread(
                    tidy_rows,
                    level,
                    headline_sex,
                    indicator=key["indicator"],
                    age_group=key["age_group"],
                )
                for level in levels
            },
            "trajectories": {
                level: regional_trajectories(
                    tidy_rows,
                    level,
                    headline_sex,
                    indicator=key["indicator"],
                    age_group=key["age_group"],
                )
                for level in [*levels, "province"]
            },
        }
        for key in slices
    ]

    summary: dict[str, Any] = {
        "source": spec["title"],
        "source_table": spec["source_table"],
        "reference_periods": sorted({str(r["ref_date"]) for r in tidy_rows}),
        "sexes": sexes,
        "headline_sex": headline_sex,
        "levels": levels,
        "indicators": spec.get("indicators", []),
        "age_groups": spec.get("age_groups", []),
        "series": series,
    }
    summary_path = output.with_name(output.stem + "_summary.json")
    summary_path.write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    return {
        "indicator": spec["source_table"],
        "rows": len(tidy_rows),
        "output": output,
        "summary": summary_path,
    }


def build_cross_section(spec: dict[str, Any]) -> dict[str, Any]:
    """Build a sub-provincial cross-sectional indicator.

    Unlike the time-series indicators this does not run regime tests: the
    source is published as overlapping three-year averages, so the value it
    adds is the spread across regions in a single period, not a trajectory.
    """
    table_id = spec["source_table"]
    zip_url = wds_zip_url(wds_download_json(spec["source_key"], table_id=table_id))
    rows = iter_table_rows(fetch_wds_zip(zip_url), table_id)
    sexes: list[str] = list(spec.get("sexes") or ["Both sexes"])
    tidy_rows = tidy_regions(
        rows, spec["province"], sexes, indicators=spec.get("indicators")
    )
    if not tidy_rows:
        raise IndicatorError("cross-section selected no rows")
    output = spec["output"]
    output.parent.mkdir(parents=True, exist_ok=True)
    with output.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=REGION_FIELDS)
        writer.writeheader()
        writer.writerows(tidy_rows)

    summary: dict[str, Any] = {
        "source": spec["title"],
        "reference_periods": sorted({r["ref_date"] for r in tidy_rows}),
        "causes": spec.get("causes", []),
        "sexes": sexes,
        "level": "health_service_delivery_area",
    }
    main_indicator = (spec.get("indicators") or ["Mortality"])[0]
    for cause in spec.get("causes", []):
        summary.setdefault("dispersion", {})[cause] = {
            sex: dispersion(
                tidy_rows,
                cause,
                spec["trajectory_characteristic"],
                sex,
                indicator=main_indicator,
                level="health_service_delivery_area",
            )
            for sex in sexes
        }
    summary_path = output.with_name(output.stem + "_dispersion.json")
    summary_path.write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")

    return {
        "indicator": spec["source_table"],
        "rows": len(tidy_rows),
        "output": output,
        "dispersion": summary_path,
    }


def build_age_specific(spec: dict[str, Any]) -> dict[str, Any]:
    """Build age-specific trajectories for a time-series indicator.

    The source already carries every age group; this mode tidies them all
    and summarises each age group by sex, so the report can show whether
    the same regime appears at every age or only at some. No separate tidy
    CSV is published, because the all-ages indicator already publishes the
    same table; this mode adds only the per-age trend summary.
    """
    table_id = spec["source_table"]
    dimensions = spec.get("dimensions")
    zip_url = wds_zip_url(wds_download_json(spec["source_key"], table_id=table_id))
    rows = iter_table_rows(fetch_wds_zip(zip_url), table_id)
    chosen = select_rows(
        rows,
        spec["geo"],
        age_group=None,
        sex=None,
        dimensions=dimensions,
        filters=spec.get("filters"),
    )
    tidy_rows = tidy(chosen, dimensions=dimensions, measure=spec.get("measure"))
    if not tidy_rows:
        raise IndicatorError("age-specific selected no rows")

    sexes: list[str] = list(spec.get("sexes") or ["Both sexes"])
    groups: list[str] = list(spec.get("age_groups") or [])
    characteristic = spec["trajectory_characteristic"]
    n_permutations = spec.get("n_permutations", breaks.N_PERMUTATIONS)
    breakdown = {
        sex: age_group_trends(
            tidy_rows, characteristic, groups, sex, n_permutations=n_permutations
        )
        for sex in sexes
    }
    output = spec["output"]
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(breakdown, indent=2) + "\n", encoding="utf-8")
    return {
        "indicator": spec["source_table"],
        "rows": len(tidy_rows),
        "output": output,
    }


def build(key: str) -> dict[str, Any]:
    if key not in INDICATORS:
        raise IndicatorError(f"unknown indicator: {key}")
    spec = INDICATORS[key]
    if spec.get("mode") == "cross_section":
        return build_cross_section(spec)
    if spec.get("mode") == "age_specific":
        return build_age_specific(spec)
    if spec.get("mode") == "regional_timeseries":
        return build_regional_timeseries(spec)
    sexes: list[str] = list(spec.get("sexes") or [spec.get("sex")])
    dimensions = spec.get("dimensions")
    table_id = spec["source_table"]
    zip_url = wds_zip_url(
        wds_download_json(spec["source_key"], table_id=table_id)
    )
    rows = iter_table_rows(fetch_wds_zip(zip_url), table_id)
    chosen = select_rows(
        rows,
        spec["geo"],
        spec.get("age_group"),
        sex=None,
        dimensions=dimensions,
        filters=spec.get("filters"),
    )
    tidy_rows = tidy(chosen, dimensions=dimensions, measure=spec.get("measure"))
    if not tidy_rows:
        raise IndicatorError(f"indicator {key} selected no rows")
    output = write_published(tidy_rows, spec["output"])

    standardised: list[dict[str, Any]] = []
    standardised_path = None
    if spec.get("standard_population"):
        weights = load_standard_population(spec["standard_population"])
        characteristic = spec["trajectory_characteristic"]
        for sex in sexes:
            standardised.extend(
                age_standardise(tidy_rows, characteristic, weights, sex=sex)
            )
        standardised_path = spec["output"].with_name(
            spec["output"].stem + "_age_standardised.csv"
        )
        with standardised_path.open("w", newline="", encoding="utf-8") as handle:
            writer = csv.DictWriter(handle, fieldnames=STANDARD_FIELDS)
            writer.writeheader()
            for record in standardised:
                writer.writerow(
                    {
                        "ref_date": record["ref_date"],
                        "sex": record["sex"],
                        "characteristic": (
                            f"Age-standardised {spec['trajectory_characteristic'].lower()}"
                        ),
                        "value": record["value"],
                        "uom": "per 1,000 population",
                        "standard": spec["standard_name"],
                    }
                )

    standardised_trend_path = None
    by_sex_trend_path = None
    trend_path = None
    headline_sex = sexes[0]
    if spec.get("trajectory_characteristic"):
        characteristic = spec["trajectory_characteristic"]

        headline_asr = [r for r in standardised if r["sex"] == headline_sex]
        if headline_asr:
            standardised_points = [
                (int(str(record["ref_date"])[:4]), float(record["value"]))
                for record in headline_asr
            ]
            standardised_trend = trajectory(standardised_points)
            standardised_trend["series"] = (
                f"Age-standardised {characteristic.lower()}"
            )
            standardised_trend["sex"] = headline_sex
            standardised_trend_path = standardised_path.with_name(
                standardised_path.stem + "_trend.json"
            )
            standardised_trend_path.write_text(
                json.dumps(standardised_trend, indent=2) + "\n", encoding="utf-8"
            )

        points = series_points(
            tidy_rows,
            characteristic,
            age_group=spec.get("all_ages"),
            sex=headline_sex,
        )
        if points:
            trend = trajectory(points)
            trend["series"] = characteristic
            trend["sex"] = headline_sex
            trend_path = spec["output"].with_name(spec["output"].stem + "_trend.json")
            trend_path.write_text(
                json.dumps(trend, indent=2) + "\n", encoding="utf-8"
            )

        breakdown: dict[str, Any] = {
            spec.get("breakdown_label", "levels"): sex_breakdown(
                tidy_rows,
                characteristic,
                sexes,
                age_group=spec.get("all_ages"),
            ),
        }
        if standardised:
            standardised_breakdown: dict[str, Any] = {}
            for sex in sexes:
                sex_points = [
                    (int(str(record["ref_date"])[:4]), float(record["value"]))
                    for record in standardised
                    if record["sex"] == sex
                ]
                if sex_points:
                    standardised_breakdown[sex] = trajectory(sex_points)
            breakdown["age_standardised"] = standardised_breakdown
        by_sex_trend_path = spec["output"].with_name(
            spec["output"].stem + "_by_sex_trend.json"
        )
        by_sex_trend_path.write_text(
            json.dumps(breakdown, indent=2) + "\n", encoding="utf-8"
        )

    return {
        "indicator": key,
        "rows": len(tidy_rows),
        "output": output,
        "standardised": standardised_path,
        "standardised_trend": standardised_trend_path,
        "trend": trend_path,
        "by_sex_trend": by_sex_trend_path,
    }
