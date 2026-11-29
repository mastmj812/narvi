"""DB-free tests: the 660 ft PDP standoff flag covers adopted BOX sticks.

The rule is narvi.proximity.apply_pdp_standoff (co-extent overlap, 3-D gap);
these pin WHO is judged (generated wells and adopted BOX sticks, every leg of
a U-turn) and that the flag never removes a well from the plan."""

from dataclasses import asdict

from shapely.geometry import box

from app import engine as eng
from app.api import scenarios as sc
from app.models import SaveCurateRequest
from narvi.records import InventoryWell, Leg

FT = 0.3048
PARCEL = box(-800.0, -400.0, 800.0, 400.0)


def _leg(heel_ft, toe_ft):
    return Leg(heel_xy=(heel_ft[0] * FT, heel_ft[1] * FT),
               toe_xy=(toe_ft[0] * FT, toe_ft[1] * FT),
               heel_lonlat=(0.0, 0.0), toe_lonlat=(0.0, 0.0),
               length_ft=5000.0, gunbarrel_x_ft=0.0)


def _well(name, tvd, legs, category, formation="WCA_1", context=False):
    w = InventoryWell(
        scenario_id="", deal_id="", well_name=name,
        well_type="uturn" if len(legs) == 2 else "single", formation=formation,
        target_tvd_ft=tvd, lateral_azimuth_deg=90.0, legs=legs, turn=None,
        completed_lateral_ft=5000.0 * len(legs), drilled_lateral_ft=5000.0 * len(legs),
        nearest_neighbor_spacing_ft=0.0, setback_ft=0.0, category=category)
    w.context = context
    return w


# one producer at cross +1,000 ft, 11,900 ft TVD, running the unit's length
PARENT = _well("4230100001", 11900.0, [_leg((-2500, 1000), (2500, 1000))], "pdp", "WCB_1")


def _patch_pdp(monkeypatch, calls=None):
    def fake(conn, parcel, buffer_ft, categories, min_overlap_frac=0.30, **kw):
        if calls is not None:
            calls.append((buffer_ft, categories, min_overlap_frac))
        return [PARENT], 90.0
    monkeypatch.setattr(eng, "inventory_from_warehouse", fake)


def test_adopted_box_stick_gets_the_same_flag_as_a_generated_well(monkeypatch):
    calls = []
    _patch_pdp(monkeypatch, calls)
    legs = lambda: [_leg((-2500, 800), (2500, 800))]          # 200 ft across, 100 ft above
    gen = _well("WCA_1-01", 11800.0, legs(), "generated")
    stick = _well("BOX-10000123", 11800.0, legs(), "box")
    notes = eng.check_pdp_standoff(None, PARCEL, [gen, stick])
    assert stick.pdp_gap_ft == gen.pdp_gap_ft == 223.6        # hypot(200, 100)
    assert stick.pdp_gap_horiz_ft == 200.0 and stick.pdp_gap_dtvd_ft == 100.0
    assert stick.pdp_gap_well == "4230100001"
    assert len(notes) == 2 and any("BOX-10000123" in n and "frac-hit" in n for n in notes)
    # the same producer ring a generated well is checked against
    assert calls == [(eng.PDP_STANDOFF_BUFFER_FT, ("pdp",), 0.0)]


def test_uturn_box_stick_is_flagged_by_either_leg(monkeypatch):
    _patch_pdp(monkeypatch)
    far, near = _leg((-2500, -1500), (2500, -1500)), _leg((2500, 700), (-2500, 700))
    for legs in ([far, near], [near, far]):                   # leg order must not matter
        u = _well("BOX-10000200", 11900.0, list(legs), "box")
        notes = eng.check_pdp_standoff(None, PARCEL, [u])
        assert u.pdp_gap_ft == 300.0 and u.pdp_gap_dtvd_ft == 0.0
        assert len(notes) == 1 and "BOX-10000200" in notes[0]
    clear = _well("BOX-10000201", 11900.0, [far, _leg((2500, -2400), (-2500, -2400))], "box")
    notes = eng.check_pdp_standoff(None, PARCEL, [clear])
    assert clear.pdp_gap_ft > eng.DEFAULT_PDP_STANDOFF_FT
    assert len(notes) == 1 and "no planned well within 660 ft" in notes[0]


def test_flag_never_culls_and_producers_are_not_judged(monkeypatch):
    _patch_pdp(monkeypatch)
    stick = _well("BOX-10000300", 11900.0, [_leg((-2500, 990), (2500, 990))], "box")   # 10 ft off
    pdp = _well("4230100002", 11900.0, [_leg((-2500, 950), (2500, 950))], "pdp")
    ctx = _well("4230100003", 11900.0, [_leg((-2500, 900), (2500, 900))], "pdp", context=True)
    wells = [stick, pdp, ctx]
    before = [id(w) for w in wells]
    notes = eng.check_pdp_standoff(None, PARCEL, wells)
    assert [id(w) for w in wells] == before                   # nothing dropped, nothing reordered
    assert stick.pdp_gap_ft == 10.0 and len(notes) == 1
    assert pdp.pdp_gap_ft is None and ctx.pdp_gap_ft is None   # a producer is never "planned"


def test_no_planned_well_means_no_query(monkeypatch):
    def boom(*a, **k):
        raise AssertionError("no producer read without a planned well")
    monkeypatch.setattr(eng, "inventory_from_warehouse", boom)
    assert eng.check_pdp_standoff(None, PARCEL, [PARENT]) == []


def test_curate_save_persists_the_flag_on_kept_box_sticks(monkeypatch):
    """A curated baseline (kept BOX sticks, no generate run) carries the annotation
    and the note; the flagged stick is still in the saved wells."""
    _patch_pdp(monkeypatch)
    stick = _well("BOX-10000400", 11800.0, [_leg((-2500, 800), (2500, 800))], "box")
    other = _well("BOX-10000401", 11800.0, [_leg((-2500, -2000), (2500, -2000))], "box")
    monkeypatch.setattr(sc, "parcel_from_geojson", lambda g: PARCEL)
    monkeypatch.setattr(sc, "inventory_from_warehouse", lambda *a, **k: ([stick, other, PARENT], 90.0))
    for name in ("_guard_override_drop", "_classify_for_handoff", "apply_novi_rep"):
        monkeypatch.setattr(sc, name, lambda *a, **k: None)
    req = SaveCurateRequest(
        deal_id="d", scenario_id="s", parcel={"type": "Polygon", "coordinates": []},
        kept_benches=["WCA_1", "WCB_1"])
    ps = sc.prepare_curate(req, None)
    assert [w.well_name for w in ps.wells] == ["BOX-10000400", "BOX-10000401", "4230100001"]
    # persist.save_scenario stores asdict(well) as the row's detail
    assert asdict(stick)["pdp_gap_ft"] == 223.6 and asdict(stick)["pdp_gap_well"] == "4230100001"
    assert other.pdp_gap_ft > 660.0
    notes = ps.summary["warehouse_notes"]
    assert len(notes) == 1 and "BOX-10000400" in notes[0] and "frac-hit" in notes[0]
