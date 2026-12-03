"""Backend smoke tests via FastAPI TestClient. The /generate path is pure
geometry (no DB); warehouse/scenarios endpoints need the live warehouse and are
covered by the narvi library tests + manual checks."""

from shapely.geometry import mapping

from fastapi.testclient import TestClient
from narvi import synthetic_section
from narvi.viz import _to_wgs_geom

from app.main import app

client = TestClient(app)


def _synthetic_parcel_geojson():
    return mapping(_to_wgs_geom(synthetic_section()))


def test_health():
    r = client.get("/api/health")
    assert r.status_code == 200
    assert r.json()["status"] == "ok"


def test_generate_single_returns_geojson_and_gunbarrel():
    body = {
        "parcel": _synthetic_parcel_geojson(),
        # center anchor max-packs the 4,880 ft window at 880 ft -> 6 laterals
        "params": {"spacing_ft": 880, "setback_ft": 200, "formation": "WCA_1",
                   "target_tvd_ft": 11500, "azimuth_deg": 0.0, "anchor": "center"},
        "mode": "single",
    }
    r = client.post("/api/generate", json=body)
    assert r.status_code == 200
    d = r.json()
    assert d["placed_wells"] == 6 and d["placed_legs"] == 6
    kinds = [f["properties"]["kind"] for f in d["geojson"]["features"]]
    assert kinds.count("leg") == 6 and kinds.count("parcel") == 1
    assert len(d["gunbarrel"]["points"]) == 6


def test_generate_uturn_has_turns():
    body = {
        "parcel": _synthetic_parcel_geojson(),
        "params": {"spacing_ft": 990, "setback_ft": 200, "formation": "WCA_1",
                   "target_tvd_ft": 11500, "azimuth_deg": 0.0, "well_type": "uturn",
                       "uturn_min_leg_to_leg_ft": 990},
        "mode": "single",
    }
    r = client.post("/api/generate", json=body)
    assert r.status_code == 200
    d = r.json()
    turns = [f for f in d["geojson"]["features"] if f["properties"]["kind"] == "turn"]
    assert len(turns) == 2


def test_export_shapefile_inventory_only():
    # generate a real scenario, then round-trip its FC through the shapefile
    # endpoint with a PDP leg spliced in — the zip must exclude it
    gen = client.post("/api/generate", json={
        "parcel": _synthetic_parcel_geojson(),
        "params": {"spacing_ft": 880, "setback_ft": 200, "formation": "WCA_1",
                   "target_tvd_ft": 11500, "azimuth_deg": 0.0, "anchor": "center"},
        "mode": "single",
    }).json()
    fc = gen["geojson"]
    pdp = {
        "type": "Feature",
        "geometry": {"type": "LineString", "coordinates": [[-104.1, 32.0], [-104.1, 32.03]]},
        "properties": {"kind": "leg", "well_name": "existing_pdp", "category": "pdp"},
    }
    fc["features"].append(pdp)

    r = client.post("/api/export/shapefile", json={"geojson": fc, "layer_name": "unit_a"})
    assert r.status_code == 200
    assert r.headers["content-type"] == "application/zip"
    assert 'filename="unit_a.zip"' in r.headers["content-disposition"]

    import io
    import zipfile

    import shapefile

    z = zipfile.ZipFile(io.BytesIO(r.content))
    assert {"unit_a.shp", "unit_a.shx", "unit_a.dbf", "unit_a.prj", "unit_a.cpg"} <= set(z.namelist())
    sf = shapefile.Reader(shp=io.BytesIO(z.read("unit_a.shp")),
                          shx=io.BytesIO(z.read("unit_a.shx")),
                          dbf=io.BytesIO(z.read("unit_a.dbf")))
    assert len(sf) == 6  # the 6 generated legs; the spliced PDP leg is excluded
    assert all(rec["CATEGORY"] == "generated" for rec in sf.records())


def test_export_shapefile_pdp_only_is_400():
    fc = {"type": "FeatureCollection", "features": [{
        "type": "Feature",
        "geometry": {"type": "LineString", "coordinates": [[-104.1, 32.0], [-104.1, 32.03]]},
        "properties": {"kind": "leg", "well_name": "existing_pdp", "category": "pdp"},
    }]}
    r = client.post("/api/export/shapefile", json={"geojson": fc})
    assert r.status_code == 400
    assert "no inventory sticks" in r.json()["detail"]


def test_generate_winerack_requires_zones():
    body = {
        "parcel": _synthetic_parcel_geojson(),
        "params": {"spacing_ft": 880, "setback_ft": 200},
        "mode": "winerack",
    }
    r = client.post("/api/generate", json=body)
    assert r.status_code == 400  # no zones and no source_tvd


def _half_section_geojson():
    from shapely.affinity import scale

    sq = synthetic_section(5280.0)
    return mapping(_to_wgs_geom(scale(sq, xfact=1.0, yfact=0.5, origin=sq.centroid)))


def test_feasibility_with_stipulated_grid_is_db_free():
    r = client.post("/api/parcels/feasibility", json={
        "parcel": _half_section_geojson(),
        "setback_ft": 330, "min_lateral_ft": 4000,
        "grid_azimuth_deg": 0.0,           # stipulated -> no warehouse touch
    })
    assert r.status_code == 200
    dirs = r.json()["directions"]
    assert [d["label"] for d in dirs] == ["grid", "long-axis"]
    grid = dirs[0]
    assert grid["max_lateral_ft"] < 4000 and "min lateral" in grid["note"]
    assert dirs[1]["max_lateral_ft"] > 4000


def test_scan_ranks_configs_and_reproduces():
    parcel = _half_section_geojson()
    feas = client.post("/api/parcels/feasibility", json={
        "parcel": parcel, "setback_ft": 330, "grid_azimuth_deg": 0.0,
    }).json()
    r = client.post("/api/generate/scan", json={
        "parcel": parcel,
        "params": {"spacing_ft": 880, "setback_ft": 330, "formation": "WCA_2",
                   "target_tvd_ft": 11663},
        "azimuths": feas["directions"],
    })
    assert r.status_code == 200
    configs = r.json()["configs"]
    assert configs and configs[0]["azimuth_label"] == "long-axis"
    fts = [c["completed_ft"] for c in configs]
    assert fts == sorted(fts, reverse=True)
    # adopting the winner through /generate reproduces its footage
    w = configs[0]
    g = client.post("/api/generate", json={
        "parcel": parcel,
        "params": {"spacing_ft": w["spacing_ft"], "setback_ft": 330,
                   "formation": "WCA_2", "target_tvd_ft": 11663,
                   "azimuth_deg": w["azimuth_deg"], "well_type": w["well_type"]},
        "mode": "single",
    }).json()
    assert g["placed_wells"] == w["wells"]


def test_sourced_grid_azimuth_zero_wells_falls_back_to_long_axis(monkeypatch):
    # Feasibility-aware auto-azimuth: a sourced grid bearing that places nothing
    # retries the parcel long axis with a loud cross-grid note. Warehouse calls
    # are stubbed so the test stays DB-free.
    from app import engine as eng

    monkeypatch.setattr(eng, "get_connection", lambda: None)
    monkeypatch.setattr(eng, "section_azimuth", lambda conn, parcel, buf: 0.0)
    r = client.post("/api/generate", json={
        "parcel": _half_section_geojson(),
        "params": {"spacing_ft": 880, "setback_ft": 330, "formation": "WCA_2",
                   "target_tvd_ft": 11663},          # N-S grid -> rows < 4,000 ft
        "mode": "single",
        "source_azimuth": True,
    })
    assert r.status_code == 200
    d = r.json()
    assert d["placed_wells"] > 0                     # fallback placed E-W singles
    assert abs(d["azimuth_deg"] - 90.0) < 1.0
    assert any("CROSS-GRID" in n for n in d["warehouse_notes"])

    # a user-STIPULATED azimuth is never second-guessed: explicit 0 deg stays 0
    r2 = client.post("/api/generate", json={
        "parcel": _half_section_geojson(),
        "params": {"spacing_ft": 880, "setback_ft": 330, "formation": "WCA_2",
                   "target_tvd_ft": 11663, "azimuth_deg": 0.0},
        "mode": "single",
    })
    d2 = r2.json()
    assert d2["placed_wells"] == 0
    assert not any("CROSS-GRID" in n for n in d2["warehouse_notes"])


def test_sourced_grid_azimuth_snaps_to_lease_line(monkeypatch):
    # hula_hoop regression, end-to-end: a SOURCED bearing a fraction of a degree
    # off the parcel's west line left the flush row drifting off the 330 ft
    # setback. Sourcing marks the bearing advisory (azimuth_sourced) so the auto
    # anchor's edge-hung winner aligns to the lease line's own bearing.
    from shapely.affinity import rotate as _rot

    from app import engine as eng
    from narvi.parcel import parcel_from_geojson
    from narvi.placement import anchor_edge_azimuth

    tilted = mapping(_to_wgs_geom(_rot(synthetic_section(5280.0), 12.0, origin="centroid")))
    west_az = anchor_edge_azimuth(parcel_from_geojson(tilted), "west")
    monkeypatch.setattr(eng, "get_connection", lambda: None)
    monkeypatch.setattr(eng, "section_azimuth", lambda conn, parcel, buf: west_az + 0.4)
    r = client.post("/api/generate", json={
        "parcel": tilted,
        "params": {"spacing_ft": 880, "setback_ft": 200, "formation": "WCA_2",
                   "target_tvd_ft": 11663, "min_lateral_ft": 3000},
        "mode": "single",
        "source_azimuth": True,
    })
    assert r.status_code == 200
    d = r.json()
    assert d["placed_wells"] > 0
    assert abs(d["azimuth_deg"] - round(west_az, 1)) < 0.1   # lease line, not grid


def test_classify_for_handoff_overrides():
    """Override application: planned wells flip PUD/UPSIDE; PDP wells and
    unknown names are a 400 (never silently dropped)."""
    import pytest
    from fastapi import HTTPException

    from app.api.scenarios import _classify_for_handoff
    from narvi.records import InventoryWell, Leg

    def w(name, category="generated", pdp_count_3mi=None):
        leg = Leg(heel_xy=(0.0, 0.0), toe_xy=(3000.0, 0.0), heel_lonlat=(-103.8, 31.9),
                  toe_lonlat=(-103.77, 31.9), length_ft=9842.5, gunbarrel_x_ft=0.0)
        return InventoryWell(
            scenario_id="s", deal_id="d", well_name=name, well_type="single",
            formation="WCA_1", target_tvd_ft=11500.0, lateral_azimuth_deg=90.0,
            legs=[leg], turn=None, completed_lateral_ft=9842.5,
            drilled_lateral_ft=9842.5, nearest_neighbor_spacing_ft=880.0,
            setback_ft=330.0, category=category, pdp_count_3mi=pdp_count_3mi)

    # None conn -> DB-free derivation only (counts already present or absent)
    wells = [w("gen1", pdp_count_3mi=5), w("gen2", pdp_count_3mi=0), w("prod", category="pdp")]
    _classify_for_handoff(None, wells, {"gen1": "UPSIDE"})
    assert [x.handoff_category for x in wells] == ["UPSIDE", "UPSIDE", "PDP"]

    with pytest.raises(HTTPException) as exc:
        _classify_for_handoff(None, [w("gen1")], {"nope": "PUD"})
    assert "unknown well" in exc.value.detail

    with pytest.raises(HTTPException) as exc:
        _classify_for_handoff(None, [w("prod", category="pdp")], {"prod": "PUD"})
    assert "PDP is fixed" in exc.value.detail


def _inv_well(name, category="generated"):
    from narvi.records import InventoryWell, Leg

    leg = Leg(heel_xy=(0.0, 0.0), toe_xy=(3000.0, 0.0), heel_lonlat=(-103.8, 31.9),
              toe_lonlat=(-103.77, 31.9), length_ft=9842.5, gunbarrel_x_ft=0.0)
    return InventoryWell(
        scenario_id="s", deal_id="d", well_name=name, well_type="single",
        formation="WCA_1", target_tvd_ft=11500.0, lateral_azimuth_deg=90.0,
        legs=[leg], turn=None, completed_lateral_ft=9842.5,
        drilled_lateral_ft=9842.5, nearest_neighbor_spacing_ft=880.0,
        setback_ft=330.0, category=category)


class _FakeConn:
    """Just enough connection to feed _guard_override_drop persisted summaries."""

    def __init__(self, summaries):
        self._rows = [(s,) for s in summaries]

    def cursor(self):
        rows = self._rows

        class _Cur:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def execute(self, sql, params):
                pass

            def fetchall(self):
                return rows

        return _Cur()


def test_dropped_overrides_pure():
    from app.api.scenarios import _dropped_overrides

    persisted = {"category_overrides": {"a": "UPSIDE", "b": "PUD", "gone": "UPSIDE"}}
    working = {"a", "b", "c"}
    # empty incoming drops every key still in the working set; a key whose well
    # left the working set ('gone') is the normal prune, not a drop
    assert _dropped_overrides(persisted, {}, working) == {"a": "UPSIDE", "b": "PUD"}
    # a re-sent key (same or re-toggled value) is never a drop
    assert _dropped_overrides(persisted, {"a": "PUD", "b": "PUD"}, working) == {}
    # no persisted overrides / no summary -> nothing to protect
    assert _dropped_overrides({}, {}, working) == {}
    assert _dropped_overrides(None, {}, working) == {}
    assert _dropped_overrides({"category_overrides": None}, {}, working) == {}


def test_guard_override_drop_409_and_force():
    """A re-save whose incoming overrides silently lose persisted keys for wells
    still in the plan is a 409 with the dropped set in the detail; force=true
    and a prune-only loss both pass (the toucan_2 shipped-workbook guard)."""
    import pytest
    from fastapi import HTTPException

    from app.api.scenarios import _guard_override_drop

    wells = [_inv_well("gen1"), _inv_well("gen2"), _inv_well("prod", category="pdp")]
    conn = _FakeConn([{"category_overrides": {"gen1": "UPSIDE", "gen2": "PUD"}}])

    with pytest.raises(HTTPException) as exc:
        _guard_override_drop(conn, "d", "s", None, {}, wells, force=False)
    assert exc.value.status_code == 409
    assert exc.value.detail["code"] == "override_drop"
    assert exc.value.detail["dropped_overrides"] == {"gen1": "UPSIDE", "gen2": "PUD"}

    # force acknowledges the revert-to-auto
    _guard_override_drop(conn, "d", "s", None, {}, wells, force=True)

    # incoming that carries the keys (even re-toggled) passes
    _guard_override_drop(conn, "d", "s", None,
                         {"gen1": "PUD", "gen2": "PUD"}, wells, force=False)

    # keys whose wells left the working set are prune semantics, not drops
    _guard_override_drop(conn, "d", "s", None, {}, [_inv_well("other")], force=False)

    # first save of a scenario (no persisted row) never conflicts
    _guard_override_drop(_FakeConn([]), "d", "s", None, {}, wells, force=False)


def test_generate_winerack_per_bench_type_offset_and_min_lateral():
    # Vault S2 recipe through the API: U-turn BS1_S over a single WCA_1 pinned at
    # -660 ft with its own 4,000 ft min lateral under a U-turn-tuned 7,000 ft deal
    body = {
        "parcel": _half_section_geojson(),
        "params": {"spacing_ft": 1320, "setback_ft": 330, "azimuth_deg": 90.0,
                   "well_type": "uturn", "min_lateral_ft": 7000, "anchor": "auto"},
        "mode": "winerack",
        "zones": [
            {"formation": "BS1_S", "target_tvd_ft": 9795, "spacing_ft": 1320},
            {"formation": "WCA_1", "target_tvd_ft": 11800, "spacing_ft": 1320,
             "well_type": "single", "offset_ft": -660, "min_lateral_ft": 4000},
        ],
    }
    r = client.post("/api/generate", json=body)
    assert r.status_code == 200, r.text
    legs = [f["properties"] for f in r.json()["geojson"]["features"]
            if f["properties"]["kind"] == "leg"]
    wca = [p for p in legs if p["formation"] == "WCA_1"]
    assert wca and all(p["well_type"] == "single" for p in wca)
    assert {p["well_type"] for p in legs if p["formation"] == "BS1_S"} == {"uturn"}
    assert "pinned: WCA_1 at -660 ft" in r.json()["summary"]


def test_zone_model_rejects_bad_overrides():
    from app.models import ZoneModel
    import pydantic
    import pytest
    for bad in ({"well_type": "j-hook"}, {"min_lateral_ft": -1}):
        with pytest.raises(pydantic.ValidationError):
            ZoneModel(formation="WCA_1", target_tvd_ft=11800, **bad)
    z = ZoneModel(formation="WCA_1", target_tvd_ft=11800).to_narvi()
    assert z.well_type is None and z.offset_ft is None and z.min_lateral_ft is None


def test_header_well_type_mixed_only_when_planned_wells_differ():
    from narvi import InventoryWell, ScenarioParams
    from narvi.persist import header_well_type

    def w(t, cat="generated"):
        return InventoryWell(scenario_id="", deal_id="", well_name=t + cat, well_type=t,
                             formation="X", target_tvd_ft=1.0, lateral_azimuth_deg=0.0,
                             legs=[], turn=None, completed_lateral_ft=0.0,
                             drilled_lateral_ft=0.0, nearest_neighbor_spacing_ft=0.0,
                             setback_ft=0.0, category=cat)
    p = ScenarioParams(formation="X", target_tvd_ft=1.0, spacing_ft=1320.0, setback_ft=330.0,
                       well_type="uturn")
    assert header_well_type(p, [w("uturn"), w("single")]) == "mixed"
    assert header_well_type(p, [w("uturn"), w("single", "pdp")]) == "uturn"  # PDP don't count
    assert header_well_type(p, []) == "uturn"


# --- BOX sticks are the locations; the Novi names are refused (2026-11) -------

def test_legacy_novi_names_are_refused_and_saved_recipes_map_forward():
    from app.models import forward_categories, forward_sources, legacy_names

    assert legacy_names(["pdp", "box"], {"WCA_1": "box", "WCB_1": "generate", "WCC": "off"}) is None
    assert "retired" in legacy_names(["pdp", "pud"]) and "'box'" in legacy_names(["res"])
    why = legacy_names(["pdp", "box"], {"WCA_1": "novi"})
    assert "bench source 'novi' is retired" in why and "WCA_1" in why
    # only the replay of a SAVED recipe maps the old names forward
    assert forward_categories(["pdp", "pud", "res"]) == ["pdp", "box"]
    assert forward_categories(None) == ["pdp", "box"] and forward_categories(["pdp"]) == ["pdp"]
    assert forward_sources({"WCA_1": "novi", "WCB_1": "generate"}) == {"WCA_1": "box", "WCB_1": "generate"}


def test_a_request_naming_novi_sticks_gets_a_400_before_any_query():
    from app.deps import get_conn

    app.dependency_overrides[get_conn] = lambda: None      # a query would raise on None
    try:
        parcel = _synthetic_parcel_geojson()
        r = client.post("/api/parcels/inventory", json={"parcel": parcel, "categories": ["pdp", "pud"]})
        assert r.status_code == 400 and "retired" in r.json()["detail"]
        r = client.post("/api/scenarios/composed", json={
            "deal_id": "t", "scenario_id": "t", "parcel": parcel,
            "bench_sources": {"WCA_1": "novi"}, "zones": [],
            "params": {"spacing_ft": 880, "setback_ft": 200, "formation": "WCA_1",
                       "target_tvd_ft": 11500}})
        assert r.status_code == 400 and "bench source 'novi' is retired" in r.json()["detail"]
        r = client.post("/api/scenarios/curate", json={
            "deal_id": "t", "scenario_id": "t", "parcel": parcel,
            "kept_benches": ["WCA_1"], "categories": ["pdp", "res"]})
        assert r.status_code == 400 and "retired" in r.json()["detail"]
    finally:
        app.dependency_overrides.pop(get_conn, None)
