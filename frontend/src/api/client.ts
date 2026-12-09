// Thin fetch client for the narvi backend (same-origin /api via the Vite proxy).

export type WellType = "single" | "uturn";
export type Objective = "max_lateral" | "max_count";
export type DrillFrom = "auto" | "north" | "south";
export type Anchor = "auto" | "west" | "east" | "center";
export type Mode = "single" | "winerack";

export interface Params {
  spacing_ft: number;
  setback_ft: number;
  setback_ns_ft: number;   // along-leg (toe/heel ends)
  setback_ew_ft: number;   // across-leg (lateral-side section lines)
  formation: string;
  target_tvd_ft: number;
  well_type: WellType;
  objective: Objective;
  drill_from: DrillFrom;
  anchor: Anchor;
  azimuth_deg: number | null;
  min_lateral_ft: number;
  // tightest drillable U-turn (leg-to-leg = turn diameter); pairs under it fall
  // back to singles. Optional so pre-existing saved recipes restore cleanly.
  uturn_min_leg_to_leg_ft?: number;
}

export interface GenerateRequest {
  parcel: GeoJSON.Geometry;
  params: Params;
  mode: Mode;
  zones?: ZoneSpec[] | null;
  formations?: string[] | null;
  source_tvd?: boolean;
  source_azimuth?: boolean;
  buffer_ft?: number;
  // score generated sticks vs the sql/30 qualifying-PDP gate and attach the
  // handoff category (PDP/PUD/UPSIDE) for display
  score_support?: boolean;
  // deal depth window (ft TVD) — informational: out-of-window zones generate
  // normally, a note lands in warehouse_notes (the bench enable was the override)
  min_depth_ft?: number | null;
  max_depth_ft?: number | null;
}

// workbook-handoff classification (auto: pdp_count_3mi >= 3 -> PUD; override
// toggles PUD/UPSIDE; existing producers are PDP, fixed)
export type HandoffCategory = "PDP" | "PUD" | "UPSIDE";

// Per-bench generator overrides (null/absent -> the deal-level params).
export interface BenchOpts {
  well_type?: WellType | null;     // single | uturn
  offset_ft?: number | null;       // pin a row at this gunbarrel offset (ft)
  min_lateral_ft?: number | null;  // bench min lateral (ft completed)
}

export interface ZoneSpec extends BenchOpts {
  formation: string;
  target_tvd_ft: number;
  spacing_ft?: number | null;
}

// Frac-hit flag distance (3-D ft) — mirror of narvi.proximity.DEFAULT_PDP_STANDOFF_FT.
export const PDP_STANDOFF_FT = 660;

// Compass bearing of the gunbarrel +offset direction — mirror of
// narvi.placement.plus_offset_bearing_deg (sign rule v2): with a = the folded
// lateral azimuth (side decided on a rounded to 0.1°), a + 90 when a <= 45,
// else a - 90. N-S-ish DSUs read W → E, E-W-ish DSUs read S → N.
export function plusOffsetBearingDeg(azimuthDeg: number): number {
  let a = ((azimuthDeg % 180) + 180) % 180;
  if (Math.round(a * 10) / 10 >= 180) a -= 180;
  const b = Math.round(a * 10) / 10 <= 45 ? a + 90 : a - 90;
  return ((b % 360) + 360) % 360;
}

export interface GunbarrelData {
  formations: { formation: string; color: string }[];
  points: {
    well_name: string; formation: string; color: string; well_type: string;
    category: string; novi_wellname: string | null; recon_status: string | null;
    pdp_count_3mi: number | null;    // offset-PDP support (sql/30); null = unscored
    inflation_ratio: number | null;
    handoff_category?: HandoffCategory | null;  // auto classification (server-side)
    context?: boolean;               // near-parcel PDP background (not unit inventory)
    // nearest co-extent PDP in 3-D (narvi.proximity) — planned wells only
    pdp_gap_ft?: number | null; pdp_gap_well?: string | null;
    // BOX flow-unit screen on an adopted BOX stick (flag only; null = not flagged):
    // 'row' | 'either' | 'reviewer', the laterals its window is over, the alternate bench row(s)
    flow_flag?: string | null; flow_over_laterals?: number | null; flow_alt?: string | null;
    offset_ft: number; tvd_ft: number;
  }[];
  links: {
    well_name: string; formation: string; color: string; tvd_ft: number;
    offset_a_ft: number; offset_b_ft: number;
  }[];
  azimuth_deg?: number | null;       // lateral azimuth -> compass axis end-labels
}

export interface GenerateResponse {
  mode: string;
  placed_wells: number;
  placed_legs: number;
  azimuth_deg: number | null;
  summary: string;
  warehouse_notes: string[];
  geojson: GeoJSON.FeatureCollection;
  gunbarrel: GunbarrelData;
}

export interface ParcelInfo {
  label: string;
  area_ac: number;
  geojson: GeoJSON.Geometry;
  // gpkg uploads carry land attributes (Type/Min_Depth/Max_Depth/WI...) and the
  // Tract rows assigned to this DSU; shapefile zips (and older saves) omit them.
  // Display/pass-through only.
  attributes?: Record<string, unknown>;
  tracts?: Array<{ label: string; attributes: Record<string, unknown> }>;
  // CLIENT-SIDE ONLY — never sent by the upload endpoint. The engineer's
  // correlated depth window (ft TVD from surface) + its basis note; lives on
  // the parcel so PARCEL_RESET / parcel-switch can't leave a stale window.
  // Persists via SaveComposedBody.deal_terms; restored on scenario load.
  depthWindow?: DepthWindow;
}

// The engineer's working depth window. PREFILLED from the land file's declared
// DSU depths when they parse as plain numbers ("Surface" / "11,950'"), so bench
// selection defaults sensibly on load — but declared depths are often
// stratigraphic equivalents of a reference log miles away (Toucan: 9,515'
// declared vs ~9,950' correlated), so a prefilled window is flagged
// `fromDeclared` until the engineer edits it. Soft: out-of-window benches flag
// + seed off, stay selectable.
export interface DepthWindow {
  minFt: number | null;
  maxFt: number | null;
  basis: string;                   // provenance, e.g. "correlated by RG, ref log 17 mi NW"
  fromDeclared?: boolean;          // client-only: prefilled from the land file, not yet edited
}

export interface BenchInfo {
  formation: string;
  median_tvd_ft: number | null;
  n_pdp: number;
  n_pud: number;                   // legacy, always 0 (Novi sticks are no longer locations)
  n_res: number;                   // legacy, always 0
  n_box?: number;                  // adoptable BOX sticks
  n_flow?: number;                 // of those in the unit, flagged by the BOX flow-unit screen
  suggested_spacing_ft: number | null;
  note: string;
  n_supported?: number | null;     // BOX sticks with offset support
  depth_allowed?: boolean | null;  // false = outside the deal depth window (soft flag)
  strat_rank?: number | null;      // position in the basin's strat column (0 = shallowest)
  tvd_basis?: string | null;       // provenance of median_tvd_ft (offset tier)
  tvd_local?: boolean | null;      // false = widened past the 1-mi ring
}

export interface InventoryResponse {
  well_count: number;
  geojson: GeoJSON.FeatureCollection;
  gunbarrel: GunbarrelData;
  benches: BenchInfo[];        // overlap inventory (curate)
  dev_benches: BenchInfo[];    // area-developable (override)
}

// "box" = adopted BOX sticks (engineering_db box.location_stick). The old Novi
// "pud" / "res" categories are retired; the server refuses them.
export type Category = "pdp" | "box";

// summary stamped on a curate save (backend /scenarios/curate) — the filter
// recipe needed to restore the editable curate state on load
export interface CurateSummary {
  mode: "curate";
  kept_benches: string[];
  categories: Category[];
  culled_wells: string[];
}

// summary stamped on an override save — the note plus the exact GenerateRequest
// (minus parcel, which reloads from the stored AOI) so a loaded scenario
// restores as an editable recipe, not a frozen snapshot
export interface OverrideSummary {
  note?: string;
  warehouse_notes?: string[];
  generate?: Omit<GenerateRequest, "parcel">;
}

// summary stamped on a composed save (backend /scenarios/composed) — the full
// plan recipe (per-bench sources + generator inputs) so loads restore the
// editable working set
export interface ComposedSummary {
  mode: "composed";
  bench_sources: Record<string, string>;
  categories: Category[];
  culled_wells: string[];
  category_overrides?: Record<string, "PUD" | "UPSIDE">;
  generate?: {
    params?: Record<string, unknown>;
    zones?: ZoneSpec[];
    source_azimuth?: boolean;
    buffer_ft?: number;
  };
  note?: string;
  warehouse_notes?: string[];
  deal_terms?: DealTerms;
}

// Deal terms persisted for the record inside the composed summary: the
// engineer's window + basis, plus the declared gpkg attributes/tracts so a
// reload restores the parcel card. Audit/display only — nothing computes on it.
export interface DealTerms {
  min_depth_ft?: number | null;
  max_depth_ft?: number | null;
  basis?: string;
  attributes?: Record<string, unknown>;
  tracts?: Array<{ label: string; attributes: Record<string, unknown> }>;
}

export interface SaveComposedBody {
  deal_id: string;
  scenario_id: string;
  name: string;
  parcel: GeoJSON.Geometry;
  bench_sources: Record<string, string>;
  categories: Category[];
  culled_wells: string[];
  category_overrides: Record<string, "PUD" | "UPSIDE">;
  params: Params;
  zones: ZoneSpec[];
  source_azimuth: boolean;
  deal_terms?: DealTerms;
  // acknowledge dropping persisted PUD/UPSIDE overrides (409 override_drop
  // guard) — only set on the confirmed retry, never on the first attempt
  force?: boolean;
}

// structured 409 detail from the save endpoints: the persisted scenario carries
// per-well overrides this save would silently revert to auto
export interface OverrideDropDetail {
  code: "override_drop";
  message: string;
  dropped_overrides: Record<string, "PUD" | "UPSIDE">;
}

// what one lateral bearing can hold in the parcel (feasibility card + scan input)
export interface DirectionFeasibility {
  label: string;               // 'grid' | 'long-axis'
  azimuth_deg: number;
  max_lateral_ft: number;
  cross_extent_ft: number;
  note: string;
}

// one swept configuration from /generate/scan, ranked by completed footage
export interface ScanConfig {
  azimuth_label: string;
  azimuth_deg: number;
  well_type: string;           // 'single' | 'uturn'
  spacing_ft: number;
  wells: number;
  legs: number;
  completed_ft: number;
  ft_per_well: number;
  note: string;
}

export interface ScenarioSummary {
  deal_id: string;
  scenario_id: string;
  name: string | null;
  well_type: string;
  objective: string;
  total_wells: number | null;
  total_legs: number | null;
  total_completed_ft: number | null;
  azimuth_deg: number | null;
}

// Error carrying the HTTP status and the raw FastAPI `detail` so callers can
// branch on structured conflicts (409 override_drop) instead of string-matching.
export class ApiError extends Error {
  constructor(message: string, readonly status: number, readonly detail: unknown) {
    super(message);
  }
}

async function jpost<T>(url: string, body: unknown): Promise<T> {
  const r = await fetch(url, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
  if (!r.ok) {
    const detail: unknown = (await r.json().catch(() => ({})) as { detail?: unknown }).detail;
    const msg = typeof detail === "string"
      ? detail
      : (detail as { message?: string } | null)?.message ?? `${url} -> ${r.status}`;
    throw new ApiError(msg, r.status, detail);
  }
  return r.json();
}

async function jget<T>(url: string): Promise<T> {
  const r = await fetch(url);
  if (!r.ok) throw new Error(`${url} -> ${r.status}`);
  return r.json();
}

export const api = {
  generate: (req: GenerateRequest) => jpost<GenerateResponse>("/api/generate", req),

  syntheticParcel: () => jget<ParcelInfo>("/api/parcels/synthetic"),

  // context_radius_ft null = unit wells only (the PDP tile layer provides map
  // context; the gun-barrel is a unit cross-section, not a neighborhood one).
  // min/max_depth_ft = the engineer's deal depth window: out-of-window benches
  // come back with depth_allowed=false (soft flag, still selectable).
  inventory: (parcel: GeoJSON.Geometry, buffer_ft = 5280, categories: Category[] = ["pdp", "box"],
    context_radius_ft: number | null = null,
    min_depth_ft: number | null = null, max_depth_ft: number | null = null) =>
    jpost<InventoryResponse>("/api/parcels/inventory",
      { parcel, buffer_ft, categories, context_radius_ft, min_depth_ft, max_depth_ft }),

  // what each realistic bearing can hold (grid azimuth sourced server-side)
  feasibility: (parcel: GeoJSON.Geometry, p: Params) =>
    jpost<{ directions: DirectionFeasibility[] }>("/api/parcels/feasibility", {
      parcel, setback_ft: p.setback_ft, setback_ns_ft: p.setback_ns_ft,
      setback_ew_ft: p.setback_ew_ft, min_lateral_ft: p.min_lateral_ft,
    }),

  // azimuth x well-type x spacing sweep through the placement engine (pure geometry)
  scan: (parcel: GeoJSON.Geometry, params: Params, azimuths: DirectionFeasibility[]) =>
    jpost<{ configs: ScanConfig[] }>("/api/generate/scan", { parcel, params, azimuths }),

  uploadParcels: async (file: File): Promise<{ parcels: ParcelInfo[] }> => {
    const fd = new FormData();
    fd.append("file", file);
    const r = await fetch("/api/parcels/upload", { method: "POST", body: fd });
    if (!r.ok) throw new Error(`upload -> ${r.status}`);
    return r.json();
  },

  azimuth: (parcel: GeoJSON.Geometry, buffer_ft = 5280) =>
    jpost<{ azimuth_deg: number | null; confident: boolean; note: string }>(
      "/api/warehouse/azimuth", { parcel, buffer_ft }),

  listScenarios: (deal_id?: string) =>
    jget<ScenarioSummary[]>(`/api/scenarios${deal_id ? `?deal_id=${encodeURIComponent(deal_id)}` : ""}`),

  // culled_wells are baked out of the persisted plan server-side (not just hidden)
  saveScenario: (deal_id: string, scenario_id: string, name: string,
    generate: GenerateRequest, culled_wells: string[] = []) =>
    jpost<{ saved_wells: number }>("/api/scenarios",
      { deal_id, scenario_id, name, generate, culled_wells }),

  saveCurateScenario: (
    deal_id: string, scenario_id: string, name: string, parcel: GeoJSON.Geometry,
    // buffer matches api.inventory's fetch so the saved set is exactly the
    // curated view (membership is decided by co-extent overlap, not the buffer)
    kept_benches: string[], categories: Category[], culled_wells: string[] = [], buffer_ft = 5280,
  ) =>
    jpost<{ saved_wells: number }>("/api/scenarios/curate", {
      deal_id, scenario_id, name, parcel, kept_benches, categories, culled_wells, buffer_ft,
    }),

  // culled_wells bake out server-side; the kept BOX sticks + generated wells
  // persist together as one scenario
  saveComposedScenario: (body: SaveComposedBody) =>
    jpost<{ saved_wells: number }>("/api/scenarios/composed", body),

  loadScenario: (deal_id: string, scenario_id: string) =>
    jget<{
      header: Record<string, unknown> & {
        summary?: CurateSummary | OverrideSummary | Record<string, unknown> | null;
        params?: Record<string, unknown> | null;  // persisted ScenarioParams — the
                                                  // restore fallback for saves that
                                                  // predate summary.generate
      };
      geojson: GeoJSON.FeatureCollection; gunbarrel: GunbarrelData;
      parcel: ParcelInfo | null;          // rebuilt from the stored AOI (curate restore)
    }>(
      `/api/scenarios/${encodeURIComponent(deal_id)}/${encodeURIComponent(scenario_id)}`),

  // zipped shapefile of the FC's inventory legs (pud/res/generated — PDP is
  // filtered server-side). layer_name names the .shp/.dbf files inside the zip.
  exportShapefile: async (geojson: GeoJSON.FeatureCollection, layer_name: string): Promise<Blob> => {
    const r = await fetch("/api/export/shapefile", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ geojson, layer_name }),
    });
    if (!r.ok) throw new Error((await r.json().catch(() => ({}))).detail ?? `shapefile export -> ${r.status}`);
    return r.blob();
  },

  deleteScenario: async (deal_id: string, scenario_id: string) => {
    const r = await fetch(`/api/scenarios/${encodeURIComponent(deal_id)}/${encodeURIComponent(scenario_id)}`,
      { method: "DELETE" });
    if (!r.ok) throw new Error(`delete -> ${r.status}`);
    return r.json();
  },
};

export const WAREHOUSE_STACK = ["AVA_0", "BS2_S", "BS3_C", "WCXY", "WCA_1", "WCA_2", "WCB_1", "WCC"];

// BOX flow-unit screen (engineering_db box.stick_screen_record): BOX sets stick density one bench at a
// time, so adjacent benches each get full credit. The stored screen flags WHOLE bench rows where a
// 300 ft TVD window of the DSU plans 2 or more laterals above the most drilled in those benches within
// 5 mi. A flag only: a flagged stick is still adoptable inventory.
export const FLOW_COLOR = "#b45309";
export const FLOW_HINT =
  "BOX flow-unit screen: a 300 ft TVD window of the DSU plans 2 or more laterals above the most drilled in those "
  + "benches within 5 mi; the whole bench row with the least drilled precedent is flagged. Flag only: the sticks stay adoptable.";
export function flowText(flag: string | null | undefined, over?: number | null, alt?: string | null): string {
  if (!flag) return "";
  const o = over != null ? `window ${over.toFixed(1)} laterals over` : "window over";
  if (flag === "reviewer") return `flagged, ${o}; or ${alt ?? "its pair"}: reviewer's choice`;
  if (flag === "either") return `flagged, ${o}; either/or with ${alt ?? "a substitute bench"}`;
  return `flagged, ${o}`;
}
