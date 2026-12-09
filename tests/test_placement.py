import math
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from narvi import (
    ScenarioParams,
    Zone,
    generate_scenario,
    generate_wine_rack,
    synthetic_section,
)


def _params(**kw):
    base = dict(formation="WCA_1", target_tvd_ft=11500, azimuth_deg=0.0,
                spacing_ft=880, setback_ft=200, min_lateral_ft=4000, anchor="center")
    base.update(kw)
    return ScenarioParams(**base)


def test_section_single_laterals_count_and_length():
    parcel = synthetic_section()  # 5,280 ft square, 640 ac
    wells, _, feas = generate_scenario(parcel, _params())
    # center max-packs: the half-spacing-shifted (still centered) phase fits 6 at
    # 880 ft in the 4,880 ft window — one more than a row on the exact midline
    assert feas.placed == 6 and feas.legs == 6
    # 5280 - 2*200 setback = 4880 ft drillable height
    for w in wells:
        assert w.well_type == "single" and len(w.legs) == 1 and w.turn is None
        assert abs(w.completed_lateral_ft - 4880) < 5
        assert w.drilled_lateral_ft == w.completed_lateral_ft  # single == completed


def test_centered_symmetric_spacing():
    parcel = synthetic_section()
    wells, _, _ = generate_scenario(parcel, _params())
    xs = sorted(w.legs[0].gunbarrel_x_ft for w in wells)
    # 6 rows straddling the midline (max-pack), still symmetric about 0
    for got, want in zip(xs, [-2200, -1320, -440, 440, 1320, 2200]):
        assert abs(got - want) < 1


def test_square_section_azimuth_invariant():
    parcel = synthetic_section()
    n0 = generate_scenario(parcel, _params(azimuth_deg=0))[2].placed
    n90 = generate_scenario(parcel, _params(azimuth_deg=90))[2].placed
    assert n0 == n90 == 6  # a square section is symmetric under a 90° rotation


def test_min_length_filters_short_laterals():
    parcel = synthetic_section()
    # a 6,000 ft minimum can't be met in a 4,880 ft window -> zero placed
    wells, _, feas = generate_scenario(parcel, _params(min_lateral_ft=6000))
    assert feas.placed == 0


def test_uturn_pairs_legs_with_turn():
    parcel = synthetic_section()
    # 990 ft leg-to-leg at an explicit 990 ft floor (the default is 1,200); R = 495 ft
    wells, _, feas = generate_scenario(parcel, _params(well_type="uturn", spacing_ft=990, uturn_min_leg_to_leg_ft=990))
    uturns = [w for w in wells if w.well_type == "uturn"]
    singles = [w for w in wells if w.well_type == "single"]
    # 5 legs -> 2 U-turns (4 legs) + 1 single leftover
    assert len(uturns) == 2 and len(singles) == 1
    assert feas.legs == 5
    for w in uturns:
        assert len(w.legs) == 2 and w.turn is not None
        # legs trimmed by R = spacing/2 = 495 ft from the 4,880 ft span
        for leg in w.legs:
            assert abs(leg.length_ft - 4385) < 10
        assert w.turn.radius_ft == 495                          # spacing / 2
        assert abs(w.turn.dls_deg_per_100ft - 11.58) < 0.1      # 5729.58 / 495
        # turn arc is non-producing: drilled = completed + pi*R
        assert w.drilled_lateral_ft > w.completed_lateral_ft
        assert abs((w.drilled_lateral_ft - w.completed_lateral_ft) - math.pi * 495) < 5


def test_uturn_below_floor_falls_back_to_singles():
    parcel = synthetic_section()
    # 880 ft leg-to-leg is below the floor (default 1,200 ft) -> undrillable turn -> singles
    wells, _, feas = generate_scenario(parcel, _params(well_type="uturn", spacing_ft=880))
    assert wells and all(w.well_type == "single" for w in wells)
    assert "floor" in feas.note


def test_uturn_default_floor_is_1200():
    # Michael 2026-12-03: default leg-to-leg floor 1,200 ft (was 990).
    parcel = synthetic_section()
    assert ScenarioParams.__dataclass_fields__["uturn_min_leg_to_leg_ft"].default == 1200.0
    below, _, feas = generate_scenario(parcel, _params(well_type="uturn", spacing_ft=1190))
    assert below and all(w.well_type == "single" for w in below) and "floor" in feas.note
    at, _, _ = generate_scenario(parcel, _params(well_type="uturn", spacing_ft=1200))
    assert any(w.well_type == "uturn" for w in at)


def test_uturn_dp_skip_beats_greedy():
    # Five legs (heels aligned), one short toe at the front: [2000, 6000, 6000,
    # 6000, 6000] ft. Greedy adjacent pairing forms (0,1) = short+full -> sub-min,
    # dropped, then (2,3) compliant, leaving leg 4 a (sub-min) single -> 1 U-turn.
    # The DP skips the short leg 0 and pairs (1,2)+(3,4) -> 2 compliant U-turns.
    from shapely.geometry import Point

    from narvi.generate import _place_uturns
    from narvi.records import FT_PER_M

    p = _params(well_type="uturn", spacing_ft=990, min_lateral_ft=7000, uturn_min_leg_to_leg_ft=990)
    spacing_m = 990 / FT_PER_M
    legs = [(i * spacing_m, 0.0, ft / FT_PER_M)
            for i, ft in enumerate([2000, 6000, 6000, 6000, 6000])]
    wells = _place_uturns(legs, spacing_m, Point(0.0, 0.0), 0.0, (0.0, (0.0, 0.0)), p, True)
    kept_uturns = [w for w in wells
                   if w.well_type == "uturn" and w.completed_lateral_ft >= p.min_lateral_ft]
    assert len(kept_uturns) == 2                       # greedy would yield only 1
    # the dropped short leg survives as a sub-minimum single (filtered downstream)
    assert any(w.well_type == "single" and w.completed_lateral_ft < p.min_lateral_ft
               for w in wells)


def test_uturn_dp_matches_greedy_on_uniform_unit():
    # On a regular section every pairing is compliant and equal, so the DP must
    # reproduce the greedy layout: 2 U-turns + one trailing leftover single.
    parcel = synthetic_section()
    wells, _, feas = generate_scenario(parcel, _params(well_type="uturn", spacing_ft=990, uturn_min_leg_to_leg_ft=990))
    assert len([w for w in wells if w.well_type == "uturn"]) == 2
    assert len([w for w in wells if w.well_type == "single"]) == 1
    assert feas.legs == 5


def test_parcel_from_geojson_repairs_invalid_polygon():
    # A self-intersecting "bowtie" boundary (a common uploaded-shapefile defect)
    # must be repaired on ingest, not crash setback/clip ops or leak a lateral out.
    from narvi.parcel import parcel_from_geojson

    bowtie = {"type": "Polygon", "coordinates": [[
        [-103.80, 31.90], [-103.79, 31.91], [-103.79, 31.90], [-103.80, 31.91],
        [-103.80, 31.90]]]}
    g = parcel_from_geojson(bowtie)
    assert g.is_valid and g.area > 0
    # and it generates without escaping its own boundary
    wells, _, _ = generate_scenario(
        g, _params(azimuth_deg=None, anchor="east", setback_ft=200, min_lateral_ft=1500))
    from shapely.geometry import Point
    ref = g.buffer(1.0)
    for w in wells:
        for leg in w.legs:
            mid = Point((leg.heel_xy[0] + leg.toe_xy[0]) / 2, (leg.heel_xy[1] + leg.toe_xy[1]) / 2)
            assert ref.contains(mid)


def test_west_anchor_azimuth_from_lease_line_keeps_laterals_parallel():
    # A parcel tilted 12 deg: the user anchors off the west line, so the azimuth must
    # come from THAT lease line (not the bbox long axis / a sourced grid), making the
    # laterals exactly parallel to the setback regardless of any azimuth hint passed.
    import math

    from shapely.affinity import rotate as _rot

    from narvi.placement import anchor_edge_azimuth

    parcel = _rot(synthetic_section(5280.0), 12.0, origin="centroid")
    west_az = anchor_edge_azimuth(parcel, "west")
    # a deliberately wrong azimuth hint is overridden by the anchor line
    wells, _, _ = generate_scenario(
        parcel, _params(azimuth_deg=90.0, anchor="west", setback_ft=200, min_lateral_ft=3000))
    assert wells
    assert abs(wells[0].lateral_azimuth_deg - round(west_az, 1)) < 0.1
    for w in wells:
        for leg in w.legs:
            b = math.degrees(math.atan2(leg.toe_xy[0] - leg.heel_xy[0],
                                        leg.toe_xy[1] - leg.heel_xy[1])) % 180.0
            assert abs(b - west_az) < 0.05      # laterals parallel to the lease line


def test_west_anchor_first_lateral_flush_on_setback_line():
    # A parcel whose west edge runs ~1 deg off the lateral azimuth: a constant-cross-
    # section row grazes the SW corner as a degenerate point, so anchoring at the
    # bbox corner would push the first real lateral a whole spacing inside the setback
    # line. The flush anchor must place the westmost leg ~on the E/W setback (200 ft).
    from shapely.affinity import rotate as _rot

    parcel = _rot(synthetic_section(5280.0), 1.0, origin="centroid")  # tilt 1 deg
    az = 1.0  # laterals along the (tilted) grid -> west edge ~parallel to them
    wells, _, _ = generate_scenario(
        parcel, _params(azimuth_deg=az, setback_ft=200, anchor="west", min_lateral_ft=3000))
    # west boundary of the drillable window, in the work CRS
    from narvi.placement import drillable_window
    win = drillable_window(parcel, 200.0)
    minx_e = win.bounds[0]
    westmost = min(min(leg.heel_xy[0], leg.toe_xy[0]) for w in wells for leg in w.legs)
    # the westmost leg sits flush ON the window's west edge (sub-foot after the flush
    # bisection), not a full spacing inside it (old bbox-corner anchor left ~880 ft)
    from narvi.records import FT_PER_M
    assert abs(westmost - minx_e) * FT_PER_M < 5


def test_west_anchor_full_row_on_jogged_section_line():
    # Regression (t_mac_dsu_35_38_e2): a two-section DSU whose west line carries a
    # section-corner jog — the two segments laterally offset a few feet with a
    # hair of bearing difference — turns the row-length profile into a sub-foot-
    # wide ramp from half-length to full. The old flush criterion (>= 90% of the
    # row one spacing in) bisected INTO the ramp and anchored a stick exactly 10%
    # short (9,325 of 10,361 ft) while sub-foot from the setback line. The flush
    # anchor must land a FULL row, still ~on the constraining setback line.
    from shapely.geometry import Polygon

    from narvi.records import FT_PER_M

    mile = 5280.0 / FT_PER_M
    w = 2640.0 / FT_PER_M
    jog = 2.0            # m (~6.6 ft) section-corner offset, east
    tilt = 1.4           # m of extra easting over the north segment (~0.05 deg)
    y_jog = 1.1 * mile   # south segment longer -> it defines the west-anchor bearing
    parcel = Polygon([
        (0.0, 0.0), (w, 0.0), (w, 2 * mile), (jog + tilt, 2 * mile),
        (jog, y_jog), (0.0, y_jog), (0.0, 0.0)])
    wells, _, _ = generate_scenario(parcel, _params(
        azimuth_deg=None, anchor="west", spacing_ft=1200,
        setback_ft=330, setback_ns_ft=100.0, setback_ew_ft=330.0,
        min_lateral_ft=8000))
    assert wells
    lens = sorted(w_.completed_lateral_ft for w_ in wells)
    assert lens[-1] - lens[0] < 50, \
        f"anchored row clipped: {lens[0]:.0f} vs {lens[-1]:.0f} ft"
    # and the anchored row still hangs ~on the constraining (north-segment)
    # setback line — not a whole spacing inside the unit
    west_x = min(min(leg.heel_xy[0], leg.toe_xy[0])
                 for w_ in wells for leg in w_.legs)
    inner_line = (jog + tilt) + 330.0 / FT_PER_M
    assert west_x < inner_line + 3.0


def test_wine_rack_stagger_and_interzone_offset():
    # West anchor preserves the alternating stagger (a center anchor now max-packs
    # each bench, which can converge them to the same cross-section instead).
    parcel = synthetic_section()
    base = _params(well_type="single", anchor="west")  # 880 ft spacing -> stagger 440
    zones = [Zone("WCA_1", 11500), Zone("WCA_2", 11700)]  # dTVD 200
    wells, _, rep = generate_wine_rack(parcel, base, zones)

    assert len(rep.zones) == 2
    assert rep.stagger_ft == 440  # spacing / 2
    z_shallow = next(z for z in rep.zones if z.target_tvd_ft == 11500)
    z_deep = next(z for z in rep.zones if z.target_tvd_ft == 11700)
    assert z_shallow.stagger_offset_ft == 0
    assert z_deep.stagger_offset_ft == 440
    # actual nearest-leg 3-D gap between the staggered zones = sqrt(440^2 + 200^2)
    assert abs(rep.min_interzone_offset_ft - math.hypot(440, 200)) < 1
    assert rep.min_interzone_offset_ok  # 483 ft >= 300 ft min
    # the deep zone's legs sit 440 ft off the shallow zone's (mod spacing)
    sh_x = sorted({round(leg.gunbarrel_x_ft) for w in wells if w.target_tvd_ft == 11500 for leg in w.legs})
    dp_x = sorted({round(leg.gunbarrel_x_ft) for w in wells if w.target_tvd_ft == 11700 for leg in w.legs})
    assert all(any(abs((d - s) % 880 - 440) < 1 for s in sh_x) for d in dp_x)


def test_asymmetric_setback_shortens_ns_laterals():
    parcel = synthetic_section()  # axis-aligned 5,280 ft square
    # az=0 -> N-S laterals; the N/S setback controls their length
    uni, _, _ = generate_scenario(parcel, _params())  # uniform 200
    asy, _, _ = generate_scenario(parcel, _params(setback_ns_ft=600, setback_ew_ft=200))
    assert abs(uni[0].legs[0].length_ft - 4880) < 10   # 5280 - 2*200
    assert abs(asy[0].legs[0].length_ft - 4080) < 30   # 5280 - 2*600 (N/S setback)


def _rect_parcel(w_ft, h_ft):
    from shapely.affinity import scale
    sq = synthetic_section(5280.0)
    return scale(sq, xfact=w_ft / 5280.0, yfact=h_ft / 5280.0, origin=sq.centroid)


def test_drop_slivers_removes_subacre_parts():
    from shapely.geometry import MultiPolygon, box

    from narvi.placement import _drop_slivers

    big = box(0.0, 0.0, 1000.0, 1000.0)             # 1e6 m^2 (~247 ac)
    sliver = box(5000.0, 5000.0, 5000.5, 5000.5)    # 0.25 m^2, far away
    # one real part + a sliver -> collapses to the real Polygon
    out = _drop_slivers(MultiPolygon([big, sliver]))
    assert out.geom_type == "Polygon" and abs(out.area - big.area) < 1.0
    # two real parts -> kept as a MultiPolygon (a genuinely split window survives)
    big2 = box(3000.0, 0.0, 4000.0, 1000.0)
    out2 = _drop_slivers(MultiPolygon([big, big2, sliver]))
    assert out2.geom_type == "MultiPolygon" and len(out2.geoms) == 2
    # a plain Polygon passes through untouched
    assert _drop_slivers(big) is big
    # nothing above the 1-ac floor -> returned unchanged (no real drillable window,
    # so the caller's is_empty / zero-placement path still fires downstream)
    only_slivers = MultiPolygon([sliver, box(1.0, 1.0, 1.2, 1.2)])
    assert _drop_slivers(only_slivers).geom_type == "MultiPolygon"


def test_asymmetric_setback_sliver_does_not_zero_out_generation():
    # Regression (broTime 11-14): a real DSU whose 100 ft N/S + 330 ft E/W setback
    # split a 0.0-ac sliver off the drillable window. That sliver corrupted the
    # whole-geometry bounds/centroid in laterals_rotated, collapsing WCB_2 placement
    # to ZERO at the deal azimuth (162.5 deg) — even though the geometry robustly
    # fits several 10,000 ft laterals. Two coupled defects: (1) the sliver had to be
    # dropped, and (2) the wine-rack's auto-resolved W/E deal anchor must not hijack
    # the azimuth to the lease-line edge (~161.1 deg, itself a dropout azimuth).
    from narvi.parcel import parcel_from_geojson
    from narvi.placement import drillable_window

    aoi = {"type": "Polygon", "coordinates": [[
        [-103.3556169, 31.8501977], [-103.3394122, 31.8547099],
        [-103.3288862, 31.8270637], [-103.3450682, 31.8226267],
        [-103.3556169, 31.8501977]]]}
    parcel = parcel_from_geojson(aoi)

    win = drillable_window(parcel, 100.0, 330.0)   # asymmetric -> strip subtraction
    parts = list(win.geoms) if win.geom_type == "MultiPolygon" else [win]
    assert all(pt.area / 4046.8564224 >= 1.0 for pt in parts)   # no sub-acre shard

    base = ScenarioParams(
        formation="WCB_2", target_tvd_ft=13000.0, azimuth_deg=162.5,
        well_type="single", objective="max_lateral", anchor="auto",
        spacing_ft=1200.0, setback_ft=330.0, setback_ns_ft=100.0,
        setback_ew_ft=330.0, min_lateral_ft=4000.0)
    zones = [Zone("WCB_2", 13000.0, spacing_ft=1320.0)]
    wells, _, rep = generate_wine_rack(parcel, base, zones)
    assert rep.total_wells == 4                     # was 0 before the fixes
    # the locked deal azimuth stands; the edge (~161.1 deg) did NOT override it
    assert all(abs(w.lateral_azimuth_deg - 162.5) < 0.1 for w in wells)


def test_wine_rack_uturn_floor_gates_on_zone_spacing_not_default():
    # Regression (theCan_44): the deal-level "default spacing" is only a FALLBACK —
    # a bench's own spacing places its wells. With default 880 (< 990 floor) and the
    # bench at 1200, the zones placed U-turns while the report claimed
    # "[U-turn spacing 880 < 990 ft floor -> singles]" — the false failure message
    # the user acted on. Gate + note must follow the zone spacing.
    parcel = synthetic_section()
    base = _params(well_type="uturn", spacing_ft=880, anchor="east")   # default < floor
    zones = [Zone("WCA_1", 12175, spacing_ft=1200.0)]                  # bench >= floor
    wells, _, rep = generate_wine_rack(parcel, base, zones)
    assert any(w.well_type == "uturn" for w in wells)
    assert "floor" not in rep.note                     # no false "-> singles" flag
    assert rep.stagger_ft == 600                       # zone spacing / 2, not 440

    # and the inverse: default >= floor but the bench BELOW it -> singles, flagged
    base2 = _params(well_type="uturn", spacing_ft=1200, anchor="east")
    zones2 = [Zone("WCA_1", 12175, spacing_ft=880.0)]
    wells2, _, rep2 = generate_wine_rack(parcel, base2, zones2)
    assert wells2 and all(w.well_type == "single" for w in wells2)
    assert "floor" in rep2.note and "WCA_1 880" in rep2.note


def test_uturn_east_anchor_leftover_lands_on_far_side():
    # Regression (theCan_44 @ 990 ft, anchor east, min lateral 9,000): with an odd
    # row count the pairing DP's tie-leftover single sat at the list end — which on
    # some parcel orientations is the ANCHORED east end. The min-lateral cut then
    # deleted exactly the east-flush leg, leaving a west-hugging pattern that looked
    # like the anchor was ignored. Pairing must start at the anchored end so the
    # leftover (and any drop) lands on the far side.
    parcel = synthetic_section()   # 5,280 ft square; window 4,880 after 200 setback
    wells, _, feas = generate_scenario(parcel, _params(
        well_type="uturn", spacing_ft=990, anchor="east", min_lateral_ft=8000, uturn_min_leg_to_leg_ft=990))
    # 5 rows -> 2 U-turns (2 x (4880-495) = 8,770 >= 8,000) + 1 single (4,880) dropped
    assert len(wells) == 2 and all(w.well_type == "uturn" for w in wells)
    assert feas.dropped == 1
    gbs = [leg.gunbarrel_x_ft for w in wells for leg in w.legs]
    # the EAST-flush leg (window half-span 2,440 ft; +offset = east at az 0) is kept;
    # the dropped leftover is the westmost row
    assert max(gbs) > 2400
    assert min(gbs) > -1000                      # west rows -1520/-530: -1520 dropped


def test_wine_rack_note_surfaces_min_lateral_drops():
    # A bench whose wells all fall to the min-lateral cut must say so in the report
    # note — a bare "0 wells" (theCan_44 @ 1,200 ft with min lateral 9,000, u-turns
    # completing ~8,980 ft) reads as a generator failure instead of a filter.
    parcel = synthetic_section()
    base = _params(well_type="uturn", spacing_ft=1200, anchor="east", min_lateral_ft=9000)
    wells, _, rep = generate_wine_rack(parcel, base, [Zone("WCA_1", 12175, spacing_ft=1200.0)])
    assert rep.total_wells == 0
    assert "min lateral dropped" in rep.note     # explains the zero


def test_objective_max_count_vs_max_lateral():
    parcel = _rect_parcel(10560, 5280)  # 2 mi (E-W) x 1 mi (N-S)
    base = dict(formation="X", target_tvd_ft=1.0, spacing_ft=880, setback_ft=200, min_lateral_ft=4000)
    lat_w, _, lat_f = generate_scenario(parcel, ScenarioParams(objective="max_lateral", **base))
    cnt_w, _, cnt_f = generate_scenario(parcel, ScenarioParams(objective="max_count", **base))
    # max_count fits more (shorter) laterals; max_lateral runs the long axis -> longer
    assert cnt_f.legs > lat_f.legs
    avg_lat = sum(w.legs[0].length_ft for w in lat_w) / len(lat_w)
    avg_cnt = sum(w.legs[0].length_ft for w in cnt_w) / len(cnt_w)
    assert avg_lat > avg_cnt


def test_wine_rack_uturn_zones_stagger_not_stack():
    # Regression (Castaway half-sections): with an auto anchor resolving to center,
    # each zone's dual-phase center try re-chose the max-footage phase PER ZONE, so
    # every 1,200 ft U-turn zone converged to the same cross-section — stacked
    # benches, zero horizontal offset, separated only by dTVD. Zones must place at
    # their stagger phase; the deal anchor must be judged on the staggered zones.
    parcel = _rect_parcel(5280, 2640)              # E-W half-section (N2/S2 shape)
    base = _params(well_type="uturn", spacing_ft=1200, setback_ft=330,
                   azimuth_deg=90.0, anchor="auto", min_lateral_ft=4000)
    zones = [Zone("BS3_S", 11364, spacing_ft=1200.0),
             Zone("WCA_2", 11663, spacing_ft=1200.0),
             Zone("WCB_1", 12024, spacing_ft=1200.0)]
    wells, _, rep = generate_wine_rack(parcel, base, zones)

    # every zone fits one full U-turn in the 1,980 ft cross-window
    by_zone = {}
    for w in wells:
        by_zone.setdefault(w.target_tvd_ft, []).append(w)
    assert set(by_zone) == {11364.0, 11663.0, 12024.0}
    assert all(len(ws) == 1 and ws[0].well_type == "uturn" for ws in by_zone.values())

    # adjacent zones must NOT share a cross-section: offset by the 600 ft stagger
    xs = {tvd: sorted(round(leg.gunbarrel_x_ft) for leg in ws[0].legs)
          for tvd, ws in by_zone.items()}
    assert xs[11364.0] != xs[11663.0]
    d = abs(xs[11663.0][0] - xs[11364.0][0])
    assert abs(d - 600) < 1
    # true 3-D nearest-leg gap reported (not zero-horizontal stacking)
    assert rep.min_interzone_offset_ft is not None and rep.min_interzone_offset_ft > 600


def test_auto_anchor_snaps_sourced_azimuth_to_lease_line():
    # Regression (hula_hoop_dsu_46): the sourced neighborhood-grid azimuth ran a
    # fraction of a degree off the parcel's own west line, so the flush row touched
    # the setback at one end and drifted ~25 ft off it at the other. A SOURCED
    # bearing is advisory: auto's west/east candidates run at their lease line's
    # own bearing and take a footage tie, so the winner is exactly line-parallel.
    from shapely.affinity import rotate as _rot

    from narvi.placement import anchor_edge_azimuth

    parcel = _rot(synthetic_section(5280.0), 12.0, origin="centroid")
    west_az = anchor_edge_azimuth(parcel, "west")
    wells, _, feas = generate_scenario(parcel, _params(
        azimuth_deg=west_az + 0.4, azimuth_sourced=True, anchor="auto",
        setback_ft=200, min_lateral_ft=3000))
    assert wells
    assert abs(wells[0].lateral_azimuth_deg - round(west_az, 1)) < 0.1
    assert "line)" in feas.note
    for w in wells:
        for leg in w.legs:
            b = math.degrees(math.atan2(leg.toe_xy[0] - leg.heel_xy[0],
                                        leg.toe_xy[1] - leg.heel_xy[1])) % 180.0
            assert abs(b - west_az) < 0.05   # laterals parallel to the lease line


def test_auto_anchor_never_snaps_a_stipulated_azimuth():
    # A user-typed override (azimuth_sourced defaults False) is a decision of
    # record — auto's edge candidates must run at the stipulated bearing.
    from shapely.affinity import rotate as _rot

    from narvi.placement import anchor_edge_azimuth

    parcel = _rot(synthetic_section(5280.0), 12.0, origin="centroid")
    az0 = anchor_edge_azimuth(parcel, "west") + 0.4
    wells, _, feas = generate_scenario(parcel, _params(
        azimuth_deg=az0, anchor="auto", setback_ft=200, min_lateral_ft=3000))
    assert wells
    assert all(abs(w.lateral_azimuth_deg - round(az0 % 180.0, 1)) < 0.05 for w in wells)
    assert "line)" not in feas.note


def test_edge_snap_gate_rejects_cross_grid_bearing():
    # A sourced bearing tens of degrees off the lease line is a development
    # direction, not drift (broTime: the edge was a dropout bearing) — no snap.
    from shapely.affinity import rotate as _rot

    parcel = _rot(synthetic_section(5280.0), 12.0, origin="centroid")
    wells, _, feas = generate_scenario(parcel, _params(
        azimuth_deg=42.0, azimuth_sourced=True, anchor="auto",
        setback_ft=200, min_lateral_ft=3000))
    assert wells
    assert all(abs(w.lateral_azimuth_deg - 42.0) < 0.05 for w in wells)
    assert "line)" not in feas.note


def test_wine_rack_deal_azimuth_snaps_to_lease_line_when_sourced():
    # The deal resolves the bearing ONCE: when the anchor competition's winner is
    # an edge-hung candidate under a sourced azimuth, every zone shares the lease
    # line's bearing (a dropout edge would lose the footage competition instead).
    from shapely.affinity import rotate as _rot

    from narvi.placement import anchor_edge_azimuth

    parcel = _rot(synthetic_section(5280.0), 12.0, origin="centroid")
    west_az = anchor_edge_azimuth(parcel, "west")
    base = _params(azimuth_deg=west_az + 0.4, azimuth_sourced=True, anchor="auto",
                   setback_ft=200, min_lateral_ft=3000)
    zones = [Zone("WCA_1", 11500), Zone("WCA_2", 11700)]
    wells, _, rep = generate_wine_rack(parcel, base, zones)
    assert wells and len(rep.zones) == 2
    assert all(abs(w.lateral_azimuth_deg - round(west_az, 1)) < 0.1 for w in wells)


def test_wine_rack_slack_shift_avoids_boundary_clipped_stick():
    # Regression (Castaway S2 sec 35, the real tract): a survey tract a few
    # degrees off the lateral bearing clips the far boundary row short — the
    # flush anchor only guarantees the ANCHORED row is full; the pattern's far
    # end landed in the opposite edge's clipped band (two U-turn legs at 3,888 ft
    # vs 4,388 ft full) while cross-axis slack sat unused. Auto anchor must
    # slide the whole deal (ONE shared delta — stagger preserved) to full-length
    # rows; a stipulated anchor stays put.
    from dataclasses import replace

    from shapely.geometry import Polygon

    parcel = Polygon([  # castaway_2 in the work CRS (UTM 13N, m)
        (671220.2, 3509056.2), (672717.3, 3509561.9), (672975.5, 3508798.9),
        (671475.5, 3508296.9), (671220.2, 3509056.2)])
    base = _params(formation="X", well_type="uturn", spacing_ft=1200,
                   setback_ft=330, setback_ns_ft=330.0, setback_ew_ft=100.0,
                   azimuth_deg=71.3, anchor="auto", min_lateral_ft=4000)
    zones = [Zone("BS3_S", 11364, spacing_ft=1200.0),
             Zone("WCA_2", 11663, spacing_ft=1200.0),
             Zone("WCB_1", 12024, spacing_ft=1200.0)]
    wells, _, rep = generate_wine_rack(parcel, base, zones)

    assert len(wells) == 3 and all(w.well_type == "uturn" for w in wells)
    # every leg full length (~4,385-4,389 ft); the clipped pair read 3,888 ft
    min_leg = min(leg.length_ft for w in wells for leg in w.legs)
    assert min_leg > 4300, f"boundary-clipped leg survived: {min_leg:.0f} ft"
    assert "slack-shifted" in rep.note
    # zones still wine-racked (stagger preserved through the shared shift)
    xs = {w.formation: sorted(round(leg.gunbarrel_x_ft) for leg in w.legs) for w in wells}
    assert xs["BS3_S"] != xs["WCA_2"]

    # stipulated center anchor: no shift (design intent respected)
    _, _, rep_c = generate_wine_rack(parcel, replace(base, anchor="center"), zones)
    assert "slack-shifted" not in rep_c.note


def test_wine_rack_mixes_uturn_and_single_benches():
    # Vault S2 (2026-10-05): U-turn BS1_S/BS3_C with a straight WCA_1 stick under
    # them. The bench override places singles in WCA_1 only; the U-turn benches and
    # the deal turn end are unaffected, and the report calls the stack mixed.
    parcel = _rect_parcel(5280, 2640)              # E-W half-section
    base = _params(well_type="uturn", spacing_ft=1320, setback_ft=330,
                   azimuth_deg=90.0, anchor="auto", min_lateral_ft=4000)
    zones = [Zone("BS1_S", 9795, spacing_ft=1320.0),
             Zone("BS3_C", 11136, spacing_ft=1320.0),
             Zone("WCA_1", 11800, spacing_ft=1320.0, well_type="single")]
    wells, _, rep = generate_wine_rack(parcel, base, zones)
    by = {}
    for w in wells:
        by.setdefault(w.formation, []).append(w)
    assert all(w.well_type == "uturn" and len(w.legs) == 2 for f in ("BS1_S", "BS3_C")
               for w in by[f])
    assert by["WCA_1"] and all(
        w.well_type == "single" and len(w.legs) == 1 and w.turn is None for w in by["WCA_1"])
    assert "mixed" in rep.note and "floor" not in rep.note
    # same U-turn geometry as the all-U-turn stack: the single bench doesn't move them
    ref, _, _ = generate_wine_rack(parcel, base, zones[:2])
    leg_x = lambda ws: sorted(round(l.gunbarrel_x_ft) for w in ws for l in w.legs)  # noqa: E731
    assert leg_x([w for w in wells if w.formation != "WCA_1"]) == leg_x(ref)


def test_wine_rack_uturn_bench_override_on_single_deal():
    # inverse: deal default single, one bench overridden to U-turn
    parcel = _rect_parcel(5280, 2640)
    base = _params(well_type="single", spacing_ft=1320, setback_ft=330,
                   azimuth_deg=90.0, anchor="auto", min_lateral_ft=4000)
    zones = [Zone("BS1_S", 9795, spacing_ft=1320.0, well_type="uturn"),
             Zone("WCA_1", 11800, spacing_ft=1320.0)]
    wells, _, rep = generate_wine_rack(parcel, base, zones)
    assert {w.well_type for w in wells if w.formation == "BS1_S"} == {"uturn"}
    assert {w.well_type for w in wells if w.formation == "WCA_1"} == {"single"}
    # the U-turn floor still gates an overridden bench (880 < 990 -> singles, flagged)
    wells2, _, rep2 = generate_wine_rack(parcel, base, [
        Zone("BS1_S", 9795, spacing_ft=880.0, well_type="uturn")])
    assert all(w.well_type == "single" for w in wells2)
    assert "BS1_S 880" in rep2.note


def test_pinned_bench_lands_exactly_at_offset():
    # A manual per-bench offset puts a row exactly at that gunbarrel position
    # (others at +/- k*spacing), at a grid azimuth and at an oblique one (the
    # rotated-frame <-> gunbarrel sign/origin mapping is the thing under test).
    for az, target in ((90.0, -660.0), (71.3, -660.0), (30.0, 410.0), (0.0, 250.0)):
        parcel = _rect_parcel(5280, 2640) if az != 0.0 else synthetic_section()
        base = _params(well_type="single", spacing_ft=1320, setback_ft=330,
                       azimuth_deg=az, anchor="auto", min_lateral_ft=1000)
        wells, _, rep = generate_wine_rack(parcel, base, [
            Zone("WCA_1", 11800, spacing_ft=1320.0, offset_ft=target)])
        xs = sorted(l.gunbarrel_x_ft for w in wells for l in w.legs)
        assert xs, az
        assert min(abs(x - target) for x in xs) < 1.0, (az, xs)
        assert all(abs(((x - target) / 1320.0) - round((x - target) / 1320.0)) < 1e-3
                   for x in xs), (az, xs)
        assert f"WCA_1 at {target:+.0f} ft" in rep.note


def test_pinned_bench_does_not_move_the_others():
    # Vault S2: U-turn BS1_S/BS3_C + a single WCA_1 pinned away from the 1H. The
    # pinned bench is out of the anchor/slack-shift search and keeps the others'
    # depth-alternation index — so the U-turn benches place exactly as without it,
    # whether the pinned bench is the deepest or the shallowest.
    parcel = _rect_parcel(5280, 2640)
    # rows parallel to the long side (the oblique mapping is covered above; an
    # oblique row across this axis-aligned box is a sub-min-lateral chord)
    base = _params(well_type="uturn", spacing_ft=1320, setback_ft=330,
                   azimuth_deg=90.0, anchor="auto", min_lateral_ft=4000)
    us = [Zone("BS1_S", 9795, spacing_ft=1320.0), Zone("BS3_C", 11136, spacing_ft=1320.0)]
    ref, _, _ = generate_wine_rack(parcel, base, us)
    leg_x = lambda ws: sorted(round(l.gunbarrel_x_ft) for w in ws for l in w.legs)  # noqa: E731
    for pin_tvd in (11800.0, 9000.0):
        pin = Zone("WCA_1", pin_tvd, spacing_ft=1320.0, well_type="single", offset_ft=-660.0)
        wells, _, _ = generate_wine_rack(parcel, base, us + [pin])
        assert leg_x([w for w in wells if w.formation != "WCA_1"]) == leg_x(ref), pin_tvd
        assert any(abs(l.gunbarrel_x_ft + 660) < 1.0
                   for w in wells if w.formation == "WCA_1" for l in w.legs)


def test_bench_min_lateral_override_keeps_single_sticks():
    # a U-turn-tuned deal min lateral (7,000 ft) cuts every 1-mile single; the
    # bench's own min lateral lets the pinned single place while U-turns still gate
    parcel = _rect_parcel(5280, 2640)
    base = _params(well_type="uturn", spacing_ft=1320, setback_ft=330,
                   azimuth_deg=90.0, anchor="auto", min_lateral_ft=7000)
    pin = dict(spacing_ft=1320.0, well_type="single", offset_ft=-660.0)
    cut, _, rep = generate_wine_rack(parcel, base, [Zone("WCA_1", 11800, **pin)])
    assert not cut and "min lateral dropped" in rep.note
    kept, _, _ = generate_wine_rack(parcel, base, [
        Zone("BS1_S", 9795, spacing_ft=1320.0),
        Zone("WCA_1", 11800, min_lateral_ft=4000.0, **pin)])
    assert any(w.formation == "WCA_1" for w in kept)
    assert all(w.completed_lateral_ft >= 7000 for w in kept if w.formation == "BS1_S")


def _jogged_parcel():
    """Two sections tall; the west line steps 150 ft east over the north 40 %,
    so a row hung within 150 ft of the west line loses its north end."""
    from shapely.geometry import Polygon
    m = 1.0 / 3.280839895
    return Polygon([(0, 0), (5280 * m, 0), (5280 * m, 10560 * m),
                    (150 * m, 10560 * m), (150 * m, 6336 * m), (0, 6336 * m)])


def test_clipped_edge_row_is_flagged_not_moved():
    from narvi.generate import CLIP_NOTE_PREFIX, clipped_row_notes
    parcel = _jogged_parcel()
    # a centre-hung pattern shifted so its west row lands 45 ft inside the
    # south setback line: inside the 150 ft jog, so the north end is cut off
    p = _params(spacing_ft=1320, anchor="center", min_lateral_ft=4000)
    wells, window, _ = generate_scenario(parcel, p, row_offset_ft=-250.0,
                                         optimize_phase=False)
    by_x = sorted(wells, key=lambda w: w.legs[0].gunbarrel_x_ft)
    edge, nxt = by_x[0], by_x[1]
    assert edge.completed_lateral_ft < 0.9 * nxt.completed_lateral_ft   # fixture clips
    before = [(w.well_name, w.legs[0].heel_xy, w.legs[0].toe_xy) for w in wells]
    notes = clipped_row_notes(window, wells)
    assert len(notes) == 1
    n = notes[0]
    assert n.startswith(CLIP_NOTE_PREFIX) and edge.well_name in n
    assert "west setback line" in n and "105 ft toward the interior" in n
    # flag only: nothing moved
    assert before == [(w.well_name, w.legs[0].heel_xy, w.legs[0].toe_xy) for w in wells]


def test_clean_unit_and_real_cutout_notes():
    from shapely.geometry import Polygon
    from narvi.generate import clipped_row_notes
    wells, window, _ = generate_scenario(synthetic_section(), _params())
    assert clipped_row_notes(window, wells) == []
    # NW quarter missing: the short west rows are a cutout, no small move fixes it
    m = 1.0 / 3.280839895
    parcel = Polygon([(0, 0), (5280 * m, 0), (5280 * m, 10560 * m),
                      (2640 * m, 10560 * m), (2640 * m, 5280 * m), (0, 5280 * m)])
    wells, window, _ = generate_scenario(
        parcel, _params(spacing_ft=1320, anchor="west", min_lateral_ft=4000))
    assert clipped_row_notes(window, wells) == []      # edge row matches its neighbour
    # cull the interior short row: the edge row now sits beside a full row
    short = sorted(wells, key=lambda w: w.legs[0].gunbarrel_x_ft)
    kept = [short[0]] + [w for w in wells if w.completed_lateral_ft > 8000]
    notes = clipped_row_notes(window, kept)
    assert len(notes) == 1 and "a cutout, not a graze" in notes[0]
