"""Generation orchestration shared by the /generate and /scenarios endpoints.

Turns a GenerateRequest (parcel GeoJSON + params + optional warehouse sourcing)
into placed inventory wells. The warehouse connection is opened lazily — only
when the request asks to source TVDs or the grid azimuth — so a pure geometry
generate never touches the DB.
"""

from __future__ import annotations

from dataclasses import replace

from narvi import (
    DEFAULT_PDP_STANDOFF_FT,
    apply_pdp_standoff,
    generate_scenario,
    generate_wine_rack,
    gunbarrel_data,
    parcel_from_geojson,
    scenario_geojson,
)
from narvi.generate import clipped_row_notes
from narvi.warehouse import (
    apply_handoff_support,
    get_connection,
    inventory_from_warehouse,
    section_azimuth,
    zones_from_warehouse,
)

from .models import GenerateRequest, GenerateResponse


# PDP fetched for the standoff check: any producer that can sit within the
# flag distance of a planned leg is within that distance of the parcel, so a
# quarter-mile ring (well past 660 ft) catches neighbours in adjacent units.
PDP_STANDOFF_BUFFER_FT = 1320.0


# What the standoff check judges: every PLANNED well, however it got into the
# plan — generated here, or adopted from a BOX stick. An adopted stick 300 ft
# off a producer frac-hits it just as a generated one does.
STANDOFF_CATEGORIES: tuple[str, ...] = ("generated", "box")


def check_pdp_standoff(conn, parcel, wells) -> list[str]:
    """Frac-hit check of the PLANNED wells — generated and adopted BOX sticks,
    every leg of a U-turn — against every horizontal producer in a 1,320 ft
    ring (unit membership NOT required — a parent in the next unit frac-hits
    just the same). Annotates the wells (pdp_gap_*) and returns notes: one per
    well inside the standoff, or a single all-clear line. A flag only: `wells`
    is never filtered, reordered or moved here."""
    planned = [w for w in wells if w.category in STANDOFF_CATEGORIES and not w.context]
    if not planned:
        return []
    pdp, _ = inventory_from_warehouse(conn, parcel, PDP_STANDOFF_BUFFER_FT, ("pdp",),
                                      min_overlap_frac=0.0)
    notes = apply_pdp_standoff(planned, pdp)
    return notes or [f"PDP standoff: no planned well within {DEFAULT_PDP_STANDOFF_FT:,.0f} ft "
                     f"(3-D) of a co-extent producer ({len(pdp)} PDP checked)"]


def run_generate(req: GenerateRequest):
    """-> (parcel, params, wells, window, summary, notes). Raises ValueError on a
    bad request (caller maps to HTTP 400)."""
    parcel = parcel_from_geojson(req.parcel)
    p = req.params.to_narvi()
    notes: list[str] = []

    # A stipulated W/E anchor line defines the azimuth (laterals parallel to that
    # lease line), so we don't source a grid azimuth — the engine derives it from the
    # edge. Only hit the DB for the azimuth when no line anchor is chosen.
    anchor_defines_az = p.anchor in ("west", "east")
    needs_db = req.score_support or (req.source_azimuth and not anchor_defines_az) or (
        req.mode == "winerack" and req.source_tvd and not req.zones)
    conn = get_connection() if needs_db else None
    sourced_az: float | None = None
    try:
        if anchor_defines_az:
            notes.append(f"grid azimuth from the {p.anchor} lease line "
                         f"(laterals parallel to the setback)")
        elif req.source_azimuth and p.azimuth_deg is None:
            az = section_azimuth(conn, parcel, req.buffer_ft)
            if az is not None:
                # sourced = advisory: the auto anchor may refine an edge-hung
                # candidate to its lease line's own bearing (edge snap). A
                # user-typed override arrives without the flag and never snaps.
                p = replace(p, azimuth_deg=az, azimuth_sourced=True)
                sourced_az = az
                notes.append(f"adopted offset-well grid azimuth {az:.1f} deg")
            else:
                notes.append("grid azimuth not confident; using parcel long axis")

        if req.mode == "winerack":
            if req.zones:
                zones = [z.to_narvi() for z in req.zones]
            elif req.source_tvd and req.formations:
                zones, stats = zones_from_warehouse(
                    conn, parcel, req.formations, req.buffer_ft, split_multimodal=True)
                notes += [s.note for s in stats]
            else:
                raise ValueError("winerack mode needs `zones`, or `source_tvd` + `formations`")
            if not zones:
                raise ValueError("no benches with sufficient warehouse control in the AOI")
        else:
            zones = None

        # Deal depth-window audit note (soft — enabling the bench WAS the
        # override): zones targeting a TVD outside the engineer's window
        # generate normally, but the violation is recorded in the notes and
        # therefore in the saved summary. Never blocks.
        if req.min_depth_ft is not None or req.max_depth_ft is not None:
            lo = req.min_depth_ft if req.min_depth_ft is not None else float("-inf")
            hi = req.max_depth_ft if req.max_depth_ft is not None else float("inf")
            targets = ([(z.formation, z.target_tvd_ft) for z in zones]
                       if zones is not None else [(p.formation, p.target_tvd_ft)])
            for fm, tvd in targets:
                if tvd and not (lo <= tvd <= hi):
                    notes.append(
                        f"{fm} target {tvd:,.0f} ft TVD is outside the deal depth "
                        f"window — engineer override")

        def _run(pp):
            if zones is not None:
                ws, win, rep = generate_wine_rack(parcel, pp, zones)
                return ws, win, rep.note
            ws, win, feas = generate_scenario(parcel, pp)
            return ws, win, feas.note

        wells, window, summary = _run(p)

        # Feasibility-aware fallback: a SOURCED grid azimuth that places nothing
        # (e.g. N-S grid on a half-mile-deep tract) is the app confidently doing
        # the wrong thing. Retry on the parcel long axis and say so LOUDLY —
        # cross-grid development is a real decision, so it's flagged, not silent.
        # A user-stipulated azimuth is never second-guessed (sourced_az only).
        if not wells and sourced_az is not None:
            p2 = replace(p, azimuth_deg=None)
            wells2, window2, summary2 = _run(p2)
            if wells2:
                p, wells, window, summary = p2, wells2, window2, summary2
                used = wells[0].lateral_azimuth_deg
                notes.append(
                    f"grid azimuth {sourced_az:.1f} deg places NO wells here — fell back "
                    f"to the parcel long axis ({used:.1f} deg). CROSS-GRID to offset "
                    f"development; set the azimuth override to force the grid.")

        # flag-only: edge rows the setback line cuts short (final well set)
        notes += clipped_row_notes(window, wells)

        # Handoff classification (PDP/PUD/UPSIDE for the workbook inventory
        # tab): score generated sticks against the sql/30 qualifying-PDP gate
        # and derive categories, so the UI shows what the drop will say. Runs
        # on the FINAL well set (after any cross-grid fallback).
        if req.score_support:
            apply_handoff_support(conn, wells)
            n_pud = sum(1 for w in wells if w.handoff_category == "PUD")
            notes.append(
                f"handoff scoring: {n_pud} PUD / {len(wells) - n_pud} UPSIDE "
                f"(pdp_count_3mi >= 3 -> PUD; override per well before save)"
            )
            # rides the same live-check request (the UI always scores)
            notes += check_pdp_standoff(conn, parcel, wells)
    finally:
        if conn is not None:
            conn.close()

    return parcel, p, wells, window, summary, notes


def generate_response(req: GenerateRequest) -> GenerateResponse:
    parcel, p, wells, window, summary, notes = run_generate(req)
    az = wells[0].lateral_azimuth_deg if wells else p.azimuth_deg
    return GenerateResponse(
        mode=req.mode, placed_wells=len(wells),
        placed_legs=sum(len(w.legs) for w in wells),
        azimuth_deg=az, summary=summary, warehouse_notes=notes,
        geojson=scenario_geojson(parcel, window, wells),
        gunbarrel=gunbarrel_data(wells),
    )
