"""Parcel ingest — upload a deal shapefile .zip, get the named parcels back as
WGS84 GeoJSON for the map + a label to pick from."""

from __future__ import annotations

import os
import re

import psycopg
from fastapi import APIRouter, Depends, File, HTTPException, UploadFile
from shapely.geometry import mapping

from narvi import (
    gunbarrel_data,
    load_parcels,
    parcel_feasibility,
    parcel_from_geojson,
    scenario_geojson,
    synthetic_section,
)
from narvi.viz import _to_wgs_geom
from narvi.warehouse import (
    apply_depth_window,
    apply_handoff_support,
    apply_flow_screen,
    available_benches,
    bench_summary,
    inventory_from_warehouse,
    section_azimuth,
)

from ..deps import get_conn
from ..engine import check_pdp_standoff
from ..models import (
    BenchInfoModel,
    DirectionFeasibilityModel,
    FeasibilityRequest,
    FeasibilityResponse,
    InventoryRequest,
    InventoryResponse,
    ParcelInfo,
    ParcelsResponse,
    legacy_names,
)

router = APIRouter(prefix="/parcels", tags=["parcels"])

_ACRE_M2 = 4046.8564224


@router.post("/inventory", response_model=InventoryResponse)
def inventory(req: InventoryRequest, conn: psycopg.Connection = Depends(get_conn)) -> InventoryResponse:
    """Existing inventory in/around a parcel — PDP producers + adoptable BOX sticks
    as InventoryWells (the curate baseline) + the bench menu. Drives the initial
    map + gun-barrel before any curation."""
    why = legacy_names(req.categories)
    if why:
        raise HTTPException(status_code=400, detail=why)
    parcel = parcel_from_geojson(req.parcel)
    # membership is decided by co-extent overlap inside inventory_from_warehouse;
    # near-parcel PDP comes back flagged context=true (visual background only).
    wells, _frame_az = inventory_from_warehouse(
        conn, parcel, req.buffer_ft, tuple(req.categories),
        context_radius_ft=req.context_radius_ft)
    # Handoff classification for display (PDP/PUD/UPSIDE): BOX sticks are scored
    # here against their own legs (one indexed count per stick), the same gate
    # a save applies, so the display and the saved category agree.
    apply_handoff_support(conn, wells)
    # 660 ft frac-hit flag on the adoptable BOX sticks (each leg of a U-turn):
    # the same rule and the same producer ring a generated well gets, so the
    # flag shows before anything is saved. A flag only: no stick is dropped.
    check_pdp_standoff(conn, parcel, wells)
    # BOX flow-unit screen on the adoptable BOX sticks: the stored warehouse
    # flag (adjacent benches planned denser than anyone has drilled nearby).
    # A flag only: every stick stays adoptable.
    apply_flow_screen(conn, wells)
    unit_wells = [w for w in wells if not w.context]
    benches = bench_summary(unit_wells)                     # overlap inventory -> curate
    # Generation menu = the basin's FULL strat column (generate exists for benches
    # with no BOX stick); the 1-mi ring only supplies counts/spacing, and the TVD
    # estimate widens to the nearest offsets when the ring is thin.
    dev = available_benches(conn, parcel, buffer_ft=5280.0)
    # Deal depth window (engineer-entered, ft TVD): flag out-of-window benches in
    # BOTH menus. Soft — flagged benches stay selectable; the UI seeds them off.
    if req.min_depth_ft is not None or req.max_depth_ft is not None:
        apply_depth_window(benches, req.min_depth_ft, req.max_depth_ft)
        apply_depth_window(dev, req.min_depth_ft, req.max_depth_ft)

    def _bm(b):
        return BenchInfoModel(
            formation=b.formation, median_tvd_ft=b.median_tvd_ft, n_pdp=b.n_pdp,
            n_pud=b.n_pud, n_res=b.n_res, n_box=b.n_box, n_flow=b.n_flow,
            suggested_spacing_ft=b.suggested_spacing_ft,
            note=b.note, n_supported=b.n_supported, depth_allowed=b.depth_allowed,
            strat_rank=b.strat_rank, tvd_basis=b.tvd_basis, tvd_local=b.tvd_local)

    return InventoryResponse(
        well_count=len(unit_wells),
        geojson=scenario_geojson(parcel, None, wells),
        gunbarrel=gunbarrel_data(wells),
        benches=[_bm(b) for b in benches],
        dev_benches=[_bm(b) for b in dev],
    )


@router.post("/feasibility", response_model=FeasibilityResponse)
def feasibility(req: FeasibilityRequest) -> FeasibilityResponse:
    """What each realistic bearing can hold in this parcel — the longest straight
    row and the cross-axis room, for the offset-grid azimuth (confidence-gated)
    and the parcel long axis. Drives the feasibility card + the scan's azimuth
    candidates, so odd tracts (half-sections) stop failing silently. The pool is
    only touched when the grid azimuth must be sourced (engine.py's lazy pattern),
    so a stipulated-azimuth call stays DB-free."""
    parcel = parcel_from_geojson(req.parcel)
    grid = req.grid_azimuth_deg
    if grid is None:
        from .. import db

        pool = db.pool if db.pool is not None else db.open_pool()
        with pool.connection() as conn:
            grid = section_azimuth(conn, parcel, req.buffer_ft)   # None if not confident
    ns = req.setback_ns_ft if req.setback_ns_ft is not None else req.setback_ft
    ew = req.setback_ew_ft if req.setback_ew_ft is not None else req.setback_ft
    dirs = parcel_feasibility(parcel, ns, ew, grid_azimuth_deg=grid,
                              min_lateral_ft=req.min_lateral_ft)
    return FeasibilityResponse(directions=[
        DirectionFeasibilityModel(
            label=d.label, azimuth_deg=d.azimuth_deg, max_lateral_ft=d.max_lateral_ft,
            cross_extent_ft=d.cross_extent_ft, note=d.note)
        for d in dirs
    ])


@router.get("/synthetic", response_model=ParcelInfo)
def synthetic(side_ft: float = 5280.0, lon: float = -103.8, lat: float = 31.9) -> ParcelInfo:
    """A synthetic square section centered in the Loving/Reeves AOI — lets the app
    be exercised end-to-end (incl. warehouse sourcing) without a shapefile."""
    geom = synthetic_section(side_ft=side_ft, center_lonlat=(lon, lat))
    return ParcelInfo(
        label=f"synthetic {side_ft:.0f} ft section", area_ac=round(geom.area / _ACRE_M2, 1),
        geojson=mapping(_to_wgs_geom(geom)),
    )


@router.post("/upload", response_model=ParcelsResponse)
async def upload(file: UploadFile = File(...)) -> ParcelsResponse:
    """Deal upload: zipped shapefile (geometry-only, placeholder labels from the
    FILE NAME) or GeoPackage (land-department deliverable — DSU rows become
    parcels, Tract rows and attributes ride along for display)."""
    data = await file.read()
    stem = os.path.splitext(os.path.basename(file.filename or ""))[0]
    base = re.sub(r"[^a-z0-9]+", "_", stem.lower()).strip("_") or "parcel"
    try:
        parcels = load_parcels(data, base_label=base)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    out = [
        ParcelInfo(
            label=p.label, area_ac=round(p.geom.area / _ACRE_M2, 1),
            geojson=mapping(_to_wgs_geom(p.geom)),
            attributes=p.attributes, tracts=p.tracts,
        )
        for p in parcels   # file order (placeholder labels are numbered)
    ]
    return ParcelsResponse(parcels=out)
