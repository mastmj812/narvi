import { create } from "zustand";
import {
  api,
  ApiError,
  type Category,
  type ComposedSummary,
  type CurateSummary,
  type GenerateRequest,
  type GenerateResponse,
  type BenchInfo,
  type BenchOpts,
  type GunbarrelData,
  type InventoryResponse,
  type DirectionFeasibility,
  type DealTerms,
  type DepthWindow,
  type OverrideDropDetail,
  type OverrideSummary,
  type Params,
  type ParcelInfo,
  type ScanConfig,
  type ScenarioSummary,
  type ZoneSpec,
} from "./api/client";

// Per-bench inventory source — the core of the unified (no curate/override
// toggle) model: for each bench the user either adopts the BOX sticks,
// generates their own wells, or drops it. The working set = the union across
// benches, plus PDP as reference.
export type BenchSource = "box" | "generate" | "off";

// A recipe saved before the BOX-stick cutover (2026-11) names Novi: its bench
// source "novi" and categories "pud" / "res" replay as BOX sticks on load.
export function forwardSources(src: Record<string, string> | null | undefined): Record<string, BenchSource> {
  return Object.fromEntries(Object.entries(src ?? {}).map(
    ([f, s]) => [f, (s === "novi" ? "box" : s) as BenchSource]));
}
export function forwardCats(cats: string[] | null | undefined): { pdp: boolean; box: boolean } {
  const c = new Set(cats ?? ["pdp", "box"]);
  return { pdp: c.has("pdp"), box: c.has("box") || c.has("pud") || c.has("res") };
}

const DEFAULT_PARAMS: Params = {
  // 330 ft setback is the typical section-line legal setback (default). N/S == E/W
  // by default => the engine uses a uniform buffer; differ them for an asymmetric
  // window (e.g. 100 N/S toe/heel, 330 E/W section lines).
  spacing_ft: 880, setback_ft: 330, setback_ns_ft: 330, setback_ew_ft: 330,
  formation: "WCA_1", target_tvd_ft: 11000,
  well_type: "single", objective: "max_lateral", drill_from: "auto", anchor: "auto",
  azimuth_deg: null, min_lateral_ft: 4000, uturn_min_leg_to_leg_ft: 1200,
};

export function dealIdFor(label: string): string {
  return label.toLowerCase().replace(/[^a-z0-9]+/g, "_").replace(/^_|_$/g, "") || "deal";
}

// Params recoverable from a persisted ScenarioParams jsonb — the restore source
// for override saves that predate summary.generate (wine-rack zones weren't
// kept back then, so those restore single-bench fields only).
const SAVED_PARAM_KEYS = [
  "spacing_ft", "setback_ft", "setback_ns_ft", "setback_ew_ft", "formation",
  "target_tvd_ft", "well_type", "objective", "drill_from", "anchor",
  "azimuth_deg", "min_lateral_ft", "uturn_min_leg_to_leg_ft",
] as const;

function paramsFromScenario(sp: Record<string, unknown> | null | undefined): Partial<Params> {
  if (!sp) return {};
  const out: Record<string, unknown> = {};
  for (const k of SAVED_PARAM_KEYS) {
    if (sp[k] != null) out[k] = sp[k];
  }
  return out as Partial<Params>;
}

// One row per bench in the unified bench table: the union of the unit's overlap
// inventory (BOX stick counts) and the dev menu — the basin's FULL strat column,
// always listed (generate places sticks where there are none). Rows run in column
// order, never TVD order. Overlap counts are the unit's truth; the dev median
// TVD is preferred for generation (offset-sourced first — a BOX stick's target
// TVD may come from a thickness or grid rung).
export interface BenchRow {
  formation: string;
  median_tvd_ft: number | null;
  n_pdp: number;
  n_box: number;                  // adoptable BOX sticks
  n_flow: number;                 // in-unit BOX sticks the BOX flow-unit screen flags
  suggested_spacing_ft: number | null;
  hasBox: boolean;                // any in-unit BOX stick to adopt
  n_supported: number | null;     // BOX sticks with offset support; null in dev-only
  depthAllowed: boolean | null;   // false = outside the deal depth window (soft flag)
  strat_rank: number | null;      // column position; null = off-column code (sorts last)
  tvd_basis: string | null;       // where the TVD came from (offset tier)
  tvd_local: boolean | null;      // false = widened past the ring -> show as approximate
  // TVD contradicts column order against the nearest TVD-bearing neighbour
  // (e.g. "shallower than WCA_1 (12,154')"); null = consistent / no TVD.
  inversion: string | null;
}

// Flag adjacent stratigraphic inversions on the EFFECTIVE TVD (override wins,
// so entering a corrected pick clears the flag). Each row is compared with the
// next TVD-bearing row below it in the column; both sides of a violating pair
// get the note, so one bad label flags two rows, not the whole column.
function flagInversions(rows: BenchRow[], tvdOverride: Record<string, number | null>): void {
  const tvdOf = (r: BenchRow) => tvdOverride[r.formation] ?? r.median_tvd_ft;
  const ft = (v: number) => `${Math.round(v).toLocaleString()}'`;
  const ranked = rows.filter((r) => r.strat_rank != null && tvdOf(r) != null);
  for (let i = 0; i + 1 < ranked.length; i++) {
    const up = ranked[i], dn = ranked[i + 1];
    const tu = tvdOf(up)!, td = tvdOf(dn)!;
    if (tu > td) {
      up.inversion = `deeper than ${dn.formation} (${ft(td)}), which sits below it`;
      dn.inversion = `shallower than ${up.formation} (${ft(tu)}), which sits above it`;
    }
  }
}

// Client-side mirror of the engine's apply_depth_window arithmetic
// (src/narvi/warehouse.py) — recomputed here from the parcel's window so
// editing the window updates the bench flags instantly, without an inventory
// re-fetch. Keep the two in step.
export function depthAllowedFor(
  tvd: number | null, w: DepthWindow | undefined,
): boolean | null {
  if (!w || (w.minFt == null && w.maxFt == null) || tvd == null) return null;
  return tvd >= (w.minFt ?? -Infinity) && tvd <= (w.maxFt ?? Infinity);
}

export function benchRows(
  s: Pick<State, "benches" | "devBenches" | "parcel"> & Partial<Pick<State, "benchTvd">>,
): BenchRow[] {
  const map = new Map<string, BenchRow>();
  const w = s.parcel?.depthWindow;
  for (const b of s.devBenches) {
    map.set(b.formation, {
      formation: b.formation, median_tvd_ft: b.median_tvd_ft,
      n_pdp: b.n_pdp, n_box: b.n_box ?? 0, n_flow: 0,
      suggested_spacing_ft: b.suggested_spacing_ft, hasBox: false,
      n_supported: null,
      depthAllowed: depthAllowedFor(b.median_tvd_ft, w),
      strat_rank: b.strat_rank ?? null, tvd_basis: b.tvd_basis ?? null,
      tvd_local: b.tvd_local ?? null, inversion: null,
    });
  }
  for (const b of s.benches) {
    const dev = map.get(b.formation);
    const tvd = dev?.median_tvd_ft ?? b.median_tvd_ft;
    map.set(b.formation, {
      formation: b.formation,
      median_tvd_ft: tvd,
      n_pdp: b.n_pdp, n_box: b.n_box ?? 0, n_flow: b.n_flow ?? 0,
      suggested_spacing_ft: dev?.suggested_spacing_ft ?? b.suggested_spacing_ft,
      hasBox: (b.n_box ?? 0) > 0,
      n_supported: b.n_supported ?? null,
      depthAllowed: depthAllowedFor(tvd, w),
      strat_rank: dev?.strat_rank ?? null,
      tvd_basis: dev?.median_tvd_ft != null ? dev.tvd_basis ?? null
        : tvd != null ? "in-unit BOX sticks" : null,
      tvd_local: dev?.median_tvd_ft != null ? dev.tvd_local ?? null : tvd != null ? true : null,
      inversion: null,
    });
  }
  const rows = [...map.values()].sort(
    (a, b) => (a.strat_rank ?? Infinity) - (b.strat_rank ?? Infinity)
      || (a.median_tvd_ft ?? Infinity) - (b.median_tvd_ft ?? Infinity));
  flagInversions(rows, s.benchTvd ?? {});
  return rows;
}

// Default sources on inventory load, judged on the same TVD the bench table
// shows (benchRows):
// - window set: every in-window bench with LOCAL TVD evidence starts on —
//   BOX sticks where the unit has them, generate otherwise. Out-of-window and
//   widened-TVD benches (tvd_local false — offsets miles out, e.g. an inverted
//   WCD) start off.
// - no window: BOX sticks wherever the unit has them, everything else off.
// SOFT either way: any bench can still be flipped — that's the override.
function seedBenchSources(
  inv: InventoryResponse, parcel: ParcelInfo,
): Record<string, BenchSource> {
  const w = parcel.depthWindow;
  const windowSet = !!w && (w.minFt != null || w.maxFt != null);
  const src: Record<string, BenchSource> = {};
  for (const r of benchRows({ benches: inv.benches, devBenches: inv.dev_benches, parcel })) {
    if (!windowSet) src[r.formation] = r.hasBox ? "box" : "off";
    else if (r.depthAllowed !== true || r.tvd_local !== true) src[r.formation] = "off";
    else src[r.formation] = r.hasBox ? "box" : "generate";
  }
  return src;
}

// Land files write depths as free text. Only a bare number (commas, optional
// ' / ft) or "Surface" parses; anything formation-relative ("COE", "Base of
// WCB", "9,500 ft -> COE") is left for the engineer — never guessed.
export function parseDeclaredDepth(v: unknown): number | "surface" | null {
  if (typeof v === "number") return Number.isFinite(v) ? v : null;
  if (typeof v !== "string") return null;
  const t = v.trim();
  if (/^surface$/i.test(t)) return "surface";
  const m = /^(\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?\s*(?:'|ft|feet)?$/i.exec(t);
  return m ? Number(m[1].replace(/,/g, "")) : null;
}

// Prefill the working window from the DSU-level declared depths when the
// parcel has no window yet and at least one bound is numeric. Flagged
// fromDeclared so the panel says it's uncorrelated until the engineer edits it.
export function withDeclaredWindow(p: ParcelInfo): ParcelInfo {
  const cur = p.depthWindow;
  if (cur && (cur.minFt != null || cur.maxFt != null || cur.basis)) return p;
  const a = p.attributes ?? {};
  const lo = parseDeclaredDepth(a["Min_Depth"]);
  const hi = parseDeclaredDepth(a["Max_Depth"]);
  const minFt = typeof lo === "number" ? lo : null;
  const maxFt = typeof hi === "number" ? hi : null;
  if (minFt == null && maxFt == null) return p;
  return {
    ...p,
    depthWindow: {
      minFt, maxFt, fromDeclared: true,
      basis: `land file declared ${String(a["Min_Depth"] ?? "—")} → `
        + `${String(a["Max_Depth"] ?? "—")} (uncorrelated)`,
    },
  };
}

// The generator zones implied by the bench table: every generate-sourced bench,
// TVD/spacing resolved hard-override -> bench control -> deal-level default.
export function zonesForGenerate(
  s: Pick<State, "benches" | "devBenches" | "benchSource" | "benchTvd" | "benchSpacing"
    | "benchOpts" | "params" | "parcel">,
): ZoneSpec[] {
  return benchRows(s)
    .filter((r) => s.benchSource[r.formation] === "generate")
    .map((r) => ({
      formation: r.formation,
      target_tvd_ft: s.benchTvd[r.formation] ?? r.median_tvd_ft ?? s.params.target_tvd_ft,
      spacing_ft: s.benchSpacing[r.formation] ?? r.suggested_spacing_ft ?? s.params.spacing_ft,
      // per-bench overrides ride only when set, so a plan without them builds
      // byte-identical requests (staleness keys on the request JSON)
      ...s.benchOpts[r.formation],
    }));
}

// The per-bench overrides a saved zone list carries (absent/null keys dropped).
function benchOptsFromZones(zones: ZoneSpec[]): Record<string, BenchOpts> {
  const out: Record<string, BenchOpts> = {};
  for (const z of zones) {
    const o: BenchOpts = {};
    if (z.well_type) o.well_type = z.well_type;
    if (z.offset_ft != null) o.offset_ft = z.offset_ft;
    if (z.min_lateral_ft != null) o.min_lateral_ft = z.min_lateral_ft;
    if (Object.keys(o).length) out[z.formation] = o;
  }
  return out;
}

export function buildRequestFrom(
  s: Pick<State, "parcel" | "params" | "sourceAzimuth" | "benches" | "devBenches"
    | "benchSource" | "benchTvd" | "benchSpacing" | "benchOpts">,
): GenerateRequest | null {
  if (!s.parcel) return null;
  const zones = zonesForGenerate(s);
  if (zones.length === 0) return null;
  return {
    parcel: s.parcel.geojson, params: s.params, mode: "winerack",
    zones, source_azimuth: s.sourceAzimuth, buffer_ft: 5280,
    // score fresh sticks so the gun-barrel shows the handoff category (the
    // same PDP/PUD/UPSIDE the workbook inventory tab will carry)
    score_support: true,
    // deal depth window rides the recipe: out-of-window zones generate normally
    // but the violation lands in warehouse_notes (and the saved summary)
    min_depth_ft: s.parcel.depthWindow?.minFt ?? null,
    max_depth_ft: s.parcel.depthWindow?.maxFt ?? null,
  };
}

// True when generate-sourced benches exist but the on-screen result doesn't
// match the current recipe (params/zone changed, or nothing generated yet) —
// the working set is missing/stale until the user regenerates.
export function genStale(s: State): boolean {
  const req = buildRequestFrom(s);
  if (!req) return false;
  return !s.result || s.lastGenKey !== JSON.stringify(req);
}

type ComposeSlice = Pick<State, "inventory" | "result" | "benchSource" | "cats" | "culledWells">;

// The composed working-set FeatureCollection: box-sourced benches' BOX sticks from
// the inventory + generate-sourced benches' wells from the result + PDP always
// (reality/reference, independent of bench source), culls across everything.
export function composeFC(s: ComposeSlice): GeoJSON.FeatureCollection | null {
  const inv = s.inventory?.geojson ?? null;
  const gen = s.result?.geojson ?? null;
  if (!inv && !gen) return null;
  const culled = new Set(s.culledWells);
  const features: GeoJSON.Feature[] = [];
  if (inv) {
    for (const f of inv.features) {
      const p = f.properties ?? {};
      if (p.kind === "leg" || p.kind === "turn") {
        if (culled.has(p.well_name)) continue;
        if (p.context || p.category === "pdp") {
          if (s.cats.pdp) features.push(f);
        } else if (p.kind === "turn") {
          if (s.benchSource[p.formation] === "box" && s.cats.box) features.push(f);
        } else if (p.category === "box"
            && s.benchSource[p.formation] === "box" && s.cats.box) {
          features.push(f);
        }
      } else if (p.kind !== "window") {
        features.push(f);         // parcel etc.
      }
    }
  }
  if (gen) {
    for (const f of gen.features) {
      const p = f.properties ?? {};
      if (p.kind === "parcel") { if (!inv) features.push(f); continue; }
      if (p.kind === "window") { features.push(f); continue; }
      if (culled.has(p.well_name)) continue;
      if (s.benchSource[p.formation] === "generate") features.push(f);
    }
  }
  return { type: "FeatureCollection", features };
}

// The composed gun-barrel: same source rules as composeFC. PDP points carry
// context=true so the chart's plan census excludes them (they render solid and
// full-size — reference, not dimmed).
export function composeGunbarrel(s: ComposeSlice): GunbarrelData | null {
  const inv = s.inventory?.gunbarrel ?? null;
  const gen = s.result?.gunbarrel ?? null;
  if (!inv && !gen) return null;
  const culled = new Set(s.culledWells);
  const points: GunbarrelData["points"] = [];
  const links: GunbarrelData["links"] = [];
  if (inv) {
    for (const p of inv.points) {
      if (culled.has(p.well_name)) continue;
      if (p.category === "pdp" || p.context) {
        if (s.cats.pdp) points.push({ ...p, context: true });
      } else if (p.category === "box"
          && s.benchSource[p.formation] === "box" && s.cats.box) {
        points.push(p);
      }
    }
    for (const l of inv.links) {
      if (!culled.has(l.well_name) && s.benchSource[l.formation] === "box" && s.cats.box) links.push(l);
    }
  }
  if (gen) {
    for (const p of gen.points) {
      if (culled.has(p.well_name)) continue;
      if (p.category !== "pdp" && s.benchSource[p.formation] === "generate") points.push(p);
    }
    for (const l of gen.links) {
      if (!culled.has(l.well_name) && s.benchSource[l.formation] === "generate") links.push(l);
    }
  }
  if (points.length === 0) return null;
  return {
    formations: [],               // legend rebuilt client-side (colorForBlueox)
    points, links,
    azimuth_deg: gen?.azimuth_deg ?? inv?.azimuth_deg ?? null,
  };
}

// Category overrides restricted to wells that exist in the CURRENT working
// set. Turning a bench off (or a regenerate that drops a well) orphans its
// overrides, and the server hard-400s on an override naming an unknown well
// rather than silently dropping it (deliberate typo guard) — so a save after
// removing a bench would fail forever with no UI handle on the stale keys
// (alch_kyle: BS benches turned off after losing Bone Spring rights left
// BS2_S overrides pointing at nothing). Overridable wells = the composed
// gun-barrel's planned points (PDP is fixed and never overridable).
export function pruneOverrides(
  s: ComposeSlice & Pick<State, "categoryOverrides">,
): Record<string, "PUD" | "UPSIDE"> {
  const gb = composeGunbarrel(s);
  const known = new Set(
    (gb?.points ?? [])
      .filter((p) => p.category !== "pdp" && !p.context)
      .map((p) => p.well_name),
  );
  return Object.fromEntries(
    Object.entries(s.categoryOverrides).filter(([n]) => known.has(n)),
  ) as Record<string, "PUD" | "UPSIDE">;
}

// The FC for EXPORT: composed working set minus context wells (offset background
// is for the eyes, never for the GeoJSON/CSV handoff).
export function exportFC(s: State): GeoJSON.FeatureCollection | null {
  const fc = composeFC(s);
  if (!fc) return null;
  return { ...fc, features: fc.features.filter((f) => !(f.properties?.context)) };
}

interface State {
  parcels: ParcelInfo[];
  parcel: ParcelInfo | null;

  // inventory (per-deal, fetched explicitly via "Load inventory")
  inventory: InventoryResponse | null;
  // parcel feasibility card (fetched alongside the inventory) + config scan
  feasibility: DirectionFeasibility[] | null;
  scan: ScanConfig[] | null;
  scanning: boolean;
  benches: BenchInfo[];            // overlap inventory (unit truth: BOX stick counts)
  devBenches: BenchInfo[];         // area-developable benches (generation control)
  benchSource: Record<string, BenchSource>;
  cats: Record<Category, boolean>;
  culledWells: string[];           // per-well cull (by well_name) — hidden from map/export
  // per-well handoff-category override (well_name -> PUD | UPSIDE). Auto value
  // comes from the server (pdp_count_3mi >= 3 -> PUD); shift-click on the
  // gun-barrel toggles. Applied server-side at save (PDP wells not overridable).
  categoryOverrides: Record<string, "PUD" | "UPSIDE">;

  // generator (deal-level params; per-bench TVD/spacing live on the bench rows)
  params: Params;
  sourceAzimuth: boolean;
  benchSpacing: Record<string, number>;   // per-bench leg-to-leg override (formation -> ft)
  // per-bench hard TVD override (formation -> ft) for generated locations —
  // trumps the warehouse median (novi_intel WCB_2 TVDs can run deep / mis-tagged;
  // the geologist's number wins). Structural, so it resets on parcel change.
  benchTvd: Record<string, number>;
  // per-bench generator overrides (formation -> well type / pinned offset /
  // min lateral); absent = the deal-level params. Mixes U-turn and single
  // benches in one stack (Vault S2). Structural: resets on parcel change.
  benchOpts: Record<string, BenchOpts>;
  result: GenerateResponse | null;
  lastGenKey: string | null;       // JSON of the request behind `result` (staleness)
  // identity of the loaded / last-saved scenario — drives the "loaded" marker in
  // the scenario list, seeds the save-name box, and names exports
  loaded: { deal_id: string; scenario_id: string; name: string | null } | null;

  loading: boolean;
  error: string | null;
  scenarios: ScenarioSummary[];
  // Save-button feedback: the server re-derives + regenerates, so a save takes
  // seconds and the list re-sort alone isn't a confirmation (a re-save of the
  // top row doesn't move). `at` = completion time; `msg` = rollup or error.
  saveStatus: { state: "idle" | "saving" | "saved" | "error"; at?: number; msg?: string };

  // map overlays: Texas/NM survey grid (blocks + sections) + basin-wide PDP tiles
  showBlocks: boolean;
  showSections: boolean;
  showPdpWells: boolean;
  supportColor: boolean;          // color pud/res legs by offset-PDP support (sql/30) + dim unsupported

  // gun-barrel: mirror the x-axis (offset sign is canonical +=E/S; the user may
  // prefer the section laid out the other way round)
  gbFlip: boolean;

  setParcels: (p: ParcelInfo[]) => void;
  selectParcel: (p: ParcelInfo | null) => void;
  // rename a deal in place (uploads carry placeholder labels — the shapefile is
  // geometry-only; the user names deals). Keeps inventory/results: same geometry.
  renameParcel: (oldLabel: string, newLabel: string) => void;
  // the engineer's correlated depth window — lives ON the selected parcel (so
  // parcel switches/resets carry the right window); flags recompute instantly
  setDepthWindow: (patch: Partial<DepthWindow>) => void;
  loadSynthetic: () => Promise<void>;
  uploadParcels: (file: File) => Promise<void>;
  // seed: false keeps the current bench sources / params instead of reseeding
  // them from the discovered benches (used when restoring a saved scenario —
  // the recipe must survive the inventory arriving)
  fetchInventory: (opts?: { seed?: boolean }) => Promise<void>;
  // config scan (azimuth x type x spacing through the placement engine) + adopt
  runScan: () => Promise<void>;
  adoptConfig: (c: ScanConfig) => void;
  setBenchSource: (formation: string, src: BenchSource) => void;
  toggleCat: (c: Category) => void;
  toggleCull: (wellName: string) => void;
  restoreAllCulled: () => void;
  // toggle the PUD/UPSIDE override for a planned well; `auto` is the server's
  // classification (the toggle flips away from the effective value, and
  // clearing back to the auto value removes the override entirely)
  toggleCategoryOverride: (wellName: string, auto: "PUD" | "UPSIDE") => void;

  setParam: <K extends keyof Params>(k: K, v: Params[K]) => void;
  setSourceAzimuth: (v: boolean) => void;
  setBenchSpacing: (f: string, v: number) => void;
  setBenchTvd: (f: string, v: number | null) => void;   // null/NaN clears the override
  // patch one bench's overrides; a null/NaN/"" value clears that key
  setBenchOpt: (f: string, patch: Partial<BenchOpts>) => void;
  buildRequest: () => GenerateRequest | null;
  generate: () => Promise<void>;

  refreshScenarios: () => Promise<void>;
  save: (name: string) => Promise<void>;
  load: (deal_id: string, scenario_id: string) => Promise<void>;
  remove: (deal_id: string, scenario_id: string) => Promise<void>;

  setShowBlocks: (v: boolean) => void;
  setShowSections: (v: boolean) => void;
  setShowPdpWells: (v: boolean) => void;
  setSupportColor: (v: boolean) => void;
  toggleGbFlip: () => void;
}

// state cleared whenever the working parcel changes
const PARCEL_RESET = {
  result: null, inventory: null, benches: [] as BenchInfo[], devBenches: [] as BenchInfo[],
  benchSource: {} as Record<string, BenchSource>, benchSpacing: {} as Record<string, number>,
  benchTvd: {} as Record<string, number>, culledWells: [] as string[],
  benchOpts: {} as Record<string, BenchOpts>,
  feasibility: null, scan: null, scanning: false,
  categoryOverrides: {} as Record<string, "PUD" | "UPSIDE">,
  lastGenKey: null, loaded: null, error: null,
  saveStatus: { state: "idle" as const },
};

export const useStore = create<State>((set, get) => ({
  parcels: [],
  parcel: null,

  inventory: null,
  feasibility: null,
  scan: null,
  scanning: false,
  benches: [],
  devBenches: [],
  benchSource: {},
  cats: { pdp: true, box: true },
  culledWells: [],
  categoryOverrides: {},

  params: { ...DEFAULT_PARAMS },
  sourceAzimuth: true,
  benchSpacing: {},
  benchTvd: {},
  benchOpts: {},
  result: null,
  lastGenKey: null,
  loaded: null,

  loading: false,
  error: null,
  scenarios: [],
  saveStatus: { state: "idle" },

  // survey grid on by default so it's visible without hunting for a toggle;
  // both are zoom-gated (blocks z8, sections z11) and lazy-fetched by MapView.
  showBlocks: true,
  showSections: true,
  showPdpWells: true,
  supportColor: false,
  gbFlip: false,

  setParcels: (parcels) => set({ parcels }),

  // Picking a parcel (upload / dropdown / synthetic) NEVER auto-queries the
  // warehouse — a multi-polygon upload would otherwise fire an expensive
  // inventory fetch for whichever DSU happens to be first. The user starts the
  // fetch explicitly via the "Load inventory" button (fetchInventory).
  selectParcel: (parcel) => set({ parcel, ...PARCEL_RESET }),

  renameParcel: (oldLabel, newLabel) =>
    set((s) => {
      const name = newLabel.trim();
      // empty or colliding with another deal's label -> ignore (labels key the
      // deal list and dealIdFor; a dup would merge two deals' saves)
      if (!name || name === oldLabel || s.parcels.some((p) => p.label === name)) return {};
      return {
        parcels: s.parcels.map((p) => (p.label === oldLabel ? { ...p, label: name } : p)),
        parcel: s.parcel?.label === oldLabel ? { ...s.parcel, label: name } : s.parcel,
      };
    }),

  setDepthWindow: (patch) =>
    set((s) => {
      if (!s.parcel) return {};
      // any edit makes the window the engineer's own (drops the
      // "prefilled from the land file" flag)
      const dw: DepthWindow = {
        minFt: null, maxFt: null, basis: "", ...s.parcel.depthWindow, ...patch,
        fromDeclared: false,
      };
      const label = s.parcel.label;
      return {
        parcel: { ...s.parcel, depthWindow: dw },
        parcels: s.parcels.map((p) => (p.label === label ? { ...p, depthWindow: dw } : p)),
      };
    }),

  loadSynthetic: async () => {
    try {
      const p = await api.syntheticParcel();
      set({ parcels: [p], parcel: p, ...PARCEL_RESET });
    } catch (e) { set({ error: String(e) }); }
  },

  uploadParcels: async (file) => {
    try {
      const parcels = (await api.uploadParcels(file)).parcels.map(withDeclaredWindow);
      set({ parcels, parcel: parcels[0] ?? null, ...PARCEL_RESET });
    } catch (e) { set({ error: String(e) }); }
  },

  // Discover the parcel's actual benches (basin-correct — Delaware OR Midland)
  // and seed the bench sources + the single-bench generator defaults from them,
  // so nothing is hardcoded to one basin.
  fetchInventory: async (opts) => {
    const s = get();
    if (!s.parcel) return;
    const seed = opts?.seed ?? true;
    set({ loading: true, error: null });
    const dw = s.parcel.depthWindow;
    try {
      const inv = await api.inventory(s.parcel.geojson, 5280, ["pdp", "box"],
        null, dw?.minFt ?? null, dw?.maxFt ?? null);
      const sourceable = inv.dev_benches.filter((b) => b.n_pdp >= 3);
      const shallow = sourceable.find((b) => b.median_tvd_ft != null)
        ?? inv.benches.find((b) => b.median_tvd_ft != null);
      set({
        inventory: inv, benches: inv.benches, devBenches: inv.dev_benches,
        ...(seed ? {
          benchSource: seedBenchSources(inv, s.parcel),
          params: shallow
            ? { ...get().params, formation: shallow.formation,
                target_tvd_ft: shallow.median_tvd_ft ?? get().params.target_tvd_ft }
            : get().params,
        } : {}),
        loading: false,
      });
      // feasibility card rides along (best-effort — a failure never blocks the
      // inventory; the scan re-fetches with current params anyway)
      try {
        const f = await api.feasibility(s.parcel.geojson, get().params);
        set({ feasibility: f.directions });
      } catch { /* card just doesn't render */ }
    } catch (e) { set({ error: String(e), loading: false }); }
  },

  runScan: async () => {
    const s = get();
    if (!s.parcel) return;
    set({ scanning: true, error: null });
    try {
      // fresh feasibility so the scan honors the CURRENT setbacks/min-lateral
      const f = await api.feasibility(s.parcel.geojson, s.params);
      const r = await api.scan(s.parcel.geojson, s.params, f.directions);
      set({ feasibility: f.directions, scan: r.configs, scanning: false });
    } catch (e) { set({ error: String(e), scanning: false }); }
  },

  // Adopt a scan row: deal-level azimuth/type/spacing become the generator
  // params (azimuth as an EXPLICIT override — reproducible, not re-sourced),
  // and benches already set to generate follow the adopted spacing (per-bench
  // spacing otherwise overrides the deal default and the adoption would no-op).
  adoptConfig: (c) =>
    set((s) => {
      const benchSpacing = { ...s.benchSpacing };
      for (const [f, src] of Object.entries(s.benchSource)) {
        if (src === "generate") benchSpacing[f] = c.spacing_ft;
      }
      return {
        params: {
          ...s.params, azimuth_deg: c.azimuth_deg, spacing_ft: c.spacing_ft,
          well_type: c.well_type as Params["well_type"],
        },
        benchSpacing,
      };
    }),

  setBenchSource: (formation, src) =>
    set((s) => ({ benchSource: { ...s.benchSource, [formation]: src } })),

  toggleCat: (c) => set((s) => ({ cats: { ...s.cats, [c]: !s.cats[c] } })),

  toggleCull: (wellName) =>
    set((s) => ({
      culledWells: s.culledWells.includes(wellName)
        ? s.culledWells.filter((x) => x !== wellName)
        : [...s.culledWells, wellName],
    })),
  restoreAllCulled: () => set({ culledWells: [] }),

  toggleCategoryOverride: (wellName, auto) =>
    set((s) => {
      const overrides = { ...s.categoryOverrides };
      const effective = overrides[wellName] ?? auto;
      const next = effective === "PUD" ? "UPSIDE" : "PUD";
      // flipping back to the auto value clears the override (auto stays live)
      if (next === auto) delete overrides[wellName];
      else overrides[wellName] = next;
      return { categoryOverrides: overrides };
    }),

  setParam: (k, v) => set((s) => ({ params: { ...s.params, [k]: v } })),
  setSourceAzimuth: (sourceAzimuth) => set({ sourceAzimuth }),
  setBenchSpacing: (f, v) => set((s) => ({ benchSpacing: { ...s.benchSpacing, [f]: v } })),
  setBenchTvd: (f, v) => set((s) => {
    const benchTvd = { ...s.benchTvd };
    if (v == null || !Number.isFinite(v) || v <= 0) delete benchTvd[f];
    else benchTvd[f] = v;
    return { benchTvd };
  }),

  setBenchOpt: (f, patch) => set((s) => {
    const cur: BenchOpts = { ...s.benchOpts[f] };
    for (const [k, v] of Object.entries(patch) as [keyof BenchOpts, unknown][]) {
      if (v == null || v === "" || (typeof v === "number" && !Number.isFinite(v))) delete cur[k];
      else (cur as Record<string, unknown>)[k] = v;
    }
    const benchOpts = { ...s.benchOpts };
    if (Object.keys(cur).length) benchOpts[f] = cur; else delete benchOpts[f];
    return { benchOpts };
  }),

  buildRequest: () => buildRequestFrom(get()),

  generate: async () => {
    const req = get().buildRequest();
    if (!req) { set({ error: "set at least one bench to generate" }); return; }
    set({ loading: true, error: null });
    try {
      set({ result: await api.generate(req), lastGenKey: JSON.stringify(req), loading: false });
    } catch (e) { set({ error: String(e), loading: false }); }
  },

  refreshScenarios: async () => {
    try { set({ scenarios: await api.listScenarios() }); }
    catch (e) { set({ error: String(e) }); }
  },

  // One save for the whole composed plan: the server re-derives the kept BOX
  // baseline, regenerates the generate-sourced benches from the recipe, merges,
  // bakes culls out, and persists — so the saved rows never depend on client
  // display state.
  save: async (name) => {
    const s = get();
    if (!s.parcel || !s.inventory) return;
    const deal = dealIdFor(s.parcel.label);
    // scenario_id derives from the NAME so differently-named saves are distinct
    // rows; re-saving under the same name overwrites that row (deliberate).
    const slug = dealIdFor(name || s.parcel.label);
    // Overrides for wells no longer in the working set (bench turned off,
    // regenerate dropped a well) would 400 the save — prune to the wells
    // that actually exist, and keep the store in step.
    const categoryOverrides = pruneOverrides(s);
    // Deal terms ride the summary for the record: engineer's window + basis,
    // plus the declared gpkg attributes/tracts so a reload restores the card.
    const dw = s.parcel.depthWindow;
    const hasTerms = (dw && (dw.minFt != null || dw.maxFt != null || dw.basis))
      || Object.keys(s.parcel.attributes ?? {}).length > 0
      || (s.parcel.tracts ?? []).length > 0;
    const dealTerms: DealTerms | undefined = hasTerms ? {
      min_depth_ft: dw?.minFt ?? null, max_depth_ft: dw?.maxFt ?? null,
      basis: dw?.basis ?? "",
      attributes: s.parcel.attributes ?? {}, tracts: s.parcel.tracts ?? [],
    } : undefined;
    set({ saveStatus: { state: "saving" } });
    try {
      const finalName = name || s.parcel.label;
      const body = {
        deal_id: deal, scenario_id: `plan_${slug}`, name: finalName,
        parcel: s.parcel.geojson,
        bench_sources: s.benchSource,
        categories: (["pdp", "box"] as Category[]).filter((c) => s.cats[c]),
        culled_wells: s.culledWells,
        category_overrides: categoryOverrides,
        params: s.params,
        zones: zonesForGenerate(s),
        source_azimuth: s.sourceAzimuth,
        deal_terms: dealTerms,
      };
      let saved: { saved_wells: number };
      try {
        saved = await api.saveComposedScenario(body);
      } catch (e) {
        // 409 override_drop: the PERSISTED scenario carries PUD/UPSIDE overrides
        // on wells still in this plan that this save would silently reset to
        // auto — usually a client whose override state was cleared between load
        // and save (parcel reselect; the toucan_2 shipped-workbook incident).
        // Confirm the revert explicitly, then retry with force.
        const detail = e instanceof ApiError && e.status === 409
          ? (e.detail as Partial<OverrideDropDetail> | null) : null;
        if (detail?.code !== "override_drop") throw e;
        const dropped = detail.dropped_overrides ?? {};
        const wells = Object.entries(dropped)
          .map(([w, c]) => `  • ${w} — saved as ${c}`).join("\n");
        const ok = window.confirm(
          `The saved scenario has ${Object.keys(dropped).length} per-well ` +
          `PUD/UPSIDE override(s) that this save would reset to the automatic ` +
          `classification:\n\n${wells}\n\n` +
          `If you didn't intend to clear them, cancel and re-load the scenario ` +
          `first. Save anyway and discard these overrides?`);
        if (!ok) { set({ saveStatus: { state: "idle" } }); return; }
        saved = await api.saveComposedScenario({ ...body, force: true });
      }
      await get().refreshScenarios();
      // the saved scenario is now "the one we're working on" — the loaded marker
      // and the name box follow it (a legacy-loaded id is superseded by plan_*)
      set({
        loaded: { deal_id: deal, scenario_id: `plan_${slug}`, name: finalName },
        categoryOverrides,
        saveStatus: {
          state: "saved", at: Date.now(),
          msg: `${saved.saved_wells} well${saved.saved_wells === 1 ? "" : "s"}`,
        },
      });
    } catch (e) {
      set({ error: String(e), saveStatus: { state: "error", at: Date.now(), msg: String(e) } });
    }
  },

  load: async (deal_id, scenario_id) => {
    set({ loading: true, error: null });
    try {
      const r = await api.loadScenario(deal_id, scenario_id);
      const meta = get().scenarios.find((s) => s.deal_id === deal_id && s.scenario_id === scenario_id);
      const summary = r.header?.summary as
        Partial<ComposedSummary> | Partial<CurateSummary> | null | undefined;
      const mergeParcels = (restored: ParcelInfo) =>
        get().parcels.some((p) => p.label === restored.label)
          ? get().parcels : [...get().parcels, restored];

      if (summary?.mode === "composed" && r.parcel) {
        // composed save = the full recipe: restore bench sources + generator
        // inputs, refetch live inventory, regenerate the generate benches —
        // the working set reconstructs editable, exactly as saved
        const cs = summary as ComposedSummary;
        const zones = cs.generate?.zones ?? [];
        // rehydrate deal terms (depth window + declared gpkg attrs/tracts)
        // onto the rebuilt parcel — the AOI in the DB is geometry-only
        // a save made before the window prefill existed (blank window) gets the
        // declared prefill too; a saved window always wins
        const dt = cs.deal_terms;
        const restoredParcel: ParcelInfo = dt ? withDeclaredWindow({
          ...r.parcel,
          attributes: dt.attributes ?? r.parcel.attributes,
          tracts: dt.tracts ?? r.parcel.tracts,
          depthWindow: (dt.min_depth_ft != null || dt.max_depth_ft != null || dt.basis)
            ? { minFt: dt.min_depth_ft ?? null, maxFt: dt.max_depth_ft ?? null,
                basis: dt.basis ?? "",
                // a prefill saved without edits still reads as uncorrelated
                fromDeclared: (dt.basis ?? "").startsWith("land file declared") }
            : undefined,
        }) : r.parcel;
        set({
          parcels: mergeParcels(restoredParcel), parcel: restoredParcel, ...PARCEL_RESET,
          loaded: { deal_id, scenario_id, name: meta?.name ?? null },
          // DEFAULT_PARAMS base, NOT the current store: a load must replace
          // generator state, never layer the recipe over the previously
          // loaded scenario's residue. paramsFromScenario drops nulls, so a
          // saved azimuth_deg=null (= auto) could never clear a leftover
          // explicit azimuth — the runaway_10k-after-runaway_uturn bug
          // (wells regenerated 90° off axis).
          params: { ...DEFAULT_PARAMS, ...paramsFromScenario(cs.generate?.params) },
          sourceAzimuth: cs.generate?.source_azimuth ?? true,
          benchSource: forwardSources(cs.bench_sources),
          cats: forwardCats(cs.categories ?? []),
          benchTvd: Object.fromEntries(zones.map((z) => [z.formation, z.target_tvd_ft])),
          benchSpacing: Object.fromEntries(zones.filter((z) => z.spacing_ft != null)
            .map((z) => [z.formation, z.spacing_ft as number])),
          benchOpts: benchOptsFromZones(zones),
        });
        await get().fetchInventory({ seed: false });
        set({
          culledWells: cs.culled_wells ?? [],
          categoryOverrides: cs.category_overrides ?? {},
          loading: false,
        });
        if (Object.values(cs.bench_sources ?? {}).includes("generate")) {
          await get().generate();
        }
        return;
      }

      if (summary?.mode === "curate" && r.parcel) {
        // legacy curate save = a filter recipe over live inventory — map it into
        // the unified model: kept benches with BOX sticks -> source 'box'
        set({
          parcels: mergeParcels(r.parcel), parcel: r.parcel, ...PARCEL_RESET,
          loaded: { deal_id, scenario_id, name: meta?.name ?? null },
          // curate saves carry no generator recipe — reset to defaults so a
          // later manual generate doesn't inherit the previous scenario's
          // params (same leak class as the composed path).
          params: { ...DEFAULT_PARAMS },
          sourceAzimuth: true,
        });
        await get().fetchInventory({ seed: false });
        const kept = new Set(summary.kept_benches ?? []);
        const src: Record<string, BenchSource> = {};
        for (const row of benchRows(get())) {
          src[row.formation] = kept.has(row.formation) && row.hasBox ? "box" : "off";
        }
        set({
          benchSource: src,
          cats: forwardCats(summary.categories),
          culledWells: summary.culled_wells ?? [],
          loading: false,
        });
        return;
      }

      // legacy override save: show the persisted wells immediately (frozen
      // result) and map the recipe into the unified model — the generated
      // formations become generate-sourced benches, so the plan stays editable.
      const gen = (summary as OverrideSummary | null | undefined)?.generate;
      const restored = r.parcel;
      // deal_id derives from the parcel label on save, so it identifies the
      // parcel whether the current one carries the shapefile name or the slug
      const cur = get().parcel;
      const sameParcel = restored != null && cur != null && dealIdFor(cur.label) === deal_id;
      const parcels = restored && !sameParcel && !get().parcels.some((p) => p.label === restored.label)
        ? [...get().parcels, restored] : get().parcels;
      // DEFAULT_PARAMS base for the same reason as the composed path: the
      // restore must not inherit the previously loaded scenario's params.
      const params: Params = gen
        ? { ...DEFAULT_PARAMS, ...gen.params }
        : { ...DEFAULT_PARAMS, ...paramsFromScenario(r.header?.params) };
      const zones = gen?.zones ?? [];
      const src: Record<string, BenchSource> = {};
      for (const z of zones) src[z.formation] = "generate";
      if (zones.length === 0 && params.formation) src[params.formation] = "generate";
      for (const pt of (r.gunbarrel?.points ?? []) as GunbarrelData["points"]) {
        if (pt.category === "generated") src[pt.formation] = "generate";
      }
      set({
        parcels,
        parcel: sameParcel ? cur : restored ?? cur,
        ...(sameParcel ? {} : { inventory: null, benches: [], devBenches: [] }),
        params,
        // default true, never the previous scenario's setting
        sourceAzimuth: gen?.source_azimuth ?? true,
        benchSource: src,
        benchTvd: zones.length
          ? Object.fromEntries(zones.map((z) => [z.formation, z.target_tvd_ft]))
          : (params.formation ? { [params.formation]: params.target_tvd_ft } : {}),
        benchSpacing: zones.length
          ? Object.fromEntries(zones.filter((z) => z.spacing_ft != null)
              .map((z) => [z.formation, z.spacing_ft as number]))
          : (params.formation ? { [params.formation]: params.spacing_ft } : {}),
        benchOpts: benchOptsFromZones(zones),
        culledWells: [],
        lastGenKey: null,
        loaded: { deal_id, scenario_id, name: meta?.name ?? null },
        result: {
          mode: "loaded", placed_wells: 0, placed_legs: 0, azimuth_deg: null,
          summary: `loaded ${deal_id} / ${scenario_id}`, warehouse_notes: [],
          geojson: r.geojson, gunbarrel: r.gunbarrel,
        },
        loading: false,
      });
      // background refetch: the persisted wells render immediately; PDP context
      // fades in when the inventory for the restored parcel arrives. seed:false
      // so the arriving benches don't clobber the restored recipe.
      if (restored && (!sameParcel || !get().inventory)) void get().fetchInventory({ seed: false });
    } catch (e) { set({ error: String(e), loading: false }); }
  },

  remove: async (deal_id, scenario_id) => {
    try { await api.deleteScenario(deal_id, scenario_id); await get().refreshScenarios(); }
    catch (e) { set({ error: String(e) }); }
  },

  setShowBlocks: (showBlocks) => set({ showBlocks }),
  setShowSections: (showSections) => set({ showSections }),
  setShowPdpWells: (showPdpWells) => set({ showPdpWells }),
  setSupportColor: (supportColor) => set({ supportColor }),
  toggleGbFlip: () => set((s) => ({ gbFlip: !s.gbFlip })),
}));
