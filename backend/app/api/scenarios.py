"""Scenario persistence — list / load / save / delete generated inventory in the
narvi schema. Save regenerates server-side from the same GenerateRequest, then
persists, so the client never round-trips the geometry.

Each save endpoint is split into a read-only `prepare_*` half (regenerate +
guard + classify + novi_rep + name qualification — everything up to the write)
and the `persist.save_scenario` write. The bulk re-save tool (app.resave)
reuses the SAME prepare functions for its dry-run diff and calls the endpoint
functions themselves for --apply, so there is exactly one save code path."""

from __future__ import annotations

import json
from dataclasses import dataclass, replace

import psycopg
from fastapi import APIRouter, Depends, HTTPException
from shapely.geometry.base import BaseGeometry

from narvi import (
    gunbarrel_data, parcel_from_geojson, persist, qualify_planned_names,
    scenario_geojson,
)
from narvi.generate import CLIP_NOTE_PREFIX, clipped_row_notes
from narvi.records import InventoryWell, ScenarioParams
from narvi.warehouse import (
    apply_flow_screen, apply_handoff_support, apply_novi_rep, inventory_from_warehouse,
    project_gunbarrel,
)

from ..deps import get_conn
from ..engine import check_pdp_standoff, run_generate
from ..models import (
    GenerateRequest, SaveComposedRequest, SaveCurateRequest, SaveScenarioRequest,
    ScenarioSummary, legacy_names,
)

router = APIRouter(prefix="/scenarios", tags=["scenarios"])

_ACRE_M2 = 4046.8564224


def _classify_for_handoff(
    conn: psycopg.Connection,
    wells: list[InventoryWell],
    overrides: dict[str, str],
) -> None:
    """Score + auto-classify the plan (PDP/PUD/UPSIDE), then apply the user's
    per-well overrides. Overrides target planned wells only — an existing
    producer is PDP by definition — and an override naming an unknown or PDP
    well is a 400, never silently dropped."""
    apply_handoff_support(conn, wells)
    by_name = {w.well_name: w for w in wells}
    problems = []
    for name, cat in overrides.items():
        w = by_name.get(name)
        if w is None:
            problems.append(f"override for unknown well {name!r}")
        elif w.category == "pdp":
            problems.append(f"override on existing producer {name!r} (PDP is fixed)")
        else:
            w.handoff_category = cat
    if problems:
        raise HTTPException(status_code=400, detail="; ".join(problems))


def _dropped_overrides(
    persisted_summary: dict | None,
    incoming: dict[str, str],
    working_names: set[str],
) -> dict[str, str]:
    """Persisted per-well overrides an incoming save would silently discard:
    keys in the stored summary's category_overrides that are absent from the
    incoming set yet still name a well in the incoming working set. Keys for
    wells NO LONGER in the working set are not drops — that is the normal
    client-side prune when a bench turns off or a regenerate removes a well.
    A key present with a different value is a deliberate re-toggle, not a drop."""
    prior = (persisted_summary or {}).get("category_overrides") or {}
    return {n: c for n, c in prior.items()
            if n not in incoming and n in working_names}


def _guard_override_drop(
    conn: psycopg.Connection,
    deal_id: str,
    scenario_id: str,
    name: str | None,
    incoming: dict[str, str],
    wells: list[InventoryWell],
    force: bool,
) -> None:
    """Refuse (409) a re-save that would wipe persisted PUD/UPSIDE overrides
    for wells still in the plan, unless the client sends force=true. A client
    whose override state was reset between load and save (parcel reselect)
    produces a save byte-identical to a deliberate revert-to-auto — that
    silently flipped 4 wells PUD->UPSIDE in a shipped workbook (toucan_2).
    `name` extends the guard to the same-name row a composed save replaces."""
    if force:
        return
    working = {w.well_name for w in wells if w.category != "pdp"}
    with conn.cursor() as cur:
        if name:
            cur.execute(
                "SELECT summary FROM narvi.scenario "
                "WHERE deal_id = %s AND (scenario_id = %s OR name = %s)",
                (deal_id, scenario_id, name))
        else:
            cur.execute(
                "SELECT summary FROM narvi.scenario "
                "WHERE deal_id = %s AND scenario_id = %s",
                (deal_id, scenario_id))
        rows = cur.fetchall()
    dropped: dict[str, str] = {}
    for (summary,) in rows:
        dropped.update(_dropped_overrides(summary, incoming, working))
    if dropped:
        listing = ", ".join(f"{n} (saved {c})" for n, c in sorted(dropped.items()))
        raise HTTPException(
            status_code=409,
            detail={
                "code": "override_drop",
                "message": (
                    f"re-save would drop {len(dropped)} persisted PUD/UPSIDE "
                    f"override(s) for wells still in the plan: {listing}; "
                    "re-send with force=true to revert them to auto"),
                "dropped_overrides": dropped,
            })


@router.get("", response_model=list[ScenarioSummary])
def list_scenarios(
    deal_id: str | None = None, conn: psycopg.Connection = Depends(get_conn)
) -> list[ScenarioSummary]:
    return [
        ScenarioSummary(
            deal_id=r["deal_id"], scenario_id=r["scenario_id"], name=r["name"],
            well_type=r["well_type"], objective=r["objective"],
            total_wells=r["total_wells"], total_legs=r["total_legs"],
            total_completed_ft=r["total_completed_ft"], azimuth_deg=r["azimuth_deg"],
        )
        for r in persist.list_scenarios(conn, deal_id)
    ]


@dataclass
class PreparedSave:
    """Everything a save endpoint computes BEFORE the persist write — the
    regenerated wells with guards/classification/novi_rep/names applied, plus
    the exact summary jsonb and frame azimuth `persist.save_scenario` would
    store. Produced by the read-only prepare_* functions below; consumed by
    the endpoints (which then write) and by app.resave (dry-run diff)."""

    parcel: BaseGeometry
    params: ScenarioParams
    wells: list[InventoryWell]
    summary: dict
    name: str | None
    frame_azimuth_deg: float | None


def prepare_save(
    req: SaveScenarioRequest, conn: psycopg.Connection
) -> PreparedSave:
    """Read-only compute half of the legacy generate save (POST /scenarios)."""
    try:
        parcel, p, wells, window, summary, notes = run_generate(req.generate)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    p = replace(p, deal_id=req.deal_id, scenario_id=req.scenario_id)
    # Bake culls into the saved plan: culled wells are dropped from the persisted
    # rows entirely (not just hidden) so the narvi hand-off surface the forecasters
    # read never carries a well the planner removed. Culling keys on well_name.
    culled = set(req.culled_wells)
    if culled:
        wells = [w for w in wells if w.well_name not in culled]
        # the clipped-edge-row flags were judged before the culls: a culled
        # row must not be flagged, and its neighbour is now the edge row
        notes = [n for n in notes if not n.startswith(CLIP_NOTE_PREFIX)]
        notes += clipped_row_notes(window, wells)
    # no name-keyed replace on this legacy path — only the id row is overwritten
    _guard_override_drop(conn, req.deal_id, req.scenario_id, None,
                         req.category_overrides, wells, req.force)
    _classify_for_handoff(conn, wells, req.category_overrides)
    apply_novi_rep(conn, wells)
    # after culls + overrides (both key on the short generated names): persisted
    # names carry the scenario label so merged-scenario consumers stay unique
    qualify_planned_names(wells, req.name or req.deal_id)
    return PreparedSave(
        parcel=parcel, params=p, wells=wells,
        # `generate` = the exact request recipe (minus the parcel, which reloads
        # from the stored AOI) so the client can restore an EDITABLE override
        # state on load — params, mode, and per-bench zones included.
        summary={"note": summary, "warehouse_notes": notes,
                 "category_overrides": req.category_overrides,
                 "generate": req.generate.model_dump(mode="json", exclude={"parcel"})},
        name=req.name, frame_azimuth_deg=None)


@router.post("")
def save(req: SaveScenarioRequest, conn: psycopg.Connection = Depends(get_conn)) -> dict:
    ps = prepare_save(req, conn)
    n = persist.save_scenario(
        conn, req.deal_id, req.scenario_id, ps.parcel, ps.params, ps.wells,
        summary=ps.summary, name=ps.name)
    return {"saved_wells": n, "deal_id": req.deal_id, "scenario_id": req.scenario_id}


def prepare_curate(
    req: SaveCurateRequest, conn: psycopg.Connection
) -> PreparedSave:
    """Read-only compute half of the curate save (POST /scenarios/curate)."""
    why = legacy_names(req.categories)
    if why:
        raise HTTPException(status_code=400, detail=why)
    parcel = parcel_from_geojson(req.parcel)
    cats = tuple(c for c in ("pdp", "box") if c in req.categories)
    wells, frame_az = inventory_from_warehouse(conn, parcel, req.buffer_ft, cats)
    kept = set(req.kept_benches)
    culled = set(req.culled_wells)
    wells = [w for w in wells if w.formation in kept and w.well_name not in culled]
    if not wells:
        raise HTTPException(status_code=400, detail="no inventory wells in the kept selection")
    for w in wells:
        w.deal_id, w.scenario_id = req.deal_id, req.scenario_id
    _guard_override_drop(conn, req.deal_id, req.scenario_id, None,
                         req.category_overrides, wells, req.force)
    _classify_for_handoff(conn, wells, req.category_overrides)
    apply_novi_rep(conn, wells)
    # frac-hit flag on the kept BOX sticks: the pdp_gap_* annotation rides each
    # well's detail and the flags ride warehouse_notes, as on a composed save
    standoff = check_pdp_standoff(conn, parcel, wells)
    # BOX flow-unit screen: flow_* rides each kept BOX stick's detail, one note per bench
    standoff = standoff + apply_flow_screen(conn, wells)
    # synthetic header params: a curate baseline is pass-through singles, not a run
    p = ScenarioParams(
        scenario_id=req.scenario_id, deal_id=req.deal_id, formation="", target_tvd_ft=0.0,
        well_type="single", objective="max_lateral", spacing_ft=0.0, setback_ft=0.0,
        azimuth_deg=None, min_lateral_ft=0.0)
    return PreparedSave(
        parcel=parcel, params=p, wells=wells,
        summary={"mode": "curate", "kept_benches": req.kept_benches,
                 "categories": list(cats), "culled_wells": req.culled_wells,
                 "category_overrides": req.category_overrides,
                 "warehouse_notes": standoff},
        name=req.name, frame_azimuth_deg=frame_az)


@router.post("/curate")
def save_curate(req: SaveCurateRequest, conn: psycopg.Connection = Depends(get_conn)) -> dict:
    """Persist a curated baseline (the kept BOX sticks + PDP producers) directly,
    without a generate run. Re-derives the parcel's inventory server-side and keeps
    the wells whose bench is selected and whose category is active."""
    ps = prepare_curate(req, conn)
    n = persist.save_scenario(
        conn, req.deal_id, req.scenario_id, ps.parcel, ps.params, ps.wells,
        summary=ps.summary, name=ps.name, frame_azimuth_deg=ps.frame_azimuth_deg)
    return {"saved_wells": n, "deal_id": req.deal_id, "scenario_id": req.scenario_id}


def prepare_composed(
    req: SaveComposedRequest, conn: psycopg.Connection
) -> PreparedSave:
    """Read-only compute half of the composed save (POST /scenarios/composed)."""
    why = legacy_names(req.categories, req.bench_sources)
    if why:
        raise HTTPException(status_code=400, detail=why)
    parcel = parcel_from_geojson(req.parcel)
    box_benches = {f for f, s in req.bench_sources.items() if s == "box"}
    gen_zones = [z for z in req.zones if req.bench_sources.get(z.formation) == "generate"]

    wells = []
    passthrough: list[InventoryWell] = []
    frame_az: float | None = None
    note, notes = "", []
    cats = tuple(c for c in ("pdp", "box") if c in req.categories)
    if box_benches or "pdp" in cats:
        inv, frame_az = inventory_from_warehouse(conn, parcel, req.buffer_ft, cats)
        # PDP are reality — they persist independent of bench source (the same
        # rule the client display uses); BOX sticks only from adopted benches
        passthrough = [w for w in inv
                       if w.category == "pdp" or w.formation in box_benches]
        wells += passthrough
        note = f"{len(wells)} kept BOX/PDP wells in {len(box_benches)} benches"
    p = None
    if gen_zones:
        greq = GenerateRequest(
            parcel=req.parcel, params=req.params, mode="winerack", zones=gen_zones,
            source_azimuth=req.source_azimuth, buffer_ft=req.buffer_ft)
        try:
            _, p, gwells, gwindow, gnote, notes = run_generate(greq)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        wells += gwells
        note = f"{note}; {gnote}" if note else gnote
        if gwells:
            # Generated development defines the scenario frame (header azimuth
            # + gunbarrel axis). Re-project adopted pass-throughs onto it so
            # ONE dsu_meta azimuth reproduces every persisted offset — without
            # this, curated and generated gunbarrel_x sit in different frames
            # whenever the unit's existing wells run off the plan direction
            # (htward_77_66: lone PDP at ~119°, plan at ~130°).
            frame_az = gwells[0].lateral_azimuth_deg
            if passthrough:
                project_gunbarrel(passthrough, frame_az,
                                  (parcel.centroid.x, parcel.centroid.y))

    culled = set(req.culled_wells)
    if culled:
        wells = [w for w in wells if w.well_name not in culled]
        if gen_zones:
            # the clipped-edge-row flags were judged before the culls: a culled
            # row must not be flagged, and its neighbour is now the edge row
            notes = [n for n in notes if not n.startswith(CLIP_NOTE_PREFIX)]
            notes += clipped_row_notes(gwindow, wells)
    if not wells:
        raise HTTPException(status_code=400, detail="composed plan has no wells")
    for w in wells:
        w.deal_id, w.scenario_id = req.deal_id, req.scenario_id
    _guard_override_drop(conn, req.deal_id, req.scenario_id, req.name,
                         req.category_overrides, wells, req.force)
    _classify_for_handoff(conn, wells, req.category_overrides)
    apply_novi_rep(conn, wells)
    # frac-hit check on what actually persists (after culls): the pdp_gap_*
    # annotation rides each well's detail, the flags ride warehouse_notes
    notes = list(notes) + check_pdp_standoff(conn, parcel, wells)
    notes = notes + apply_flow_screen(conn, wells)          # BOX flow-unit screen, flag only
    # after culls + overrides (both key on the short generated names): persisted
    # names carry the scenario label so merged-scenario consumers stay unique
    qualify_planned_names(wells, req.name or req.deal_id)
    if p is None:  # pure-baseline compose: synthetic pass-through header (like curate)
        p = ScenarioParams(
            scenario_id=req.scenario_id, deal_id=req.deal_id, formation="",
            target_tvd_ft=0.0, well_type="single", objective="max_lateral",
            spacing_ft=0.0, setback_ft=0.0, azimuth_deg=None, min_lateral_ft=0.0)
    else:
        p = replace(p, deal_id=req.deal_id, scenario_id=req.scenario_id)
    return PreparedSave(
        parcel=parcel, params=p, wells=wells,
        summary={
            "mode": "composed", "bench_sources": req.bench_sources,
            "categories": list(req.categories), "culled_wells": req.culled_wells,
            "category_overrides": req.category_overrides,
            "generate": {
                "params": req.params.model_dump(mode="json"),
                "zones": [z.model_dump(mode="json") for z in gen_zones],
                "source_azimuth": req.source_azimuth, "buffer_ft": req.buffer_ft,
            },
            "note": note, "warehouse_notes": notes,
            # deal terms for the record: engineer's depth window + basis note +
            # the declared gpkg attributes/tracts, so a reload restores the
            # parcel card. Verbatim pass-through — nothing computes on it.
            **({"deal_terms": req.deal_terms} if req.deal_terms else {}),
        },
        name=req.name, frame_azimuth_deg=frame_az)


@router.post("/composed")
def save_composed(
    req: SaveComposedRequest, conn: psycopg.Connection = Depends(get_conn)
) -> dict:
    """Persist a composed plan: kept BOX sticks (benches sourced 'box') plus
    server-side generated wells (benches sourced 'generate') as ONE scenario.
    Culls bake out. The full recipe rides summary so loads restore editable."""
    ps = prepare_composed(req, conn)
    n = persist.save_scenario(
        conn, req.deal_id, req.scenario_id, ps.parcel, ps.params, ps.wells,
        summary=ps.summary, name=ps.name, frame_azimuth_deg=ps.frame_azimuth_deg)
    # NAME is the user-facing identity within a deal: saving under an existing
    # name REPLACES whatever row held it, even across id schemes (a legacy
    # curate_*/single_* row being upgraded by a re-save would otherwise linger
    # as a same-name duplicate). Wells cascade with the header row.
    replaced = 0
    if req.name:
        with conn.cursor() as cur:
            cur.execute(
                "DELETE FROM narvi.scenario "
                "WHERE deal_id = %s AND name = %s AND scenario_id <> %s",
                (req.deal_id, req.name, req.scenario_id))
            replaced = cur.rowcount
        conn.commit()
    return {"saved_wells": n, "replaced": replaced,
            "deal_id": req.deal_id, "scenario_id": req.scenario_id}


@router.get("/{deal_id}/{scenario_id}")
def load(
    deal_id: str, scenario_id: str, conn: psycopg.Connection = Depends(get_conn)
) -> dict:
    header, wells = persist.load_scenario(conn, deal_id, scenario_id)
    if header is None:
        raise HTTPException(status_code=404, detail="scenario not found")
    fc = scenario_geojson(None, None, wells)
    with conn.cursor() as cur:  # rebuild the parcel outline from the stored AOI
        cur.execute(
            "SELECT ST_AsGeoJSON(aoi_geom) FROM narvi.scenario "
            "WHERE deal_id = %s AND scenario_id = %s",
            (deal_id, scenario_id),
        )
        row = cur.fetchone()
    parcel_info = None
    if row and row[0]:
        aoi = json.loads(row[0])
        fc["features"].insert(
            0, {"type": "Feature", "geometry": aoi, "properties": {"kind": "parcel"}})
        # ParcelInfo-shaped, so the client can re-select the parcel when
        # restoring a saved scenario. label MUST be the deal slug: the client
        # derives deal_id from the parcel label on save, so a name-derived
        # label would fork re-saves into a new deal.
        geom = parcel_from_geojson(aoi)
        parcel_info = {"label": deal_id,
                       "area_ac": round(geom.area / _ACRE_M2, 1), "geojson": aoi}
    return {"header": header, "geojson": fc, "gunbarrel": gunbarrel_data(wells),
            "parcel": parcel_info}


@router.delete("/{deal_id}/{scenario_id}")
def delete(
    deal_id: str, scenario_id: str, conn: psycopg.Connection = Depends(get_conn)
) -> dict:
    persist.delete_scenario(conn, deal_id, scenario_id)
    return {"deleted": True, "deal_id": deal_id, "scenario_id": scenario_id}
