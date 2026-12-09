import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { FLOW_COLOR, FLOW_HINT, PDP_STANDOFF_FT, flowText, plusOffsetBearingDeg, type GunbarrelData } from "../api/client";
import { colorForBlueox, colorForSupport, SUPPORT_LEGEND } from "../map/formations";
import { composeGunbarrel, useStore } from "../store";

const M = { l: 46, r: 12, t: 10, b: 22 };

type Pt = GunbarrelData["points"][number];

// Symbology keys on the HANDOFF category (what the workbook inventory tab will
// say): existing producer (PDP) = solid circle; PUD = hollow (white) circle;
// UPSIDE = hollow star. Color = formation_blueox (erebor convention).
// Click culls the well; shift-click flips a planned well's PUD/UPSIDE.
// Restore culls: PDP via its stick on the basin-wide map layer; anything via
// "restore all" in the scenario bar. PDP are existing wells shown for spacing
// reference — solid + full opacity, out of the planned well/leg count. Only a
// genuinely non-PDP offset point renders small + faded.
function starPoints(cx: number, cy: number, r: number): string {
  const pts: string[] = [];
  for (let i = 0; i < 10; i++) {
    const a = (Math.PI / 5) * i - Math.PI / 2;
    const rr = i % 2 === 0 ? r : r * 0.45;
    pts.push(`${cx + rr * Math.cos(a)},${cy + rr * Math.sin(a)}`);
  }
  return pts.join(" ");
}

function Marker({ p, eff, cx, cy, color, on, onToggle }: {
  p: Pt; eff: "PDP" | "PUD" | "UPSIDE"; cx: number; cy: number; color: string;
  on: (p: Pt | null, e?: React.MouseEvent) => void;
  onToggle: (p: Pt, e: React.MouseEvent) => void;
}) {
  const faded = p.context && p.category !== "pdp";
  const r = faded ? 3 : 4;
  const solid = eff === "PDP";
  const paint = {
    fill: solid ? color : "#ffffff",
    stroke: solid ? "#3f3f46" : color,
    strokeWidth: solid ? 0.7 : 1.5,
    opacity: faded ? 0.35 : 1,
  };
  const h = {
    onMouseEnter: (e: React.MouseEvent) => on(p, e),
    onMouseMove: (e: React.MouseEvent) => on(p, e),
    onMouseLeave: () => on(null),
    onClick: (e: React.MouseEvent) => onToggle(p, e),
    style: { cursor: "pointer" as const },
  };
  const shape = eff === "UPSIDE"
    ? <polygon points={starPoints(cx, cy, r + 2)} {...paint} {...h} />
    : <circle cx={cx} cy={cy} r={r} {...paint} {...h} />;
  // planned well inside the PDP standoff: red dashed ring (frac-hit warning)
  const nearPdp = p.category !== "pdp" && p.pdp_gap_ft != null && p.pdp_gap_ft < PDP_STANDOFF_FT;
  // adopted BOX stick the BOX flow-unit screen flags: amber ring (flag only)
  const flowFlagged = p.category === "box" && !!p.flow_flag;
  return (
    <g>
      <circle cx={cx} cy={cy} r={r + 4} fill="transparent" {...h} />
      {flowFlagged && (
        <circle cx={cx} cy={cy} r={r + 2.5} fill="none" stroke={FLOW_COLOR} strokeWidth={1.6} pointerEvents="none" />
      )}
      {nearPdp && (
        <circle cx={cx} cy={cy} r={r + 4} fill="none" stroke="#dc2626"
          strokeWidth={1.2} strokeDasharray="2 1.5" pointerEvents="none" />
      )}
      {shape}
    </g>
  );
}

function Tooltip({ p, x, y, handoff }: { p: Pt; x: number; y: number; handoff?: string }) {
  const flipX = x > window.innerWidth - 500;
  const flipY = y > window.innerHeight - 320;
  const style: React.CSSProperties = {
    ...(flipX ? { right: window.innerWidth - x + 14 } : { left: x + 14 }),
    ...(flipY ? { bottom: window.innerHeight - y + 14 } : { top: y + 14 }),
  };
  const row = (k: string, v: string) => (
    <tr><td style={{ color: "#9ca3af", paddingRight: 14 }}>{k}</td><td>{v}</td></tr>
  );
  return (
    <div className="gb-tip" style={style}>
      <div style={{ fontWeight: 600, marginBottom: 5, fontSize: 24 }}>{p.novi_wellname ?? p.well_name}</div>
      <table style={{ fontSize: 22, borderCollapse: "collapse" }}>
        <tbody>
          {row("Category", p.category.toUpperCase())}
          {p.context && p.category !== "pdp" ? row("Role", "offset context") : null}
          {row("Bench", p.formation)}
          {p.recon_status ? row("Status", p.recon_status.replace(/_/g, " ")) : null}
          {row("TVD", `${Math.round(p.tvd_ft).toLocaleString()} ft`)}
          {row("Offset", `${Math.round(p.offset_ft).toLocaleString()} ft`)}
          {p.category !== "pdp" && p.pdp_count_3mi != null
            ? row("PDP support", `${p.pdp_count_3mi} offsets @3mi`) : null}
          {(p.category === "pud" || p.category === "res") && p.inflation_ratio != null
            ? row("EUR/ft vs offsets", `${p.inflation_ratio.toFixed(2)}×`) : null}
          {handoff ? row("Handoff", handoff) : null}
          {p.category !== "pdp" && p.pdp_gap_ft != null
            ? row("Nearest PDP", `${Math.round(p.pdp_gap_ft).toLocaleString()} ft 3-D · ${p.pdp_gap_well ?? "?"}`
              + (p.pdp_gap_ft < PDP_STANDOFF_FT ? " ⚠ frac-hit risk" : "")) : null}
          {p.category === "box" && p.flow_flag
            ? row("Flow-unit screen", flowText(p.flow_flag, p.flow_over_laterals, p.flow_alt)) : null}
        </tbody>
      </table>
    </div>
  );
}

export function GunBarrel() {
  const inventory = useStore((s) => s.inventory);
  const result = useStore((s) => s.result);
  const benchSource = useStore((s) => s.benchSource);
  const cats = useStore((s) => s.cats);
  const culledWells = useStore((s) => s.culledWells);
  const toggleCull = useStore((s) => s.toggleCull);
  const categoryOverrides = useStore((s) => s.categoryOverrides);
  const toggleCategoryOverride = useStore((s) => s.toggleCategoryOverride);
  const gbFlip = useStore((s) => s.gbFlip);
  const toggleGbFlip = useStore((s) => s.toggleGbFlip);
  const supportColor = useStore((s) => s.supportColor);
  const depthWindow = useStore((s) => s.parcel?.depthWindow);
  const culledSet = useMemo(() => new Set(culledWells), [culledWells]);

  // One composed working set (store.composeGunbarrel): box-sourced benches from
  // the inventory + generate-sourced benches from the result + PDP reference.
  // The legend is ALWAYS rebuilt from the shared formation_blueox palette so
  // swatches match the markers (the backend's palette is ignored here).
  const gb = useMemo<GunbarrelData | null>(() => {
    const raw = composeGunbarrel({ inventory, result, benchSource, cats, culledWells });
    if (!raw) return null;
    const { points, links } = raw;
    const forms = [...new Set(points.map((p) => p.formation))]
      .sort((a, b) =>
        points.find((p) => p.formation === a)!.tvd_ft - points.find((p) => p.formation === b)!.tvd_ft)
      .map((formation) => ({ formation, color: colorForBlueox(formation) }));
    return { formations: forms, points, links, azimuth_deg: raw.azimuth_deg ?? null };
  }, [inventory, result, benchSource, cats, culledWells]);

  // count of PDP wells hidden from the chart (both modes source PDP from inventory)
  const hiddenPdp = useMemo(() => new Set(
    (inventory?.gunbarrel?.points ?? [])
      .filter((p) => p.category === "pdp" && culledSet.has(p.well_name))
      .map((p) => p.well_name)).size, [inventory, culledSet]);

  const [pos, setPos] = useState(() => ({
    x: Math.max(20, window.innerWidth - 460), y: Math.max(60, window.innerHeight - 320),
  }));
  const [dragging, setDragging] = useState(false);
  const off = useRef({ dx: 0, dy: 0 });
  const [bodyRef, size] = useElementSize();
  const [hover, setHover] = useState<{ p: Pt; x: number; y: number } | null>(null);
  const onHover = useCallback((p: Pt | null, e?: React.MouseEvent) =>
    setHover(p && e ? { p, x: e.clientX, y: e.clientY } : null), []);

  useEffect(() => {
    if (!dragging) return;
    const onMove = (e: MouseEvent) => setPos({ x: e.clientX - off.current.dx, y: e.clientY - off.current.dy });
    const onUp = () => setDragging(false);
    window.addEventListener("mousemove", onMove);
    window.addEventListener("mouseup", onUp);
    return () => { window.removeEventListener("mousemove", onMove); window.removeEventListener("mouseup", onUp); };
  }, [dragging]);

  if (!gb || gb.points.length === 0) return null;

  const onHeadDown = (e: React.MouseEvent) => {
    off.current = { dx: e.clientX - pos.x, dy: e.clientY - pos.y };
    setDragging(true);
    e.preventDefault();
  };

  const W = size.width, H = size.height;
  // Orientation: persisted offsets already follow the suite-wide sign rule v2
  // (placement.cross_axis) — a ~N-S DSU reads W → E left-to-right, a ~E-W DSU
  // reads S → N — so the chart plots them as stored. The ⇋ toggle mirrors.
  const az = gb.azimuth_deg;
  const effFlip = gbFlip;
  // flip mirrors the x-axis (scale on the signed values so min/max track the flip)
  const sgn = effFlip ? -1 : 1;
  const xs = gb.points.map((p) => sgn * p.offset_ft), ys = gb.points.map((p) => p.tvd_ft);
  const minX = Math.min(...xs), maxX = Math.max(...xs);
  const minY = Math.min(...ys), maxY = Math.max(...ys);
  const spanX = maxX - minX || 1, spanY = maxY - minY || 1;
  const sx = (x: number) => M.l + (((sgn * x - minX) / spanX) * 0.9 + 0.05) * (W - M.l - M.r);
  const sy = (y: number) => M.t + (((y - minY) / spanY) * 0.9 + 0.05) * (H - M.t - M.b);

  // Deal depth window (parcel.depthWindow): grey out TVD outside [min, max] as a
  // visual cue only — the window stays a SOFT flag, wells there are still
  // plannable. Bands clamp to the plot area (y is fit to the points).
  const yTop = M.t, yBot = H - M.b;
  const clampY = (v: number) => Math.min(yBot, Math.max(yTop, v));
  const fmtFt = (v: number) => `${Math.round(v).toLocaleString()} ft`;
  const depthBands: { y0: number; y1: number; edge: number; label: string }[] = [];
  if (depthWindow?.minFt != null) {
    const e = clampY(sy(depthWindow.minFt));
    if (e > yTop) depthBands.push({ y0: yTop, y1: e, edge: e, label: `min ${fmtFt(depthWindow.minFt)}` });
  }
  if (depthWindow?.maxFt != null) {
    const e = clampY(sy(depthWindow.maxFt));
    if (e < yBot) depthBands.push({ y0: e, y1: yBot, edge: e, label: `max ${fmtFt(depthWindow.maxFt)}` });
  }

  // compass direction of each axis end; the flip swaps them.
  const WINDS = ["N", "NE", "E", "SE", "S", "SW", "W", "NW"];
  const plusBrg = az != null ? plusOffsetBearingDeg(az) : null;
  const plusDir = plusBrg != null ? WINDS[Math.round(plusBrg / 45) % 8] : null;
  const minusDir = plusBrg != null ? WINDS[(Math.round(plusBrg / 45) + 4) % 8] : null;
  const rightLabel = effFlip ? minusDir : plusDir;
  const leftLabel = effFlip ? plusDir : minusDir;

  // header counts reflect the PLAN (culled wells are already gone; PDP carry
  // context=true so they're reference, shown separately)
  const keptPts = gb.points.filter((p) => !p.context);
  const keptLinks = gb.links;
  const pdpCount = new Set(
    gb.points.filter((p) => p.category === "pdp").map((p) => p.well_name)).size;
  const hasFaded = gb.points.some((p) => p.context && p.category !== "pdp");

  // color = bench (default) or offset-PDP support (shared "Color by PDP support"
  // toggle). pdp are producing reference wells (not scored) -> stay bench-colored.
  const colorOf = (p: Pt) =>
    supportColor && (p.category === "box" || p.category === "generated")
      ? colorForSupport(p.pdp_count_3mi)
      : colorForBlueox(p.formation);

  // Workbook-handoff category: auto from the server (pdp_count_3mi >= 3 ->
  // PUD), user override on top. Shift-click toggles PUD/UPSIDE on a planned
  // well; existing producers are PDP, fixed.
  const autoOf = (p: Pt): "PUD" | "UPSIDE" =>
    p.handoff_category === "PUD" ? "PUD" : "UPSIDE";
  const effOf = (p: Pt): "PDP" | "PUD" | "UPSIDE" =>
    p.category === "pdp" ? "PDP" : (categoryOverrides[p.well_name] ?? autoOf(p));
  const handoffLabel = (p: Pt): string | undefined => {
    if (p.context) return undefined;
    if (p.category === "pdp") return "PDP (existing producer)";
    const o = categoryOverrides[p.well_name];
    return o ? `${o} (override — ⇧-click to toggle)` : `${autoOf(p)} (auto — ⇧-click to toggle)`;
  };
  const onMarker = (pt: Pt, e: React.MouseEvent) => {
    if (e.shiftKey && pt.category !== "pdp" && !pt.context) {
      toggleCategoryOverride(pt.well_name, autoOf(pt));
    } else {
      toggleCull(pt.well_name);
    }
  };
  const nOverrides = Object.keys(categoryOverrides).length;

  return (
    <div className="floatwin gb-win" style={{ left: pos.x, top: pos.y }}>
      <div className="win-head" onMouseDown={onHeadDown}>
        <span className="win-title">⠿ Gun-barrel — offset vs TVD</span>
        <span style={{ fontSize: 11, color: "#71717a" }}>
          {keptPts.length - keptLinks.length} wells / {keptPts.length} legs
          {pdpCount > 0 && <span style={{ color: "#a1a1aa" }}> · {pdpCount} PDP</span>}
          {culledSet.size > 0 && <span style={{ color: "#a1a1aa" }}> · {culledSet.size} culled</span>}
          {nOverrides > 0 && <span style={{ color: "#a1a1aa" }}> · {nOverrides} recat</span>}
        </span>
        <button
          title="flip orientation (mirror the x-axis)"
          onMouseDown={(e) => e.stopPropagation()}
          onClick={toggleGbFlip}
          style={{ marginLeft: "auto", border: "1px solid var(--line, #e5e7eb)", borderRadius: 4,
            background: gbFlip ? "#eef2ff" : "#fff", cursor: "pointer", fontSize: 12,
            lineHeight: "16px", padding: "0 6px" }}
        >
          ⇋
        </button>
      </div>
      <div className="win-body" ref={bodyRef}>
        <svg width={W} height={H} style={{ display: "block" }}>
          {depthBands.map((b) => (
            <g key={b.label} pointerEvents="none">
              <rect x={M.l} y={b.y0} width={W - M.l - M.r} height={b.y1 - b.y0} fill="#9ca3af" opacity={0.28} />
              {b.edge > yTop && b.edge < yBot && (
                <>
                  <line x1={M.l} y1={b.edge} x2={W - M.r} y2={b.edge} stroke="#6b7280" strokeDasharray="4 3" />
                  <text x={W - M.r - 4} y={b.label.startsWith("max") ? b.edge + 10 : b.edge - 3}
                    textAnchor="end" fontSize={9} fill="#4b5563">{b.label}</text>
                </>
              )}
            </g>
          ))}
          <line x1={M.l} y1={H - M.b} x2={W - M.r} y2={H - M.b} stroke="#e5e7eb" />
          <line x1={M.l} y1={M.t} x2={M.l} y2={H - M.b} stroke="#e5e7eb" />
          {minX <= 0 && maxX >= 0 && (
            <line x1={sx(0)} y1={M.t} x2={sx(0)} y2={H - M.b} stroke="#eee" strokeDasharray="2 2" />
          )}
          {gb.links.map((l, i) => (
            <line key={`l${i}`} x1={sx(l.offset_a_ft)} y1={sy(l.tvd_ft)} x2={sx(l.offset_b_ft)} y2={sy(l.tvd_ft)}
              stroke={colorForBlueox(l.formation)} strokeWidth={1} opacity={0.5} />
          ))}
          {gb.points.map((p, i) => (
            <Marker key={`p${i}`} p={p} eff={effOf(p)} cx={sx(p.offset_ft)} cy={sy(p.tvd_ft)}
              color={colorOf(p)}
              on={onHover} onToggle={onMarker} />
          ))}
          <text x={M.l - 5} y={M.t + 6} textAnchor="end" fontSize={9} fill="#71717a">{minY.toFixed(0)}</text>
          <text x={M.l - 5} y={H - M.b} textAnchor="end" fontSize={9} fill="#71717a">{maxY.toFixed(0)}</text>
          <text x={W / 2} y={H - 6} textAnchor="middle" fontSize={9} fill="#52525b">offset (ft)</text>
          {leftLabel && (
            <text x={M.l + 4} y={H - 6} textAnchor="start" fontSize={9} fill="#52525b">← {leftLabel}</text>
          )}
          {rightLabel && (
            <text x={W - M.r - 4} y={H - 6} textAnchor="end" fontSize={9} fill="#52525b">{rightLabel} →</text>
          )}
        </svg>
      </div>
      <div className="gb-foot">
        <span>● PDP</span><span>○ PUD</span><span>✶ UPSIDE</span>
        <span>· color = {supportColor ? "PDP support (offsets @3mi)" : "bench"}</span>
        <span style={{ color: "#a1a1aa" }}>· click = cull · ⇧-click = PUD/UPSIDE</span>
        {gb.points.some((p) => p.category !== "pdp" && p.pdp_gap_ft != null && p.pdp_gap_ft < PDP_STANDOFF_FT) && (
          <span style={{ color: "#dc2626" }}>· red ring = within {PDP_STANDOFF_FT} ft (3-D) of a PDP</span>
        )}
        {gb.points.some((p) => p.category === "box" && p.flow_flag) && (
          <span style={{ color: FLOW_COLOR }} title={FLOW_HINT}>· amber ring = BOX flow-unit screen flag</span>
        )}
        {depthBands.length > 0 && (
          <span style={{ color: "#6b7280" }}>· grey = outside depth window
            {depthWindow?.fromDeclared ? " (declared, not yet correlated)" : ""}</span>
        )}
        {hasFaded && <span style={{ color: "#a1a1aa" }}>· faded = offset context</span>}
        {hiddenPdp > 0 && (
          <span style={{ color: "#a1a1aa" }}>· {hiddenPdp} PDP hidden — click its stick on the map to restore</span>
        )}
        {supportColor
          ? SUPPORT_LEGEND.map((s) => (
              <span key={s.label}><i className="swatch" style={{ background: s.color }} />{s.label}</span>
            ))
          : gb.formations.map((f) => (
              <span key={f.formation}><i className="swatch" style={{ background: f.color }} />{f.formation}</span>
            ))}
      </div>
      {hover && <Tooltip p={hover.p} x={hover.x} y={hover.y} handoff={handoffLabel(hover.p)} />}
    </div>
  );
}

function useElementSize() {
  const [size, setSize] = useState({ width: 400, height: 220 });
  const roRef = useRef<ResizeObserver | null>(null);
  const ref = useCallback((node: HTMLDivElement | null) => {
    roRef.current?.disconnect();
    if (!node) return;
    const ro = new ResizeObserver((e) => {
      const cr = e[0].contentRect;
      setSize({ width: cr.width, height: cr.height });
    });
    ro.observe(node);
    roRef.current = ro;
  }, []);
  return [ref, size] as const;
}
