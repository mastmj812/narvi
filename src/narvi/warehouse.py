"""Narvi warehouse data layer (Phase 4, §7) — sources real numbers from the
oilgas warehouse to feed the pure-geometry core.

This module is the ONLY part of narvi that talks to PostgreSQL. The geometry
core (parcel / placement / generate) stays DB-free and unit-testable; this layer
turns hand-typed scenario inputs into data-driven ones:

  * landing TVD per `formation_blueox` from offset wells in the AOI (median +
    spread + a multimodality flag that warns when one bench code is hiding two
    distinct landing targets),
  * a ready-to-use `Zone` list for `generate_wine_rack`, and
  * the section-grid azimuth, derived from the actual lateral bearings of nearby
    horizontal wells (the ground truth for how operators align to the survey
    grid) — more robust than the parcel's own long axis on irregular DSUs.

Connection mirrors engineering_db/etl/db.py: env-var credentials from a
gitignored `.env`, with Supabase session settings (statement_timeout=0,
search_path including `extensions` so PostGIS resolves).

Landing TVD = `curated.wells_enriched.tvd_ft`; the bench code is the
TVD-corrected `formation_blueox` (see [[formation-blueox-crosswalk]]). Geometry
filtering uses `wellstick_geom` (SRID 4326) against the AOI as a geography so the
buffer is a true metric distance.
"""

from __future__ import annotations

import math
import os
from dataclasses import dataclass

import psycopg
from dotenv import load_dotenv
from pyproj import CRS, Transformer
from shapely import wkt as shp_wkt
from shapely.geometry import LineString
from shapely.geometry.base import BaseGeometry
from shapely.ops import transform as shp_transform

from .parcel import WORK_EPSG
from .placement import dominant_azimuth, gunbarrel_offset_ft
from .records import FT_PER_M, InventoryWell, Leg, Turn, Zone

load_dotenv(os.path.join(os.path.dirname(__file__), "..", "..", ".env"))

# Two distinct landing targets sharing one formation_blueox code is the thing
# the multimodality flag exists to catch. A real bench-to-bench gap is a few
# hundred feet (e.g. WCA_1 vs WCA_2 ~200 ft); 300 ft between two well-populated
# clusters is a confident "this code spans two targets, split the wine-rack".
_BIMODAL_GAP_FT = 300.0
_BIMODAL_MIN_FRAC = 0.20   # each cluster must hold >= 20% of the wells

# Permit-depth de-weighting (mirrors curated.formation_blueox_tvd, sql/23): a TVD
# that is an exact multiple of 100 ft (12,000 / 11,500 / 10,600 ...) is almost
# always a permit/plan depth carried forward, not a measured landing. Such round
# depths skew the median and — clustered at a round number like 13,000 — fake a
# second mode. We drop them from the stats AS LONG AS enough real-depth wells
# remain; below that floor the bench is too permit-contaminated to filter, so we
# fall back to all wells and flag it instead of silently trusting round numbers.
_PERMIT_MIN_REAL = 3       # keep real-depth stats only if >= this many remain

# Section-grid azimuth from offset laterals. Wells in a development block are
# drilled parallel to the survey grid, so their lateral bearings are a tight,
# coherent population — UNLESS the AOI straddles two survey blocks with different
# grid rotations, in which case the bearings scatter. Coherence R (mean resultant
# length, 0..1) measures that tightness; below the floor we don't trust a single
# grid azimuth and fall back to the parcel's own long axis.
_AZIMUTH_MIN_COHERENCE = 0.85
_AZIMUTH_MIN_WELLS = 3
_AZIMUTH_MIN_LATERAL_M = 500.0   # ignore near-coincident LP/BHL (vertical/sidetrack noise)


_SESSION_SETTINGS: tuple[str, ...] = (
    "SET statement_timeout = 0",
    "SET search_path TO public, extensions",
)

# parcel work CRS (UTM 13N, metres) -> WGS84 lon/lat for the spatial filter
_to_wgs = Transformer.from_crs(
    CRS.from_epsg(WORK_EPSG), CRS.from_epsg(4326), always_xy=True
).transform
# WGS84 lon/lat -> work CRS, for building leg geometry from warehouse points
_to_work = Transformer.from_crs(
    CRS.from_epsg(4326), CRS.from_epsg(WORK_EPSG), always_xy=True
).transform


def _required_env(name: str) -> str:
    value = os.getenv(name)
    if not value:
        raise RuntimeError(f"Required environment variable {name!r} is not set")
    return value


def _db_kwargs() -> dict[str, str]:
    return {
        "host": _required_env("DB_HOST"),
        "port": os.getenv("DB_PORT", "6543"),
        "dbname": _required_env("DB_NAME"),
        "user": _required_env("DB_USER"),
        "password": os.getenv("DB_PASSWORD", ""),
        "sslmode": os.getenv("DB_SSLMODE", "prefer"),
        "connect_timeout": os.getenv("DB_CONNECT_TIMEOUT", "30"),
        # Apply session GUCs as startup options rather than a per-session SET: on the
        # transaction pooler (6543) a mid-session `SET` doesn't persist across the
        # multiplexed server connection, so statement_timeout/search_path must ride
        # the startup packet. Harmless on session mode too.
        "options": "-c statement_timeout=0 -c search_path=public,extensions",
        "keepalives": "1",
        "keepalives_idle": "30",
        "keepalives_interval": "10",
        "keepalives_count": "5",
    }


def db_conninfo() -> str:
    """psycopg conninfo string for building a ConnectionPool (backend/app/db.py)."""
    return psycopg.conninfo.make_conninfo(**_db_kwargs())


def apply_session_settings(conn: psycopg.Connection) -> None:
    """Supabase-friendly session settings; pool `configure` hook + get_connection."""
    with conn.cursor() as cur:
        for stmt in _SESSION_SETTINGS:
            cur.execute(stmt)
    conn.commit()


def get_connection() -> psycopg.Connection:
    """Open a psycopg (v3) connection with Supabase-friendly session settings."""
    # prepare_threshold=None: server-side prepared statements don't survive a
    # pooled-backend switch on the transaction pooler (6543). Passed here, not
    # in _db_kwargs(), because it's a psycopg connect kwarg, not a conninfo
    # param (db_conninfo/make_conninfo would reject it); the ConnectionPool in
    # backend/app/db.py sets the same via its kwargs.
    conn = psycopg.connect(**_db_kwargs(), prepare_threshold=None)
    apply_session_settings(conn)
    return conn


def parcel_to_ewkt_4326(parcel: BaseGeometry) -> str:
    """Project a work-CRS (UTM 13N) parcel to a WGS84 EWKT string for the AOI
    filter. `ST_GeogFromText` accepts the `SRID=4326;...` prefix."""
    wgs = shp_transform(lambda x, y, z=None: _to_wgs(x, y), parcel)
    return f"SRID=4326;{wgs.wkt}"


@dataclass
class LandingTvdStats:
    """Landing-TVD summary for one formation_blueox in an AOI (+ buffer)."""

    formation: str
    wells: int                      # total horizontal wells found in the AOI
    wells_used: int                 # wells the stats are computed on (real-depth)
    permit_round_dropped: int       # round-100 (permit) depths excluded from stats
    permit_contaminated: bool       # too few real depths to filter -> stats use all
    median_tvd_ft: float | None
    p10_tvd_ft: float | None        # shallow tail (10th pct)
    p90_tvd_ft: float | None        # deep tail (90th pct)
    spread_ft: float | None         # p90 - p10
    multimodal: bool                # one code, two distinct landing targets?
    modes_ft: list[float]           # cluster medians when multimodal (else [median])
    note: str = ""


def _split_bimodal(vals: list[float]) -> tuple[bool, list[float]]:
    """Detect a two-target landing-TVD population via the largest interior gap.

    Sort the TVDs; the widest gap between consecutive values is the natural
    split. If that gap clears `_BIMODAL_GAP_FT` AND both sides hold at least
    `_BIMODAL_MIN_FRAC` of the wells, call it bimodal and return each cluster's
    median. This is deliberately conservative — it fires only on a clean,
    well-populated separation, not on a long unimodal tail."""
    n = len(vals)
    if n < 6:  # too few wells to trust a split
        return False, ([_median(vals)] if vals else [])

    s = sorted(vals)
    best_gap, best_i = -1.0, -1
    for i in range(n - 1):
        gap = s[i + 1] - s[i]
        if gap > best_gap:
            best_gap, best_i = gap, i

    lo, hi = s[: best_i + 1], s[best_i + 1:]
    enough = min(len(lo), len(hi)) >= max(2, round(_BIMODAL_MIN_FRAC * n))
    if best_gap >= _BIMODAL_GAP_FT and enough:
        return True, [_median(lo), _median(hi)]
    return False, [_median(s)]


def _median(vals: list[float]) -> float:
    s = sorted(vals)
    n = len(s)
    mid = n // 2
    return s[mid] if n % 2 else (s[mid - 1] + s[mid]) / 2.0


def _percentile(vals: list[float], q: float) -> float:
    """Linear-interpolated percentile (q in [0,1]); matches numpy's default."""
    s = sorted(vals)
    if len(s) == 1:
        return s[0]
    pos = q * (len(s) - 1)
    lo = int(pos)
    frac = pos - lo
    hi = min(lo + 1, len(s) - 1)
    return s[lo] + (s[hi] - s[lo]) * frac


def landing_tvd_stats(
    conn: psycopg.Connection,
    parcel: BaseGeometry,
    formation: str,
    buffer_ft: float = 5280.0,
) -> LandingTvdStats:
    """Median landing TVD for one `formation_blueox` from PRODUCING horizontal
    offset wells whose lateral stick lies within `buffer_ft` of the AOI.

    Producers only (first_production_date set, the same predicate as the PDP
    inventory): permits, cancelled permits and DUCs carry planned — often
    round-100 — depths, not landings. A cancelled-permit program once set a
    unit's WCC median to 13,000 ft on 22 permits vs 1 producer at 12,653.

    The parcel is a work-CRS (UTM 13N) geometry from the geometry core; it's
    projected to 4326 here. Default buffer is one mile — wide enough to catch
    section-offset control, tight enough to stay on-structure."""
    aoi = parcel_to_ewkt_4326(parcel)
    buffer_m = buffer_ft / FT_PER_M
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT w.tvd_ft::float
            FROM curated.wells_enriched w
            WHERE w.is_horizontal
              AND w.formation_blueox = %(formation)s
              AND w.tvd_ft IS NOT NULL
              AND w.tvd_ft > 0
              AND w.first_production_date IS NOT NULL
              AND w.wellstick_geom IS NOT NULL
              AND ST_DWithin(
                    w.wellstick_geom::geography,
                    ST_GeogFromText(%(aoi)s),
                    %(buffer_m)s)
            """,
            {"formation": formation, "aoi": aoi, "buffer_m": buffer_m},
        )
        vals = [row[0] for row in cur.fetchall()]

    if not vals:
        return LandingTvdStats(
            formation=formation, wells=0, wells_used=0, permit_round_dropped=0,
            permit_contaminated=False, median_tvd_ft=None,
            p10_tvd_ft=None, p90_tvd_ft=None, spread_ft=None,
            multimodal=False, modes_ft=[],
            note=f"no horizontal {formation} wells within {buffer_ft:.0f} ft of the AOI",
        )

    # Drop permit-round (x100) depths from the stats when enough real depths remain;
    # otherwise the bench is too permit-contaminated to filter -> use all + flag it.
    real = [v for v in vals if v % 100 != 0]
    n_permit = len(vals) - len(real)
    if len(real) >= _PERMIT_MIN_REAL:
        stat_vals, contaminated, dropped = real, False, n_permit
    else:
        stat_vals, contaminated, dropped = vals, n_permit > 0, 0

    med = _median(stat_vals)
    p10 = _percentile(stat_vals, 0.10)
    p90 = _percentile(stat_vals, 0.90)
    multimodal, modes = _split_bimodal(stat_vals)
    note = (f"{len(stat_vals)} {formation} wells; median {med:,.0f} ft "
            f"(P10 {p10:,.0f} / P90 {p90:,.0f}, spread {p90 - p10:,.0f} ft)")
    if dropped:
        note += f"  [dropped {dropped} permit-round depth{'s' if dropped != 1 else ''}]"
    if contaminated:
        note += (f"  [PERMIT-CONTAMINATED: {n_permit}/{len(vals)} round-100 depths, only "
                 f"{len(real)} real -> median is low-confidence]")
    if multimodal:
        note += (f"  [BIMODAL: 2 landing targets ~{modes[0]:,.0f} & {modes[1]:,.0f} ft — "
                 f"consider splitting this bench in the wine-rack]")
    return LandingTvdStats(
        formation=formation, wells=len(vals), wells_used=len(stat_vals),
        permit_round_dropped=dropped, permit_contaminated=contaminated,
        median_tvd_ft=round(med, 1),
        p10_tvd_ft=round(p10, 1), p90_tvd_ft=round(p90, 1),
        spread_ft=round(p90 - p10, 1),
        multimodal=multimodal, modes_ft=[round(m, 1) for m in modes], note=note,
    )


def zones_from_warehouse(
    conn: psycopg.Connection,
    parcel: BaseGeometry,
    formations: list[str],
    buffer_ft: float = 5280.0,
    split_multimodal: bool = False,
    min_wells: int = 3,
) -> tuple[list[Zone], list[LandingTvdStats]]:
    """Build a `Zone` list (formation + sourced median landing TVD) for
    `generate_wine_rack`, one per requested `formation_blueox`. Benches with
    fewer than `min_wells` offset wells (too little control to trust the TVD) or
    no control at all are dropped — and surfaced in the returned stats so the gap
    is visible rather than silent.

    When `split_multimodal` is True, a bench flagged as bimodal is emitted as
    two zones (`CODE`, `CODE_b`) at each cluster's median TVD — so a single code
    masking two real targets still racks two benches."""
    zones: list[Zone] = []
    stats: list[LandingTvdStats] = []
    for f in formations:
        st = landing_tvd_stats(conn, parcel, f, buffer_ft)
        # gate on real-depth control (wells_used), not the raw count, so a bench
        # propped up by permit-round depths doesn't sneak past the guard
        if st.median_tvd_ft is not None and st.wells_used < min_wells:
            st.note += f"  [thin control: {st.wells_used} < {min_wells} real-depth wells -> bench dropped]"
        stats.append(st)
        if st.median_tvd_ft is None or st.wells_used < min_wells:
            continue
        if split_multimodal and st.multimodal and len(st.modes_ft) == 2:
            zones.append(Zone(formation=f, target_tvd_ft=st.modes_ft[0]))
            zones.append(Zone(formation=f"{f}_b", target_tvd_ft=st.modes_ft[1]))
        else:
            zones.append(Zone(formation=f, target_tvd_ft=st.median_tvd_ft))
    zones.sort(key=lambda z: z.target_tvd_ft)
    return zones, stats


def axial_mean_deg(bearings: list[float]) -> tuple[float | None, float]:
    """Axial circular mean of compass bearings (degrees): a lateral and its
    reverse describe the same line, so the angles are DOUBLED before averaging
    (10° and 190° reinforce) and the mean is folded back to [0, 180). Returns
    (mean, R) where R is the mean resultant length in [0, 1] — the coherence of
    the population (bimodal bearings -> low R and a mean that may lie between
    the modes, a direction nothing actually drills). (None, 0.0) when empty."""
    n = len(bearings)
    if not n:
        return None, 0.0
    s = sum(math.sin(math.radians(2 * b)) for b in bearings) / n
    c = sum(math.cos(math.radians(2 * b)) for b in bearings) / n
    r = math.hypot(s, c)
    az = (math.degrees(math.atan2(s, c)) / 2.0) % 180.0
    return az, r


@dataclass
class AzimuthStats:
    """Section-grid azimuth from offset laterals in an AOI (+ buffer)."""

    wells: int
    azimuth_deg: float | None   # axial bearing folded to [0, 180); None if no control
    coherence: float            # mean resultant length R in [0,1] (grid tightness)
    circ_std_deg: float | None  # circular std of the (axial) bearings, degrees
    confident: bool             # coherence >= floor AND enough wells
    note: str = ""


def lateral_azimuth_stats(
    conn: psycopg.Connection,
    parcel: BaseGeometry,
    buffer_ft: float = 5280.0,
    formation: str | None = None,
) -> AzimuthStats:
    """Dominant lateral azimuth of horizontal wells whose stick lies within
    `buffer_ft` of the AOI, from each well's landing-point -> bottom-hole bearing
    (the producing-leg direction). This is the operative survey-grid azimuth.

    Azimuth is AXIAL — a lateral and its reverse describe the same grid line — so
    the average is a circular mean of the DOUBLED angles, folded back to
    [0, 180). The mean resultant length R is reported as `coherence`: ~1 means a
    tight, single-grid block; a low value means the AOI straddles survey blocks
    with different rotations (don't trust one azimuth). `formation` is normally
    left None — the grid doesn't change by bench, so all benches maximise the
    sample."""
    aoi = parcel_to_ewkt_4326(parcel)
    buffer_m = buffer_ft / FT_PER_M
    clauses = [
        "w.is_horizontal",
        "w.landing_point_lat IS NOT NULL", "w.landing_point_lon IS NOT NULL",
        "w.bhl_lat IS NOT NULL", "w.bhl_lon IS NOT NULL",
        "w.wellstick_geom IS NOT NULL",
        "ST_DWithin(w.wellstick_geom::geography, ST_GeogFromText(%(aoi)s), %(buffer_m)s)",
        # require a real lateral (LP and BHL far enough apart for a meaningful bearing)
        "ST_Distance(ST_SetSRID(ST_MakePoint(w.landing_point_lon, w.landing_point_lat),4326)::geography,"
        " ST_SetSRID(ST_MakePoint(w.bhl_lon, w.bhl_lat),4326)::geography) >= %(min_lat_m)s",
    ]
    params: dict = {"aoi": aoi, "buffer_m": buffer_m, "min_lat_m": _AZIMUTH_MIN_LATERAL_M}
    if formation is not None:
        clauses.append("w.formation_blueox = %(formation)s")
        params["formation"] = formation
    with conn.cursor() as cur:
        cur.execute(
            "SELECT degrees(ST_Azimuth("
            "  ST_SetSRID(ST_MakePoint(w.landing_point_lon, w.landing_point_lat),4326)::geography,"
            "  ST_SetSRID(ST_MakePoint(w.bhl_lon, w.bhl_lat),4326)::geography))::float "
            "FROM curated.wells_enriched w WHERE " + " AND ".join(clauses),
            params,
        )
        bearings = [row[0] for row in cur.fetchall() if row[0] is not None]

    n = len(bearings)
    if n == 0:
        return AzimuthStats(wells=0, azimuth_deg=None, coherence=0.0, circ_std_deg=None,
                            confident=False,
                            note=f"no horizontal laterals within {buffer_ft:.0f} ft of the AOI")

    az, R = axial_mean_deg(bearings)                       # folded to [0,180)
    assert az is not None                                  # n > 0 checked above
    # circular std (Mardia) on the axial scale, reported in real (halved) degrees
    circ_std = math.degrees(math.sqrt(-2.0 * math.log(R))) / 2.0 if R > 1e-9 else None
    confident = n >= _AZIMUTH_MIN_WELLS and R >= _AZIMUTH_MIN_COHERENCE
    note = (f"{n} laterals; grid azimuth {az:.1f}° "
            f"(coherence {R:.2f}"
            + (f", circ-std {circ_std:.1f}°" if circ_std is not None else "") + ")")
    if not confident:
        note += (f"  [LOW COHERENCE < {_AZIMUTH_MIN_COHERENCE:.2f} — likely straddling survey "
                 f"blocks; fall back to the parcel long axis]" if n >= _AZIMUTH_MIN_WELLS
                 else f"  [only {n} laterals — too few to trust]")
    return AzimuthStats(wells=n, azimuth_deg=round(az, 1), coherence=round(R, 3),
                        circ_std_deg=round(circ_std, 1) if circ_std is not None else None,
                        confident=confident, note=note)


def section_azimuth(
    conn: psycopg.Connection,
    parcel: BaseGeometry,
    buffer_ft: float = 5280.0,
) -> float | None:
    """Convenience: the offset-well grid azimuth if it's confident, else None
    (so the caller falls back to the geometry core's parcel-long-axis default)."""
    st = lateral_azimuth_stats(conn, parcel, buffer_ft)
    return st.azimuth_deg if st.confident else None


@dataclass
class BenchInfo:
    """A developable bench discovered in/around a parcel, with evidence."""

    formation: str                  # formation_blueox code
    median_tvd_ft: float | None
    n_pdp: int                      # producing wells (proven; -> anduin TC route)
    n_pud: int                      # legacy (Novi PUD sticks): always 0 since BOX sticks
    n_res: int                      # legacy (Novi RES sticks): always 0 since BOX sticks
    suggested_spacing_ft: float | None   # the in-unit BOX sticks' planned spacing
    note: str = ""
    # BOX sticks in this bench with offset support (pdp_count_3mi > 0). None
    # where not computed (the dev-benches menu). Kept after `note` so existing
    # positional BenchInfo(...) constructions are unaffected.
    n_supported: int | None = None
    # deal depth-window verdict (apply_depth_window): False = bench median TVD
    # falls outside the engineer-entered window (SOFT flag — display + default-
    # off seeding only, never a removal); None = no window supplied. Appended
    # after n_supported per the same positional-construction rule.
    depth_allowed: bool | None = None
    # position in the basin's stratigraphic column (0 = shallowest; STRAT_COLUMN).
    # None = not a column code (OTHER, unit-only oddities) -> sorts after.
    strat_rank: int | None = None
    # where median_tvd_ft came from (available_benches tiers). tvd_local=False
    # means the estimate reached beyond the 1-mi ring (the nearest producers or
    # BOX sticks) — usable, but say so.
    tvd_basis: str | None = None
    tvd_local: bool | None = None
    # adoptable BOX sticks (engineering_db box.location_stick, record set,
    # counts as inventory). Appended last per the positional-construction rule.
    n_box: int = 0
    # adopted BOX sticks of this bench the BOX flow-unit screen flags
    # (apply_flow_screen). 0 in the dev menu (ring counts are not the unit's).
    n_flow: int = 0


# Stratigraphic columns, shallow -> deep, in formation_blueox codes. The bench
# menu always lists the WHOLE column for the parcel's basin — the generator's
# job is placing sticks where there are none (a bench with no BOX sticks nearby
# is exactly when you need it), so local evidence must not decide which benches
# exist. Mirrors anduin frontend/src/map/formations.ts BASIN_CODES (OTHER
# dropped: not a bench) — change both or neither.
STRAT_COLUMN: dict[str, list[str]] = {
    "delaware": [
        "AVA_0", "AVA_1", "AVA_2",
        "BS1_S", "BS2_C", "BS2_S", "BS3_C", "BS3_S",
        "WCXY", "WCA_1", "WCA_2", "WCB_1", "WCB_2", "WCC", "WCD",
        "STRN", "BRNT", "MISS", "WDFD",
    ],
    "midland": [
        "US", "MS", "JM", "LSSH", "DEAN",
        "WCA_1", "WCB_1", "WCB_2", "WCC", "WCD",
        "STRN", "BRNT", "MRMC", "MISS", "WDFD",
    ],
    "cbp": [
        "MS", "LSSH", "DEAN",
        "BS1_S", "BS2_C", "BS2_S",
        "WCB_1", "WCB_2",
        "STRN", "MISS", "BRNT", "WDFD",
    ],
}
DEFAULT_BASIN = "delaware"          # narvi is Delaware-first; used when no wells nearby

# Bench TVD estimate tiers (available_benches). Fewer than this many ring
# producers is labelled thin (still used — same precedence as before). Benches
# with nothing in the ring take the nearest N producers within the far radius,
# then the nearest N BOX sticks (a BOX target TVD may come from a grid rung).
_TVD_LOCAL_MIN_WELLS = 3
_TVD_NEAREST_N = 10
_TVD_FAR_M = 16093.0                # 10 mi
_BASIN_LOOKUP_M = 8047.0            # 5 mi, modal basin_blueox of nearby wells


def apply_depth_window(
    benches: list[BenchInfo],
    min_depth_ft: float | None,
    max_depth_ft: float | None,
) -> None:
    """Flag benches outside the deal's depth window (ft TVD from surface).

    The window is the ENGINEER'S number (typed after log correlation), never a
    value parsed from the land file — declared depths are often stratigraphic
    equivalents of a reference log miles away (Toucan: declared 9,515' vs
    ~9,950' correlated). Soft by design: out-of-window benches get
    depth_allowed=False and a reason note but are never dropped; enabling one
    in the app is the override. Benches with no median TVD stay None (nothing
    to compare)."""
    if min_depth_ft is None and max_depth_ft is None:
        return
    lo = min_depth_ft if min_depth_ft is not None else float("-inf")
    hi = max_depth_ft if max_depth_ft is not None else float("inf")
    # plain ASCII hyphen: these notes persist into jsonb and surface in consoles
    # and exports where an en dash mangles under cp1252
    span = (f"{min_depth_ft:,.0f}" if min_depth_ft is not None else "surface",
            f"{max_depth_ft:,.0f} ft" if max_depth_ft is not None else "open")
    for b in benches:
        if b.median_tvd_ft is None:
            continue
        b.depth_allowed = lo <= b.median_tvd_ft <= hi
        if not b.depth_allowed:
            reason = f"outside deal depth window {span[0]}-{span[1]} TVD"
            b.note = f"{b.note}; {reason}" if b.note else reason


def _plural(n: int, noun: str) -> str:
    return f"{n} {noun}" + ("" if n == 1 else "s")


def _strat_sort_key(b: BenchInfo) -> tuple[float, float]:
    """Column order first; off-column codes after, by TVD."""
    return (b.strat_rank if b.strat_rank is not None else 1e9,
            b.median_tvd_ft if b.median_tvd_ft is not None else 1e9)


# Nearest-offset TVD tiers for available_benches: up to %(n)s offsets per bench
# within %(far)s metres, nearest first (distance to the parcel; 0 inside it).
_NEAREST_PRODUCER_TVD_SQL = """
    SELECT fb, tvd, d FROM (
        SELECT formation_blueox AS fb, tvd_ft AS tvd,
               ST_Distance(wellstick_geom::geography, ST_GeogFromText(%(aoi)s)) AS d,
               row_number() OVER (
                   PARTITION BY formation_blueox
                   ORDER BY ST_Distance(wellstick_geom::geography,
                                        ST_GeogFromText(%(aoi)s))) AS rn
        FROM curated.wells_enriched
        WHERE is_horizontal AND formation_blueox = ANY(%(codes)s)
          AND tvd_ft IS NOT NULL AND wellstick_geom IS NOT NULL
          AND first_production_date IS NOT NULL   -- no permits/DUCs
          AND ST_DWithin(wellstick_geom::geography,
                         ST_GeogFromText(%(aoi)s), %(far)s)
    ) s WHERE rn <= %(n)s
"""

# The adoptable BOX sticks: the RECORD stick set(s) (one per basin), filtered
# through the BOX reconciliation (curated.box_location_status, engineering_db):
# only sticks that count as inventory (open / pending / permitted). Crowded,
# conflict and producing sticks are not locations here; a stick with no status
# row yet is treated as inventory (never silently dropped). No Novi relation
# is read: a quarterly Novi reload cannot change what a unit adopts.
_BOX_FROM = """
        FROM box.location_stick s
        JOIN box.location_set ls ON ls.set_id = s.set_id AND ls.is_record
        LEFT JOIN curated.box_location_status st
               ON st.set_id = s.set_id AND st.location_id = s.location_id
        WHERE (st.location_id IS NULL OR st.counts_as_inventory)
"""

_NEAREST_STICK_TVD_SQL = f"""
    SELECT fb, tvd, d FROM (
        SELECT s.formation_blueox AS fb, s.target_tvd_ft AS tvd,
               ST_Distance(s.legs_geom::geography, ST_GeogFromText(%(aoi)s)) AS d,
               row_number() OVER (
                   PARTITION BY s.formation_blueox
                   ORDER BY ST_Distance(s.legs_geom::geography,
                                        ST_GeogFromText(%(aoi)s))) AS rn
        {_BOX_FROM}
          AND s.target_tvd_ft IS NOT NULL
          AND s.formation_blueox = ANY(%(codes)s)
          AND ST_DWithin(s.legs_geom::geography,
                         ST_GeogFromText(%(aoi)s), %(far)s)
    ) s WHERE rn <= %(n)s
"""


def available_benches(
    conn: psycopg.Connection,
    parcel: BaseGeometry,
    buffer_ft: float = 1320.0,
) -> list[BenchInfo]:
    """The parcel basin's FULL stratigraphic column (STRAT_COLUMN), in column
    order, with local evidence attached — never a list filtered by evidence.
    The generator exists to place sticks where there are none, so a bench with
    no BOX sticks or producers in the ring still gets a row.

    Evidence within `buffer_ft` (adoptable BOX sticks, box.location_stick of the
    record set; producers via curated.wells_enriched) supplies the counts.
    The suggested per-bench spacing is the median planned spacing the IN-UNIT
    BOX sticks of that bench carry (their own `spacing_ft`). Median landing
    TVD, first hit wins: producers in the ring; BOX stick target TVDs in the
    ring; the nearest _TVD_NEAREST_N producers within _TVD_FAR_M; the nearest
    BOX sticks there; else None (the engineer enters it). `tvd_basis` says
    which; tvd_local=False marks the two widened tiers. A BOX target TVD may
    come from a thickness or grid rung, not a well: the basis label names it
    as a BOX stick so the engineer can tell (decided 2026-11-25).
    No Novi relation is read.
    Codes outside the column that do show up in the ring (OTHER, ...) are kept
    with strat_rank None."""
    aoi = parcel_to_ewkt_4326(parcel)
    buf_m = buffer_ft / FT_PER_M
    ring_mi = buffer_ft / 5280.0

    with conn.cursor() as cur:
        # basin = modal basin_blueox of wells around the parcel (coarse; 5 mi)
        cur.execute(
            """
            SELECT basin_blueox FROM curated.wells_enriched
            WHERE basin_blueox IS NOT NULL AND wellstick_geom IS NOT NULL
              AND ST_DWithin(wellstick_geom::geography,
                             ST_GeogFromText(%(aoi)s), %(far)s)
            GROUP BY 1 ORDER BY COUNT(*) DESC LIMIT 1
            """,
            {"aoi": aoi, "far": _BASIN_LOOKUP_M},
        )
        modal = cur.fetchall()
        basin = modal[0][0] if modal and modal[0][0] in STRAT_COLUMN else DEFAULT_BASIN
        benches: dict[str, BenchInfo] = {
            fb: BenchInfo(fb, None, 0, 0, 0, None, strat_rank=i)
            for i, fb in enumerate(STRAT_COLUMN[basin])
        }

        # Adoptable BOX sticks in the ring, per bench: the SAME filter as
        # _BOX_STICK_SQL so the bench menu counts match what the map/gun-barrel
        # shows. Counts only — stick TVDs are the fallback tier below.
        cur.execute(
            f"""
            SELECT s.formation_blueox AS fb, COUNT(*) AS n
            {_BOX_FROM}
              AND ST_DWithin(s.legs_geom::geography,
                             ST_GeogFromText(%(aoi)s), %(buf)s)
            GROUP BY 1
            """,
            {"aoi": aoi, "buf": buf_m},
        )
        for fb, n in cur.fetchall():
            b = benches.setdefault(fb, BenchInfo(fb, None, 0, 0, 0, None))
            b.n_box += n

        # PDP producers in the ring (authoritative for proven benches + TVD)
        cur.execute(
            """
            SELECT formation_blueox AS fb, COUNT(*) AS n,
                   percentile_cont(0.5) WITHIN GROUP (ORDER BY tvd_ft) AS med_tvd
            FROM curated.wells_enriched
            WHERE is_horizontal AND formation_blueox IS NOT NULL
              AND tvd_ft IS NOT NULL AND wellstick_geom IS NOT NULL
              AND first_production_date IS NOT NULL   -- no permits/DUCs
              AND ST_DWithin(wellstick_geom::geography,
                             ST_GeogFromText(%(aoi)s), %(buf)s)
            GROUP BY 1
            """,
            {"aoi": aoi, "buf": buf_m},
        )
        for fb, n, med_tvd in cur.fetchall():
            b = benches.setdefault(fb, BenchInfo(fb, None, 0, 0, 0, None))
            b.n_pdp = n
            if med_tvd is not None:                    # producer TVD comes first
                b.median_tvd_ft = med_tvd
                thin = " (thin)" if n < _TVD_LOCAL_MIN_WELLS else ""
                b.tvd_basis = f"{_plural(n, 'producer')} within {ring_mi:g} mi{thin}"
                b.tvd_local = True

        # No producer in the ring: BOX stick target TVDs in the ring, then — only
        # for benches with NOTHING in the ring, i.e. rows that exist because the
        # column is always listed — the nearest producers out to _TVD_FAR_M,
        # then the nearest BOX sticks.
        tiers = (
            (_NEAREST_STICK_TVD_SQL, buf_m, 100_000, "BOX stick", True),
            (_NEAREST_PRODUCER_TVD_SQL, _TVD_FAR_M, _TVD_NEAREST_N, "producer", False),
            (_NEAREST_STICK_TVD_SQL, _TVD_FAR_M, _TVD_NEAREST_N, "BOX stick", False),
        )
        for sql, reach_m, n_max, label, local in tiers:
            missing = [fb for fb, b in benches.items() if b.median_tvd_ft is None]
            if not missing:
                break
            cur.execute(sql, {"aoi": aoi, "far": reach_m, "codes": missing, "n": n_max})
            near: dict[str, list[tuple[float, float]]] = {}
            for fb, tvd, dist_m in cur.fetchall():
                near.setdefault(fb, []).append((float(tvd), float(dist_m)))
            for fb, pts in near.items():
                b = benches[fb]
                b.median_tvd_ft = _median([t for t, _ in pts])
                b.tvd_local = local
                if local:
                    b.tvd_basis = f"{_plural(len(pts), label)} within {ring_mi:g} mi"
                else:
                    reach_mi = max(d for _, d in pts) * FT_PER_M / 5280.0
                    b.tvd_basis = f"nearest {_plural(len(pts), label)}, out to {reach_mi:.1f} mi"

        # Suggested per-bench spacing = the median planned spacing the IN-UNIT
        # BOX sticks of the bench carry (`spacing_ft`, leg to leg; the stick
        # generator's own number, set from producing-well spacing around the
        # stick). In-unit = the same >=30% co-extent membership the inventory
        # uses, over all legs: a neighbouring DSU's sticks say nothing about
        # this unit. No in-unit stick -> None (the UI falls back to its default).
        cur.execute(
            f"""
            SELECT s.formation_blueox AS fb,
                   percentile_cont(0.5) WITHIN GROUP (ORDER BY s.spacing_ft) AS sp
            {_BOX_FROM}
              AND s.spacing_ft IS NOT NULL
              AND ST_DWithin(s.legs_geom::geography,
                             ST_GeogFromText(%(aoi)s), %(buf)s)
              AND ST_Length(s.legs_geom) > 0
              AND ST_Length(ST_Intersection(s.legs_geom, ST_GeomFromEWKT(%(aoi)s)))
                  >= 0.30 * ST_Length(s.legs_geom)
            GROUP BY 1
            """,
            {"aoi": aoi, "buf": buf_m},
        )
        for fb, sp in cur.fetchall():
            if fb in benches and sp is not None:
                benches[fb].suggested_spacing_ft = round(float(sp), 0)

    out = sorted(benches.values(), key=_strat_sort_key)
    for b in out:
        srcs = []
        if b.n_pdp:
            srcs.append(f"{b.n_pdp} PDP")
        if b.n_box:
            srcs.append(f"{b.n_box} BOX")
        sp = f", ~{b.suggested_spacing_ft:.0f} ft spacing" if b.suggested_spacing_ft else ""
        b.note = (f"{b.formation} @ {b.median_tvd_ft:,.0f} ft TVD [{b.tvd_basis}] "
                  f"({', '.join(srcs) or 'no control'}{sp})"
                  if b.median_tvd_ft is not None
                  else f"{b.formation} (no TVD control; {', '.join(srcs) or 'no control'})")
    return out


# Producing horizontals only (aligned with the erebor_locations PDP arm): a
# permit/DUC isn't PDP context. The api10 regex guarantees a stable well_name
# (culls are keyed on it); ORDER BY makes re-fetches deterministic.
# Producing-leg geometry: landing point -> BHL when the header carries both, else
# RECONSTRUCTED from the wellstick — heel = the point `lateral_length_ft` back
# from the stick's end (work-CRS interpolation), toe = the stick's endpoint.
# The vendor header drops LP/BHL coords on some wells (e.g. 3 of 6 CALYPSO
# 29-16-9 producers) whose sticks are fine; requiring LP+BHL silently erased
# them from the unit inventory (bro_time 1 4-9 showed 4 of 7 producers).
_PDP_SQL = f"""
    WITH merged AS (
        SELECT formation_blueox, tvd_ft, lateral_length_ft, api10,
               landing_point_lon, landing_point_lat, bhl_lon, bhl_lat,
               ST_LineMerge(wellstick_geom) AS lm
        FROM curated.wells_enriched
        WHERE is_horizontal AND formation_blueox IS NOT NULL
          AND first_production_date IS NOT NULL
          AND api10 ~ '^[0-9]+$'
          AND basin_blueox IN ('delaware', 'midland')
          AND wellstick_geom IS NOT NULL
          AND ST_DWithin(wellstick_geom::geography, ST_GeogFromText(%(aoi)s), %(buf)s)
    ),
    src AS (
        -- degenerate vendor sticks (all-identical vertices, zero length) merge to
        -- an empty GEOMETRYCOLLECTION and ST_LineInterpolatePoint raises on it.
        -- NULL the line instead of filtering the row: header LP/BHL coords can
        -- still place the well; only header-less degenerates drop (in Python).
        SELECT formation_blueox, tvd_ft, lateral_length_ft, api10,
               landing_point_lon, landing_point_lat, bhl_lon, bhl_lat,
               CASE WHEN ST_GeometryType(lm) = 'ST_LineString' THEN lm END AS ls,
               CASE WHEN ST_GeometryType(lm) = 'ST_LineString'
                    THEN ST_Transform(lm, {WORK_EPSG}) END AS ls_w
        FROM merged
    ),
    calc AS (
        SELECT *,
               GREATEST(0.0, LEAST(1.0,
                   1.0 - COALESCE(lateral_length_ft / {FT_PER_M},
                                  ST_Length(ls_w) * 0.5)
                         / NULLIF(ST_Length(ls_w), 0.0))) AS heel_frac
        FROM src
    )
    SELECT formation_blueox, tvd_ft, lateral_length_ft, api10,
           CASE WHEN landing_point_lon IS NOT NULL AND landing_point_lat IS NOT NULL
                THEN landing_point_lon
                ELSE ST_X(ST_Transform(ST_LineInterpolatePoint(ls_w, heel_frac), 4326)) END,
           CASE WHEN landing_point_lon IS NOT NULL AND landing_point_lat IS NOT NULL
                THEN landing_point_lat
                ELSE ST_Y(ST_Transform(ST_LineInterpolatePoint(ls_w, heel_frac), 4326)) END,
           COALESCE(bhl_lon, ST_X(ST_EndPoint(ls))),
           COALESCE(bhl_lat, ST_Y(ST_EndPoint(ls)))
    FROM calc
    ORDER BY api10
"""

# Adoptable BOX sticks around a parcel (see _BOX_FROM for the filter). Legs and
# turn come back as WKT in 4326: a stick is one leg ('single') or two legs
# joined by a turn arc ('uturn'), the same shapes the generator makes.
_BOX_STICK_SQL = f"""
    SELECT s.location_id, s.set_id, s.formation_blueox, s.target_tvd_ft,
           s.well_name, s.well_type, COALESCE(st.status, 'open'),
           s.spacing_ft, s.setback_ft, s.completed_lateral_ft, s.drilled_lateral_ft,
           s.turn_radius_ft, s.turn_arc_ft, s.turn_dls_deg_per_100ft,
           ST_AsText(s.legs_geom, 7), ST_AsText(s.turn_geom, 7)
    {_BOX_FROM}
      AND ST_DWithin(s.legs_geom::geography, ST_GeogFromText(%(aoi)s), %(buf)s)
    ORDER BY s.location_id
"""


def _passthrough_well(fb, tvd, name, novi, category, h_lon, h_lat, t_lon, t_lat,
                      fallback_name, recon_status=None, pdp_count_3mi=None,
                      inflation_ratio=None, stick_id=None):
    """Build a single-leg InventoryWell from a warehouse lateral (heel->toe in
    lon/lat). Returns (well, cross_m) where cross_m is the well's work-CRS centroid
    for the cross-section projection; gunbarrel_x AND lateral_azimuth_deg are set
    by the caller once the baseline frame is resolved (resolve_baseline_azimuth
    needs the kept set first). Names must be STABLE across re-fetches (culls key
    on well_name), so `fallback_name` is derived from a warehouse key (stick_id),
    never from list position."""
    hx, hy = _to_work(h_lon, h_lat)
    tx, ty = _to_work(t_lon, t_lat)
    length_ft = math.hypot(tx - hx, ty - hy) * FT_PER_M
    leg = Leg(
        heel_xy=(round(hx, 2), round(hy, 2)), toe_xy=(round(tx, 2), round(ty, 2)),
        heel_lonlat=(round(h_lon, 6), round(h_lat, 6)),
        toe_lonlat=(round(t_lon, 6), round(t_lat, 6)),
        length_ft=round(length_ft, 1), gunbarrel_x_ft=0.0,   # set by caller
    )
    well = InventoryWell(
        scenario_id="", deal_id="", well_name=str(name or fallback_name),
        well_type="single", formation=fb,
        target_tvd_ft=float(tvd) if tvd else 0.0, lateral_azimuth_deg=0.0,
        legs=[leg], turn=None,
        completed_lateral_ft=round(length_ft, 1), drilled_lateral_ft=round(length_ft, 1),
        nearest_neighbor_spacing_ft=0.0, setback_ft=0.0,
        category=category, novi_wellname=novi, recon_status=recon_status,
        pdp_count_3mi=(int(pdp_count_3mi) if pdp_count_3mi is not None else None),
        inflation_ratio=(float(inflation_ratio) if inflation_ratio is not None else None),
        stick_id=(int(stick_id) if stick_id is not None else None),
    )
    return well, ((hx + tx) / 2.0, (hy + ty) / 2.0)


def _box_well(location_id, set_id, fb, tvd, name, well_type, status, spacing_ft,
              setback_ft, completed_ft, drilled_ft, turn_radius_ft, turn_arc_ft,
              turn_dls, legs_wkt, turn_wkt):
    """Build an InventoryWell from one BOX stick (box.location_stick): one leg
    ('single') or two legs joined by a turn ('uturn'), heel -> toe as stored.
    Returns (well, cross_m) like _passthrough_well, or None when the stick has
    no usable leg. Leg lengths are measured in the work CRS; the well's
    completed / drilled lateral are the stick's STORED numbers (the BOX
    forecast was run on them). gunbarrel_x and lateral_azimuth_deg are set by
    the caller. The name is the stick's own (pad-bench-slot), stable within a
    stick set; `box_set_id` records which set."""
    geom = shp_wkt.loads(legs_wkt) if legs_wkt else None
    lines = [g for g in getattr(geom, "geoms", [geom] if geom is not None else [])
             if g is not None and len(g.coords) >= 2]
    legs: list[Leg] = []
    for ln in lines:
        (h_lon, h_lat), (t_lon, t_lat) = ln.coords[0][:2], ln.coords[-1][:2]
        hx, hy = _to_work(h_lon, h_lat)
        tx, ty = _to_work(t_lon, t_lat)
        length_ft = math.hypot(tx - hx, ty - hy) * FT_PER_M
        if length_ft <= 0:
            continue
        legs.append(Leg(
            heel_xy=(round(hx, 2), round(hy, 2)), toe_xy=(round(tx, 2), round(ty, 2)),
            heel_lonlat=(round(h_lon, 6), round(h_lat, 6)),
            toe_lonlat=(round(t_lon, 6), round(t_lat, 6)),
            length_ft=round(length_ft, 1), gunbarrel_x_ft=0.0,   # set by caller
        ))
    if not legs:
        return None
    turn = None
    if len(legs) == 2 and turn_wkt:
        arc_ll = [(round(x, 6), round(y, 6)) for x, y in
                  (c[:2] for c in shp_wkt.loads(turn_wkt).coords)]
        arc_xy = [tuple(round(v, 2) for v in _to_work(x, y)) for x, y in arc_ll]
        radius = float(turn_radius_ft) if turn_radius_ft else 0.0
        turn = Turn(
            arc_xy=arc_xy, arc_lonlat=arc_ll, radius_ft=round(radius, 1),
            arc_ft=round(float(turn_arc_ft) if turn_arc_ft else math.pi * radius, 1),
            dls_deg_per_100ft=round(float(turn_dls) if turn_dls
                                    else (5729.58 / radius if radius else 0.0), 2),
        )
    measured = round(sum(leg.length_ft for leg in legs), 1)
    completed = round(float(completed_ft), 1) if completed_ft else measured
    drilled = (round(float(drilled_ft), 1) if drilled_ft
               else round(completed + (turn.arc_ft if turn else 0.0), 1))
    well = InventoryWell(
        scenario_id="", deal_id="", well_name=str(name or f"box-{location_id}"),
        well_type="uturn" if turn is not None else "single", formation=fb,
        target_tvd_ft=float(tvd) if tvd else 0.0, lateral_azimuth_deg=0.0,
        legs=legs, turn=turn,
        completed_lateral_ft=completed, drilled_lateral_ft=drilled,
        nearest_neighbor_spacing_ft=round(float(spacing_ft), 1) if spacing_ft else 0.0,
        setback_ft=round(float(setback_ft), 1) if setback_ft else 0.0,
        category="box", novi_wellname=None, recon_status=status,
        stick_id=int(location_id), box_set_id=int(set_id) if set_id is not None else None,
    )
    mids = [((leg.heel_xy[0] + leg.toe_xy[0]) / 2.0, (leg.heel_xy[1] + leg.toe_xy[1]) / 2.0)
            for leg in legs]
    return well, (sum(m[0] for m in mids) / len(mids), sum(m[1] for m in mids) / len(mids))


# The BOX flow-unit screen (engineering_db sql/81): one row per FLAGGED stick of
# the record screens. BOX sets density one bench at a time, so adjacent benches
# each get full credit; the screen flags whole bench rows where a 300 ft TVD
# window of the DSU plans 2 or more laterals above the most drilled in those
# benches within 5 mi. narvi shows it; it never changes what is adopted.
_FLOW_SQL = """
    SELECT location_id, choice, laterals_over, array_to_string(alternate_benches, '/')
    FROM box.stick_screen_record
    WHERE set_id = ANY(%(sets)s) AND location_id = ANY(%(ids)s)
"""


def flow_note(bench: str, flagged: int, of: int, choice: str | None,
              over: float | None, alt: str | None) -> str:
    """One line per bench for warehouse_notes / the plan panel."""
    t = f"BOX flow-unit screen: {bench} {flagged} of {of} adopted BOX stick(s) flagged"
    if over is not None:
        t += f", window {over:.1f} laterals over the most drilled nearby"
    if choice == "reviewer":
        t += f"; {bench} or {alt}: reviewer's choice from local offsets"
    elif choice == "either" and alt:
        t += f"; either/or with {alt}"
    return t


def apply_flow_screen(conn: psycopg.Connection, wells: list[InventoryWell]) -> list[str]:
    """Annotate adopted BOX sticks with the stored BOX flow-unit screen
    (flow_flag / flow_over_laterals / flow_alt) and return one note per bench
    that holds a flagged stick. A FLAG only: `wells` is never filtered,
    reordered or moved, and a flagged stick stays adoptable. The annotation is
    always rewritten from the warehouse (a stick the screen no longer flags is
    cleared). A warehouse without the screen (sql/81 not applied) flags nothing."""
    box = [w for w in wells if w.category == "box" and not w.context
           and w.stick_id is not None and w.box_set_id is not None]
    for w in box:
        w.flow_flag = w.flow_over_laterals = w.flow_alt = None
    if not box:
        return []
    with conn.cursor() as cur:
        cur.execute("SELECT to_regclass('box.stick_screen_record') IS NOT NULL")
        if not cur.fetchone()[0]:
            return []
        cur.execute(_FLOW_SQL, {"sets": sorted({int(w.box_set_id) for w in box}),
                                "ids": sorted({int(w.stick_id) for w in box})})
        hit = {int(r[0]): r[1:] for r in cur.fetchall()}
    per: dict[str, list[InventoryWell]] = {}
    for w in box:
        per.setdefault(w.formation, []).append(w)
        f = hit.get(int(w.stick_id))
        if f is not None:
            w.flow_flag = f[0]
            w.flow_over_laterals = round(float(f[1]), 1) if f[1] is not None else None
            w.flow_alt = f[2] or None
    notes = []
    for bench, ws in per.items():
        fl = [w for w in ws if w.flow_flag]
        if fl:
            worst = max(fl, key=lambda w: w.flow_over_laterals or 0.0)
            notes.append(flow_note(bench, len(fl), len(ws), worst.flow_flag,
                                   worst.flow_over_laterals, worst.flow_alt))
    return notes


def _axial_dist_deg(a: float, b: float) -> float:
    """Distance between two axial bearings on the [0, 180) circle (1° and
    179° are 2° apart — a line has no direction)."""
    d = abs((a - b) % 180.0)
    return min(d, 180.0 - d)


_STICKS_AZ_TRIM_DEG = 30.0   # off-axis cut for the dominant-mode iteration
# pass-through categories that are PLANNED locations: 'box' (adopted BOX
# sticks); 'pud' / 'res' only on scenarios saved before the BOX cutover
PLANNED_STICK_CATEGORIES: tuple[str, ...] = ("box", "pud", "res")


def sticks_azimuth_deg(wells: list[InventoryWell]) -> float | None:
    """DOMINANT axial bearing ([0, 180) deg) of the wells' OWN legs, from
    work-CRS heel->toe (the work CRS is a conformal UTM zone, so the planar
    bearing IS the compass bearing). Zero-length legs are skipped; None when
    nothing qualifies. This is the self-consistent azimuth of an adopted
    inventory — derived from the same geometry the wells carry, it cannot
    disagree with their coordinates.

    Dominant, not mean: a unit can itself mix orientation families (eqv
    expedition/harrisonwc hold a ~53° majority AND a ~170° N-S minority;
    in-unit R 0.58-0.61), and a plain circular mean strands between the modes
    exactly like the toucan neighborhood mean did. The axial mean is pulled
    toward the heavier mode, so iteratively trimming bearings more than
    _STICKS_AZ_TRIM_DEG off-axis converges on the majority family."""
    bearings: list[float] = []
    for w in wells:
        for leg in w.legs:
            dx = leg.toe_xy[0] - leg.heel_xy[0]
            dy = leg.toe_xy[1] - leg.heel_xy[1]
            if math.hypot(dx, dy) > 0.0:
                bearings.append(math.degrees(math.atan2(dx, dy)) % 180.0)
    az, _r = axial_mean_deg(bearings)
    if az is None:
        return None
    while True:
        kept = [b for b in bearings if _axial_dist_deg(b, az) <= _STICKS_AZ_TRIM_DEG]
        if not kept or len(kept) == len(bearings):
            return az
        bearings = kept
        az, _r = axial_mean_deg(bearings)
        assert az is not None                    # kept is non-empty


def resolve_baseline_azimuth(
    kept: list[InventoryWell],
    neighborhood: AzimuthStats | None,
    parcel: BaseGeometry,
) -> float:
    """The cross-section frame azimuth for an adopted (curate) baseline, in
    order of trust:

    1. the kept PLANNED sticks' own bearings (adopted BOX sticks — the
       inventory the scenario is ABOUT; the frame follows the development
       direction, not the legacy producers: a unit whose old PDPs run N-S
       under a NE-grid plan must frame on the plan);
    2. the kept EXISTING sticks (pure-PDP adoption: the producers are then
       the whole subject);
    3. the neighborhood grid azimuth, ONLY when its coherence gate passes;
    4. the parcel's long axis.

    Own-stick bearings are self-consistent with the coordinates by
    construction. The toucan defect (diagnosed 2026-08-03): the old code took
    the 1-mi neighborhood circular mean UNCONDITIONALLY. Around toucan that
    population is bimodal (~57° modern grid + ~0°/175° N-S cluster, R
    0.62-0.71 — below the 0.85 trust floor), so wells that plainly run ~57°
    were stamped 24-41°, and the gunbarrel offsets were projected on that
    phantom axis. Never use an unconfident neighborhood mean."""
    planned = [w for w in kept if w.category in PLANNED_STICK_CATEGORIES]
    az = sticks_azimuth_deg(planned)
    if az is None:
        az = sticks_azimuth_deg(kept)
    if az is None and neighborhood is not None and neighborhood.confident:
        az = neighborhood.azimuth_deg
    if az is None:
        az = dominant_azimuth(parcel)
    return round(az % 180.0, 1)


def project_gunbarrel(
    wells: list[InventoryWell], azimuth_deg: float, origin_xy: tuple[float, float]
) -> None:
    """(Re)project every leg's gunbarrel_x_ft onto the frame defined by
    `azimuth_deg` through `origin_xy` (work-CRS parcel centroid). The frame of
    record is the SCENARIO's — one axis for every population in the unit —
    so composed saves re-project adopted pass-throughs onto the plan frame
    rather than leaving them in the baseline frame they were fetched under."""
    for w in wells:
        for leg in w.legs:
            mid = ((leg.heel_xy[0] + leg.toe_xy[0]) / 2.0,
                   (leg.heel_xy[1] + leg.toe_xy[1]) / 2.0)
            leg.gunbarrel_x_ft = round(
                gunbarrel_offset_ft(mid, azimuth_deg, origin_xy), 1)


def _classify_membership(
    items: list[tuple[InventoryWell, tuple[float, float]]],
    parcel: BaseGeometry,
    min_overlap_frac: float,
    context_radius_m: float | None,
) -> tuple[list[tuple[InventoryWell, tuple[float, float]]],
           list[tuple[InventoryWell, tuple[float, float]]]]:
    """Split fetched laterals into (kept, context). kept = unit membership: at
    least `min_overlap_frac` of the producing legs' combined length runs INSIDE
    the parcel (co-extent overlap over every leg — a U-turn has two — never
    min-distance) — a long lateral that merely clips the edge on its way to
    a neighbouring unit is excluded. context = PDP-only laterals that FAIL
    membership but lie within `context_radius_m` of the parcel: offset background
    for the gun-barrel/map, never persisted or exported. Pure (no DB) for tests."""
    kept: list[tuple[InventoryWell, tuple[float, float]]] = []
    context: list[tuple[InventoryWell, tuple[float, float]]] = []
    for well, cross in items:
        lines = [LineString([leg.heel_xy, leg.toe_xy]) for leg in well.legs]
        total = sum(ln.length for ln in lines)
        if total <= 0:
            continue
        inside = sum(ln.intersection(parcel).length for ln in lines)
        if inside / total >= min_overlap_frac:
            kept.append((well, cross))
        elif (context_radius_m is not None and well.category == "pdp"
              and min(ln.distance(parcel) for ln in lines) <= context_radius_m):
            context.append((well, cross))
    return kept, context


def inventory_from_warehouse(
    conn: psycopg.Connection,
    parcel: BaseGeometry,
    buffer_ft: float = 1320.0,
    categories: tuple[str, ...] = ("pdp", "box"),
    min_overlap_frac: float = 0.30,
    context_radius_ft: float | None = None,
) -> tuple[list[InventoryWell], float]:
    """Adopt the EXISTING inventory IN a parcel as InventoryWells — the curate-mode
    baseline. Returns (wells, frame_azimuth_deg). PDP producers
    (curated.wells_enriched, landing->bottom-hole leg) become single-leg wells
    tagged 'pdp'; adoptable BOX sticks (box.location_stick of the record set,
    one or two legs) become wells tagged 'box'. No Novi stick is read (the
    legacy 'pud' / 'res' categories are ignored). Unit membership is co-extent overlap
    (see _classify_membership); with `context_radius_ft`, near-parcel PDP laterals
    that fail membership come back flagged `context=True` (visual background only).
    gunbarrel_x is the CANONICAL cross-section offset — placement.cross_axis(az)
    from the parcel centroid, the same frame generated wells use, so curate,
    override and context populations overlay in one gun-barrel. The frame
    azimuth comes from the kept PLANNED sticks (resolve_baseline_azimuth) and
    is returned so save paths can persist it as the scenario header azimuth;
    each well's lateral_azimuth_deg is its OWN as-built bearing (per-well
    as-drilled, 2026-08-03 — the header/frame is the plan-level number)."""
    aoi = parcel_to_ewkt_4326(parcel)
    fetch_ft = max(buffer_ft, context_radius_ft or 0.0)
    buf_m = fetch_ft / FT_PER_M
    items: list[tuple[InventoryWell, tuple[float, float]]] = []

    with conn.cursor() as cur:
        if "pdp" in categories:
            cur.execute(_PDP_SQL, {"aoi": aoi, "buf": buf_m})
            for fb, tvd, _ll, api10, hlon, hlat, tlon, tlat in cur.fetchall():
                if None not in (hlon, hlat, tlon, tlat):
                    items.append(_passthrough_well(fb, tvd, api10, None, "pdp",
                                                   hlon, hlat, tlon, tlat,
                                                   fallback_name=api10))
        if "box" in categories:
            cur.execute(_BOX_STICK_SQL, {"aoi": aoi, "buf": buf_m})
            for row in cur.fetchall():
                built = _box_well(*row)
                if built is not None:
                    items.append(built)

    context_m = (context_radius_ft / FT_PER_M) if context_radius_ft else None
    kept, context = _classify_membership(items, parcel, min_overlap_frac, context_m)
    for well, _ in context:
        well.context = True

    all_items = kept + context
    # Frame azimuth from the kept sticks' own geometry; the neighborhood stat
    # is only fetched (and only trusted) when the unit holds nothing to adopt.
    neighborhood = (
        lateral_azimuth_stats(conn, parcel, buffer_ft=max(fetch_ft, 5280.0))
        if not kept else None
    )
    az = resolve_baseline_azimuth([w for w, _ in kept], neighborhood, parcel)
    wells = [w for w, _ in all_items]
    # Per-well azimuth = the well's OWN as-built bearing (it carries real
    # geometry — flattening every row to one unit number hid mixed
    # orientations and read as "not as-drilled" to the drop consumer). The
    # unit-level number is the returned frame az.
    for well in wells:
        own = sticks_azimuth_deg([well])
        well.lateral_azimuth_deg = round(own, 1) if own is not None else az
    project_gunbarrel(wells, az, (parcel.centroid.x, parcel.centroid.y))
    return wells, az


# ---------------------------------------------------------------------------
# Workbook-handoff category (PDP / PUD / UPSIDE) — the inventory tab's
# `category` column in the Blue Ox curve-drop workbook.
# ---------------------------------------------------------------------------

# PUD needs >= this many qualifying in-bench PDP offsets within 3 mi
# (agreed rule, 2026-07-22); below (or unscored) is UPSIDE.
HANDOFF_PUD_MIN_OFFSETS = 3
HANDOFF_CATEGORIES: tuple[str, ...] = ("PDP", "PUD", "UPSIDE")

# Same qualifying-PDP gate as curated.intel_pdp_support (sql/30), evaluated
# against a stick's own producing legs so GENERATED wells score identically to
# curated ones: horizontal + same TVD-corrected formation_blueox + TVD +/- 500 ft
# + >= 6 mo produced + real lateral, within 3 mi (4827 m). Base tables on
# purpose (not wells_enriched) and the ::geography form that hits sql/26's
# expression GiST index.
_PDP_SUPPORT_3MI_SQL = """
    SELECT count(*)
    FROM curated.wells w
    JOIN curated.formation_blueox fb2        ON fb2.api10 = w.api10
    LEFT JOIN curated.formation_blueox_tvd t ON t.api10   = w.api10
    WHERE ST_DWithin(w.wellstick_geom::geography, ST_GeogFromText(%(legs)s), 4827)
      AND COALESCE(w.novi_slant_calculated, w.enverus_trajectory) ILIKE 'H%%'
      AND COALESCE(t.corrected_code, fb2.formation_blueox) = %(formation)s
      AND abs(w.tvd_ft - %(tvd)s) <= 500
      AND w.first_production_date <= current_date - interval '6 months'
      AND w.lateral_length_ft > 0
"""


def derive_handoff_category(well: InventoryWell) -> str:
    """Auto classification: existing producers -> PDP; supported sticks
    (pdp_count_3mi >= HANDOFF_PUD_MIN_OFFSETS) -> PUD; thin/unscored -> UPSIDE."""
    if well.category == "pdp":
        return "PDP"
    if (well.pdp_count_3mi is not None
            and well.pdp_count_3mi >= HANDOFF_PUD_MIN_OFFSETS):
        return "PUD"
    return "UPSIDE"


def _bench_code(formation: str) -> str:
    """Warehouse formation_blueox code for a well's bench: strip the wine-rack
    bimodal suffix (`WCA_1_b` -> `WCA_1`) so split benches still match."""
    return formation[:-2] if formation.endswith("_b") else formation


def _well_legs_ewkt(well: InventoryWell) -> str:
    """Producing legs as a 4326 MULTILINESTRING EWKT (heel->toe per leg)."""
    parts = []
    for leg in well.legs:
        (h_lon, h_lat), (t_lon, t_lat) = leg.heel_lonlat, leg.toe_lonlat
        parts.append(f"({h_lon} {h_lat}, {t_lon} {t_lat})")
    return "SRID=4326;MULTILINESTRING(" + ", ".join(parts) + ")"


def pdp_support_count_3mi(
    conn: psycopg.Connection, well: InventoryWell
) -> int | None:
    """Qualifying-PDP offset count within 3 mi of the well's producing legs.

    None when the well can't be scored (no TVD or no legs — mirrors sql/30's
    scorable guard, so 0 always means genuinely unsupported). The bench code is
    normalized by stripping the wine-rack bimodal suffix (`WCA_1_b` -> `WCA_1`)
    so split benches still match warehouse formation_blueox codes."""
    if not well.target_tvd_ft or not well.legs:
        return None
    formation = _bench_code(well.formation)
    legs_ewkt = _well_legs_ewkt(well)
    with conn.cursor() as cur:
        cur.execute(
            _PDP_SUPPORT_3MI_SQL,
            {"legs": legs_ewkt, "formation": formation, "tvd": well.target_tvd_ft},
        )
        row = cur.fetchone()
    return int(row[0]) if row else None


def apply_handoff_support(
    conn: psycopg.Connection | None, wells: list[InventoryWell]
) -> None:
    """Fill pdp_count_3mi (where unscored) and handoff_category (where unset)
    in place. Context wells are background-only and skipped. With no
    connection, only the DB-free derivation runs (unscored BOX sticks and
    generated wells stay unscored -> UPSIDE)."""
    for w in wells:
        if w.context:
            continue
        if conn is not None and w.category != "pdp" and w.pdp_count_3mi is None:
            w.pdp_count_3mi = pdp_support_count_3mi(conn, w)
        if w.handoff_category is None:
            w.handoff_category = derive_handoff_category(w)


# ---------------------------------------------------------------------------
# Representative novi_intel set (detail->novi_rep) — the TC-vs-Novi ML
# comparison population, persisted at scenario save. Selection rule of record
# lives in the warehouse: curated.intel_representative_sticks (sql/35).
# ---------------------------------------------------------------------------

NOVI_REP_RADIUS_M = 1609.0     # 1 mi, stick-to-stick geography
NOVI_REP_LATERAL_TOL = 0.25    # default ll tolerance (delaware / unresolved basin)
# Per-basin ll tolerance (amendment 2026-07-30): Midland per-foot productivity
# is near length-invariant with lateral length, so shorter analogs stay
# representative there; Delaware per-foot degrades with length — keep tight.
# Keys = curated.intel_locations.basin (lowercase). MUST mirror anduin's
# REP_LATERAL_TOL_BY_BASIN (backend/app/warehouse_client/intel_forecast.py)
# and the ledger entry in engineering_db
# docs/blue_ox_contract_amendments_pending.md.
NOVI_REP_LATERAL_TOL_BY_BASIN = {"delaware": 0.25, "midland": 0.40}
NOVI_REP_LOW_N = 3             # below this the neighborhood is flagged, never widened
NOVI_REP_BASIN_LOOKUP_M = 8047.0  # 5 mi — basin is coarse, stay robust in sparse areas

_REP_STICKS_SQL = """
    SELECT stick_id
    FROM curated.intel_representative_sticks(
        ST_GeomFromEWKT(%(legs)s), %(bench)s, %(lateral)s, %(radius)s, %(tol)s)
"""

# Modal basin of the intel sticks around the scenario — a parcel-level
# property, resolved once per save from one well's legs.
_REP_BASIN_SQL = """
    SELECT basin
    FROM curated.intel_locations
    WHERE ST_DWithin(wellstick_geom::geography,
                     ST_GeomFromEWKT(%(legs)s)::geography, %(radius)s)
    GROUP BY basin ORDER BY COUNT(*) DESC LIMIT 1
"""


def apply_novi_rep(conn: psycopg.Connection | None, wells: list[InventoryWell]) -> None:
    """Attach the representative novi_intel set to each well in place.

    Rule (agreed 2026-07-27): GENERATED wells take the neighborhood set from
    curated.intel_representative_sticks (same bench, PUD/RES sticks within
    NOVI_REP_RADIUS_M, lateral within the BASIN'S ll tolerance —
    NOVI_REP_LATERAL_TOL_BY_BASIN, amendment 2026-07-30); n < NOVI_REP_LOW_N
    flags low_n. Adopted BOX sticks take the SAME neighborhood set (a BOX stick
    is ours, not Novi's: the comparison is the Novi sticks around it). Legacy
    pud/res pass-throughs ARE novi sticks — their set is exactly themselves
    (mode 'self'); nothing derives those any more. PDP producers and context wells carry no
    set (no intel ML forecast exists for producers). narvi persists the SET
    only — forecast fetching/median math is anduin's (narvi does not forecast).

    With conn None, only the DB-free part runs: 'self' entries are still
    written (stick_id is already on the well); generated wells stay unscored.
    Existing novi_rep entries are refreshed (a re-save re-selects)."""
    vintage: str | None = None
    basin: str | None = None
    tol = NOVI_REP_LATERAL_TOL
    if conn is not None:
        with conn.cursor() as cur:
            cur.execute("SELECT curated.intel_vintage_date()")
            row = cur.fetchone()
        vintage = str(row[0]) if row and row[0] is not None else None
        # Basin is a parcel-level property — resolve once from any well's legs.
        probe = next((w for w in wells if not w.context and w.legs), None)
        if probe is not None:
            with conn.cursor() as cur:
                cur.execute(_REP_BASIN_SQL, {
                    "legs": _well_legs_ewkt(probe),
                    "radius": NOVI_REP_BASIN_LOOKUP_M,
                })
                row = cur.fetchone()
            if row and row[0]:
                basin = str(row[0])
                tol = NOVI_REP_LATERAL_TOL_BY_BASIN.get(basin, NOVI_REP_LATERAL_TOL)
    for w in wells:
        if w.context or w.category == "pdp":
            w.novi_rep = None
            continue
        if w.category in ("pud", "res"):
            if w.stick_id is None:   # legacy record without the id — can't self-reference
                w.novi_rep = None
                continue
            w.novi_rep = {
                "mode": "self", "stick_ids": [w.stick_id], "n": 1,
                "bench": _bench_code(w.formation), "intel_vintage": vintage,
                "low_n": False,
            }
            continue
        # generated
        if conn is None or not w.legs:
            continue
        with conn.cursor() as cur:
            cur.execute(_REP_STICKS_SQL, {
                "legs": _well_legs_ewkt(w), "bench": _bench_code(w.formation),
                "lateral": w.completed_lateral_ft,
                "radius": NOVI_REP_RADIUS_M, "tol": tol,
            })
            stick_ids = [int(r[0]) for r in cur.fetchall()]
        w.novi_rep = {
            "mode": "neighborhood", "stick_ids": stick_ids, "n": len(stick_ids),
            "radius_m": NOVI_REP_RADIUS_M, "lateral_tol": tol, "basin": basin,
            "bench": _bench_code(w.formation), "intel_vintage": vintage,
            "low_n": len(stick_ids) < NOVI_REP_LOW_N,
        }


def bench_summary(wells: list[InventoryWell]) -> list[BenchInfo]:
    """Bench menu derived from a kept inventory set, so the panel and the map agree
    exactly. Counts per category + median landing TVD per formation_blueox; spacing
    left None (the adopted layout is the baseline, nothing to seed). Legacy
    'pud' / 'res' wells of an old saved scenario count with the BOX sticks."""
    agg: dict[str, dict] = {}
    for w in wells:
        d = agg.setdefault(w.formation, {"pdp": 0, "box": 0, "tvds": [], "supported": 0, "flow": 0})
        if w.category == "pdp":
            d["pdp"] += 1
        elif w.category in PLANNED_STICK_CATEGORIES:
            d["box"] += 1
        # offset-verified inventory: adopted sticks with >=1 in-bench PDP offset
        # within 3 mi (apply_handoff_support). pdp wells aren't scored.
        if w.category in PLANNED_STICK_CATEGORIES and (w.pdp_count_3mi or 0) > 0:
            d["supported"] += 1
        if w.category == "box" and w.flow_flag:
            d["flow"] += 1
        if w.target_tvd_ft:
            d["tvds"].append(w.target_tvd_ft)
    out: list[BenchInfo] = []
    for fb, d in agg.items():
        med = round(_median(d["tvds"]), 0) if d["tvds"] else None
        n_stick = d["box"]
        srcs = [f"{d[k]} {k.upper()}" for k in ("pdp", "box") if d[k]]
        if n_stick:
            srcs.append(f"{d['supported']}/{n_stick} supp")
        if d["flow"]:
            srcs.append(f"{d['flow']}/{n_stick} flow-flagged")
        note = (f"{fb} @ {med:,.0f} ft TVD ({', '.join(srcs)})"
                if med is not None else f"{fb} ({', '.join(srcs)})")
        out.append(BenchInfo(fb, med, d["pdp"], 0, 0, None, note,
                             n_supported=d["supported"], n_box=d["box"], n_flow=d["flow"]))
    out.sort(key=lambda b: b.median_tvd_ft if b.median_tvd_ft is not None else 1e9)
    return out
