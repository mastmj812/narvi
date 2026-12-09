"""Narvi data contract (§5): the inventory-well record + scenario params.

One InventoryWell feeds both forecasters and both visuals. A well has 1 leg
(single lateral) or 2 legs joined by a semicircular turn (U-turn). The turn arc
is NON-PRODUCING: completed_lateral_ft = sum of leg lengths (drives EUR);
drilled_lateral_ft = legs + turn arc (drives D&C cost).

Geometry is carried in the planar WORK CRS (UTM 13N, metres) plus WGS84 lon/lat
for the frontend. Lengths surfaced to humans are in FEET.
"""

from __future__ import annotations

from dataclasses import dataclass, field

FT_PER_M = 3.280839895


@dataclass
class ScenarioParams:
    """Inputs for one generation run. TVD + azimuth are parameters for now;
    Phase 4 sources TVD from curated.wells and azimuth from the RRC section grid."""

    formation: str            # formation_blueox code (e.g. WCA_1)
    target_tvd_ft: float      # landing TVD
    spacing_ft: float         # leg-to-leg spacing (also the U-turn leg separation)
    setback_ft: float         # uniform boundary setback (slice 1; asymmetric later)
    # lateral azimuth (compass deg cw from N). None => auto from the parcel's
    # long axis (dominant_azimuth) as a stand-in for the RRC section grid.
    azimuth_deg: float | None = None
    # True when azimuth_deg was ADOPTED (offset-well grid sourced from the
    # warehouse) rather than typed by the user. An adopted bearing is advisory:
    # the auto anchor may refine an edge-hung candidate to its lease line's own
    # bearing (see generate._edge_snap_azimuth). A user override keeps False and
    # is never second-guessed.
    azimuth_sourced: bool = False
    well_type: str = "single"  # 'single' | 'uturn' (uturn pairs adjacent legs)
    # placement objective when azimuth is auto: 'max_lateral' (default) runs along
    # the parcel long axis for the longest laterals; 'max_count' sweeps azimuth +
    # row phase for the most legs. Default favors longer laterals (capital-efficient).
    objective: str = "max_lateral"
    min_lateral_ft: float = 4000.0
    # U-turn leg-to-leg floor: below this the turn radius (leg-to-leg/2) is too
    # tight to drill. Default 1,200 ft (Michael 2026-12-03; was 990, R = 495 ft,
    # 11.6 deg/100 ft): R = 600 ft, 9.5 deg/100 ft. Novi's 214 real U-turns run
    # ~1,400-1,600 ft typical (median 1,589). A saved scenario keeps the floor
    # it was saved with.
    uturn_min_leg_to_leg_ft: float = 1200.0
    # U-turn surface side for the whole DEAL: 'auto' (pick the side that drills more
    # footage), or 'north' / 'south' (force the heels/pad on that side; the turn
    # goes at the opposite, deep end). Resolved to turn_at_high using the azimuth.
    drill_from: str = "auto"           # 'auto' | 'north' | 'south'
    # where the row pattern HANGS across the unit: 'auto' (pick the side that drills
    # more, center on a tie), 'west'/'east' (first lateral at that section-line
    # setback), 'center' (symmetric). Matches how development anchors off a line.
    anchor: str = "auto"               # 'auto' | 'west' | 'east' | 'center'
    # internal turn end (None = auto/from drill_from): True = turn at the high-x
    # (toe) end, False = turn at the low-x (heel) end. The wine-rack fixes ONE value
    # for the deal so zones never mix north/south turns.
    turn_at_high: bool | None = None
    # asymmetric per-boundary setbacks (override the uniform setback_ft). Geographic
    # N/S vs E/W: edges facing N/S use setback_ns_ft, edges facing E/W use setback_ew_ft.
    setback_ns_ft: float | None = None
    setback_ew_ft: float | None = None
    scenario_id: str = "s1"
    deal_id: str = "demo"


@dataclass
class Leg:
    """One producing leg (heel -> toe) in work CRS (m) + WGS84."""

    heel_xy: tuple[float, float]
    toe_xy: tuple[float, float]
    heel_lonlat: tuple[float, float]
    toe_lonlat: tuple[float, float]
    length_ft: float
    gunbarrel_x_ft: float        # cross-section offset, perpendicular to azimuth


@dataclass
class Turn:
    """The non-producing semicircular U-turn joining two legs at the toe."""

    arc_xy: list[tuple[float, float]]      # polyline, work CRS (m)
    arc_lonlat: list[tuple[float, float]]  # polyline, WGS84
    radius_ft: float
    arc_ft: float                          # pi * R
    dls_deg_per_100ft: float               # dogleg severity = 5729.58 / R(ft)


@dataclass
class InventoryWell:
    scenario_id: str
    deal_id: str
    well_name: str
    well_type: str               # 'single' | 'uturn'
    formation: str               # formation_blueox code
    target_tvd_ft: float
    lateral_azimuth_deg: float
    legs: list[Leg]              # 1 (single) or 2 (uturn)
    turn: Turn | None            # None for single
    completed_lateral_ft: float  # sum of leg lengths (production / EUR)
    drilled_lateral_ft: float    # legs + turn arc (D&C cost)
    nearest_neighbor_spacing_ft: float
    setback_ft: float
    # provenance: warehouse pass-through ('pdp' existing producer / 'box' = an
    # adopted BOX stick, engineering_db box.location_stick) vs the generator
    # ('generated'). Lets one record carry both the curate baseline (adopt the
    # BOX locations) and the override/redesign path. 'pud' / 'res' are HISTORY:
    # adopted Novi sticks in scenarios saved before the BOX-stick cutover
    # (2026-11); nothing derives them any more.
    category: str = "generated"
    novi_wellname: str | None = None   # legacy pud/res pass-through only
    edited: bool = False               # user-moved (capstone: gun-barrel drag)
    # near-parcel offset well (PDP outside the unit, within the context radius):
    # rendered dimmed for gun-barrel/map background, excluded from exports,
    # persistence and bench counts. Never True for unit-member wells.
    context: bool = False
    # Reconciliation status of a pass-through stick. 'box': the BOX status
    # (open | pending | permitted) - only sticks that count as inventory are
    # adopted; crowded, conflict and producing ones are filtered out upstream.
    # Legacy 'pud'/'res': Novi's (remaining_pud | conflict).
    recon_status: str | None = None
    # Offset-PDP support: qualifying in-bench PDP offsets within 3 mi, counted
    # against the well's own legs (warehouse.apply_handoff_support) for BOX
    # sticks and generated wells alike. Persists via `detail` — it is the
    # provenance of the auto handoff category below. None = not scored.
    pdp_count_3mi: int | None = None
    inflation_ratio: float | None = None  # legacy pud/res only (a Novi EUR ratio)
    # Workbook-handoff classification (the inventory tab's `category` column):
    # 'PDP' (existing producer) / 'PUD' (pdp_count_3mi >= 3) / 'UPSIDE' (<= 2 or
    # unscored). Auto-derived (warehouse.derive_handoff_category) and USER-
    # OVERRIDABLE in the UI — same estimate-then-override pattern as landing TVD.
    # Persists via `detail`; the anduin Blue Ox exporter reads it and it wins
    # over the exporter's own fallback derivation.
    handoff_category: str | None = None
    # Warehouse stick id of a pass-through location. 'box': box.location_stick
    # .location_id (= curated.erebor_locations.stick_id, >= 10,000,001), valid
    # within `box_set_id`. Legacy 'pud'/'res': the Novi Intelligence stick id.
    # None for generated wells and PDP producers.
    stick_id: int | None = None
    # The BOX stick set (box.location_set.set_id) an adopted 'box' well came
    # from. A new set may renumber slots, so a re-save can tell the set moved.
    box_set_id: int | None = None
    # Nearest co-extent PDP producer in 3-D (proximity.apply_pdp_standoff): the
    # frac-hit check against existing parents. None = not checked / no PDP runs
    # alongside. Persists via `detail`.
    pdp_gap_ft: float | None = None
    pdp_gap_horiz_ft: float | None = None
    pdp_gap_dtvd_ft: float | None = None
    pdp_gap_well: str | None = None            # PDP api10
    # Representative novi_intel set for the TC-vs-Novi ML comparison
    # (warehouse.apply_novi_rep, filled at scenario save; anduin reads it from
    # `detail`). mode 'self' = the well IS a novi stick, compare against its own
    # forecast; 'neighborhood' = generated well, compare against the median of
    # same-bench PUD/RES sticks nearby (curated.intel_representative_sticks,
    # sql/35). None = not applicable (PDP/context) or not yet scored.
    novi_rep: dict | None = None
    # BOX flow-unit screen of an adopted BOX stick (warehouse.apply_flow_screen;
    # engineering_db box.stick_screen_record): the stick's whole bench row is
    # flagged because a 300 ft TVD window of its DSU plans 2 or more laterals
    # above the most drilled in those benches within 5 mi. A FLAG only: the
    # stick is still adoptable inventory. flow_flag = 'row' (least drilled
    # precedent) / 'either' (a substitute bench could give way; flow_alt) /
    # 'reviewer' (BS3_S or WCXY, the reviewer chooses). None = not flagged.
    flow_flag: str | None = None
    flow_over_laterals: float | None = None    # laterals the window is over its cap
    flow_alt: str | None = None                # the alternate bench row(s), '/'-joined


@dataclass
class Feasibility:
    """Feasibility response — report what fit, never fail silently."""

    requested: int | None
    placed: int                  # number of WELLS placed
    legs: int                    # number of producing legs
    total_completed_ft: float
    total_drilled_ft: float
    note: str = ""
    # wells that placed but fell to the min-lateral cut (already narrated in `note`;
    # carried as a number so aggregators — the wine-rack — can surface WHY a bench
    # came back short/empty instead of reporting a bare zero)
    dropped: int = 0


@dataclass
class Zone:
    """One target bench in a wine-rack stack."""

    formation: str          # formation_blueox code
    target_tvd_ft: float    # median landing TVD (parameter for now; warehouse later)
    spacing_ft: float | None = None   # per-bench leg-to-leg; None -> use the base spacing
    # per-bench 'single' | 'uturn'; None -> the deal's ScenarioParams.well_type. Lets a
    # stack mix U-turn benches with straight sticks (Vault S2: U-turn BS1_S/BS3_C + a
    # single WCA_1 kept off the University 45 20 1H). The U-turn floor still gates.
    well_type: str | None = None
    # per-bench MANUAL cross-section position (ft, gunbarrel frame: +offset =
    # compass EAST for N-S laterals, NORTH for E-W — placement.cross_axis, sign
    # rule v2). Pins a row of this bench exactly there (others follow at +/-
    # k*spacing inside the window). A pinned
    # bench is the engineer's placement: it skips the depth stagger and is left out of
    # the deal anchor / slack-shift search, so it neither moves nor moves the others.
    offset_ft: float | None = None
    # per-bench min lateral (ft completed); None -> the deal's. A deal tuned for
    # U-turns (7,000 ft on Vault S2) would otherwise cut every 1-mile single stick.
    min_lateral_ft: float | None = None


@dataclass
class ZoneResult:
    formation: str
    target_tvd_ft: float
    stagger_offset_ft: float   # cross-section phase shift applied to this zone
    wells: int
    legs: int


@dataclass
class WineRackReport:
    zones: list[ZoneResult]
    total_wells: int
    total_legs: int
    total_completed_ft: float
    stagger_ft: float
    # min 3-D distance between legs of any two ADJACENT zones (the wine-rack
    # diagonal): sqrt(horizontal_offset^2 + delta_TVD^2). Flags a frac-hit risk.
    # None when no adjacent-zone pair placed (single zone / empty zones).
    min_interzone_offset_ft: float | None
    min_interzone_offset_ok: bool
    note: str = ""
