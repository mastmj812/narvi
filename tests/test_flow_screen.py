"""DB-free tests for the BOX flow-unit screen annotation (warehouse.apply_flow_screen).

The warehouse stores a screen on the record BOX stick sets (engineering_db
box.stick_screen_record): whole bench rows flagged where a 300 ft TVD window of a
DSU plans 2 or more laterals above the most drilled in those benches within 5 mi.
narvi SHOWS it on adopted BOX sticks. It is a flag only: nothing is filtered, moved
or re-categorised, and a flagged stick stays adoptable.
"""

import os
import sys
from contextlib import contextmanager
from dataclasses import asdict

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from narvi.persist import _well_from_detail
from narvi.records import InventoryWell, Leg
from narvi.viz import gunbarrel_data
from narvi.warehouse import apply_flow_screen, bench_summary, flow_note


def _well(name, formation, stick_id=None, category="box", context=False, set_id=24):
    leg = Leg(heel_xy=(0.0, 0.0), toe_xy=(3000.0, 0.0), heel_lonlat=(-103.42, 32.0),
              toe_lonlat=(-103.42, 32.03), length_ft=9842.5, gunbarrel_x_ft=0.0)
    return InventoryWell(
        scenario_id="s", deal_id="d", well_name=name, well_type="single",
        formation=formation, target_tvd_ft=12650.0, lateral_azimuth_deg=0.0,
        legs=[leg], turn=None, completed_lateral_ft=9842.5, drilled_lateral_ft=9842.5,
        nearest_neighbor_spacing_ft=805.0, setback_ft=330.0, category=category,
        context=context, stick_id=stick_id, box_set_id=set_id if category == "box" else None)


class _Cursor:
    def __init__(self, rows, exists=True):
        self.rows, self.exists, self.calls, self._last = rows, exists, [], ""

    def execute(self, sql, params=None):
        self._last = sql
        self.calls.append((sql, params))

    def fetchone(self):
        return (self.exists,)

    def fetchall(self):
        ids = set(self.calls[-1][1]["ids"])
        return [r for r in self.rows if r[0] in ids]


class _Conn:
    def __init__(self, rows, exists=True):
        self.cur = _Cursor(rows, exists)

    @contextmanager
    def cursor(self):
        yield self.cur


def _unit():
    return ([_well(f"11341-WCXY-0{i}", "WCXY", 100 + i) for i in range(1, 4)]
            + [_well(f"11341-WCA_1-0{i}", "WCA_1", 200 + i) for i in range(1, 3)]
            + [_well("pdp-1", "WCA_1", None, category="pdp"), _well("gen-1", "BS3_S", None, category="generated"),
               _well("ctx", "WCXY", 999, context=True)])


ROWS = [(101, "reviewer", 3.74, "BS3_S"), (102, "reviewer", 3.74, "BS3_S"), (103, "reviewer", 3.74, "BS3_S"), (999, "row", 9.0, None)]


def test_flags_only_adopted_box_sticks_and_changes_nothing_else():
    wells = _unit()
    before = [(w.well_name, w.category, w.formation, w.handoff_category) for w in wells]
    conn = _Conn(ROWS)
    notes = apply_flow_screen(conn, wells)
    assert [(w.well_name, w.category, w.formation, w.handoff_category) for w in wells] == before   # nothing filtered or re-classed
    by = {w.well_name: w for w in wells}
    assert [by[f"11341-WCXY-0{i}"].flow_flag for i in (1, 2, 3)] == ["reviewer"] * 3
    assert by["11341-WCXY-01"].flow_over_laterals == 3.7 and by["11341-WCXY-01"].flow_alt == "BS3_S"
    assert all(by[n].flow_flag is None for n in ("11341-WCA_1-01", "pdp-1", "gen-1", "ctx"))    # the context stick is never asked about
    sql, params = conn.cur.calls[-1]
    assert "box.stick_screen_record" in sql and params == {"sets": [24], "ids": [101, 102, 103, 201, 202]}
    assert notes == ["BOX flow-unit screen: WCXY 3 of 3 adopted BOX stick(s) flagged, window 3.7 laterals over the most drilled "
                     "nearby; WCXY or BS3_S: reviewer's choice from local offsets"]


def test_a_stale_annotation_is_cleared_and_a_missing_screen_flags_nothing():
    wells = _unit()
    wells[0].flow_flag, wells[0].flow_over_laterals = "row", 5.0       # as reloaded from an older save
    assert apply_flow_screen(_Conn([]), wells) == [] and wells[0].flow_flag is None and wells[0].flow_over_laterals is None
    wells[0].flow_flag = "row"
    conn = _Conn(ROWS, exists=False)                                    # a warehouse without sql/81
    assert apply_flow_screen(conn, wells) == [] and wells[0].flow_flag is None
    assert len(conn.cur.calls) == 1                                     # the screen itself is never queried
    assert apply_flow_screen(_Conn(ROWS), [_well("pdp-1", "WCA_1", None, category="pdp")]) == []


def test_bench_menu_counts_the_flagged_sticks_and_the_note_says_so():
    wells = [w for w in _unit() if not w.context]
    apply_flow_screen(_Conn(ROWS), wells)
    b = {x.formation: x for x in bench_summary(wells)}
    assert (b["WCXY"].n_box, b["WCXY"].n_flow) == (3, 3) and "3/3 flow-flagged" in b["WCXY"].note
    assert (b["WCA_1"].n_box, b["WCA_1"].n_flow) == (2, 0) and "flow-flagged" not in b["WCA_1"].note


def test_the_annotation_survives_a_save_and_shows_in_the_gunbarrel():
    w = _unit()[0]
    apply_flow_screen(_Conn(ROWS), [w])
    back = _well_from_detail(asdict(w))
    assert (back.flow_flag, back.flow_over_laterals, back.flow_alt) == ("reviewer", 3.7, "BS3_S")
    old = asdict(w)
    for k in ("flow_flag", "flow_over_laterals", "flow_alt"):
        old.pop(k)
    assert _well_from_detail(old).flow_flag is None                     # a save from before the screen reloads clean
    pt = gunbarrel_data([w])["points"][0]
    assert (pt["flow_flag"], pt["flow_over_laterals"], pt["flow_alt"]) == ("reviewer", 3.7, "BS3_S")


def test_note_wording():
    assert flow_note("JM", 3, 5, "row", 2.2, None) == "BOX flow-unit screen: JM 3 of 5 adopted BOX stick(s) flagged, window 2.2 laterals over the most drilled nearby"
    assert flow_note("WCB_2", 4, 4, "either", 2.7, "WCB_1").endswith("; either/or with WCB_1")
