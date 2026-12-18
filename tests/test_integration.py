# SPDX-FileCopyrightText: 2026 stick2layout contributors
# SPDX-License-Identifier: GPL-3.0-only

"""Regression cases for schematic, solver and independent GDS checks."""
import copy
import json
from pathlib import Path
import tempfile
import unittest

from stick2layout.runtime import prepare
prepare()

import klayout.db as db

from stick2layout.design import DesignError, check, parse_schematic
from stick2layout.engine import solve
from stick2layout.examples import NAMES, example
from stick2layout.solver import Options
from stick2layout.verify import verify_gds


class AppFlow(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.nand_project,cls.nand_cdl=example("NAND2")
        cls.nand=solve(cls.nand_project,cls.nand_cdl,options=Options(optimize=True,timeout=90))

    def test_examples_are_real_drawings(self):
        for name in NAMES:
            with self.subTest(name=name):
                project,source=example(name)
                drawing,spec,_=check(project,source)
                self.assertEqual(len(drawing.circuit.devices),len(spec.devices))
                if name != "NAND2":
                    built=solve(project,source,options=Options(timeout=18))
                    self.assertTrue(built.report["verified"],built.report)

    def test_only_mos_models(self):
        _,source=example("INV")
        with self.assertRaisesRegex(DesignError,"only flat, four-terminal"):
            parse_schematic(source.replace(".ENDS","R1 A Y 10k\n.ENDS"))
        with self.assertRaisesRegex(DesignError,"model .* unsupported"):
            parse_schematic(source.replace("pmos_vtg","nmos_vtl"))

    def test_unconnected_via_and_shorted_ports_are_rejected(self):
        removed=copy.deepcopy(self.nand_project)
        removed["cuts"]=[c for c in removed["cuts"] if c["kind"]!="via1"]
        with self.assertRaises(DesignError) as err:
            check(removed,self.nand_cdl)
        self.assertIn(err.exception.code,{"open","connectivity"})
        short=copy.deepcopy(self.nand_project)
        short["sticks"].append({"id":"s_test","layer":"metal1","a":[4,4],"b":[8,4]})
        with self.assertRaisesRegex(DesignError,"shorted"):
            check(short,self.nand_cdl)

    def test_nand2_reaches_reference_area_and_exports(self):
        result=self.nand
        r=result.report
        self.assertTrue(r["verified"],r)
        self.assertEqual(r["status"],"OPTIMAL")
        self.assertEqual(r["area_um2"],0.3796)  # 730 x 520 nm; wells abut, 50 nm endcaps
        self.assertEqual(r["area_um2"],r["lower_bound_um2"])
        self.assertEqual(r["verification"]["well_gap_nm"],0)
        polish=r["polish"]  # the wire tidy-up ran on the fixed area and did not lengthen anything
        self.assertTrue(polish["attempts"],polish)
        self.assertLessEqual(polish["wire_after_nm"],polish["wire_before_nm"])
        self.assertEqual([(d["kind"],d["w_nm"],d["l_nm"]) for d in
                          sorted(r["verification"]["extracted"]["devices"],key=lambda d:d["kind"])],
                         [("nmos",90,50)]*2+[("pmos",145,50)]*2)
        with tempfile.TemporaryDirectory() as work:
            folder=Path(work)
            gds,il=folder/"test.gds",folder/"test.il"
            result.export(skill=il,gds=gds,library="course_cells",view="generated")
            text=il.read_text()
            self.assertIn("procedure(s2lCreate_NAND2",text)
            self.assertEqual(text.count("dbCreatePin("),5)
            self.assertIn("(libName \"course_cells\")",text)
            self.assertTrue(verify_gds(gds,parse_schematic(self.nand_cdl))["passed"])

    def test_schematic_dimensions_drive_geometry(self):
        project,source=example("INV")
        updated=source.replace("145n","155n").replace("90n","100n").replace("50n","55n")
        result=solve(project,updated,options=Options(timeout=18))
        self.assertTrue(result.report["verified"],result.report)
        devices=result.report["verification"]["extracted"]["devices"]
        self.assertEqual({(d["w_nm"],d["l_nm"]) for d in devices},{(155,55),(100,55)})

    def test_mixed_widths_in_a_row(self):
        """Devices on one diffusion row may differ in W: the active steps between gates."""
        mixed=(self.nand_cdl.replace("Mn2 _X B GND GND nmos_vtg W=90n","Mn2 _X B GND GND nmos_vtg W=180n")
                            .replace("Mp2 VOUT B VDD VDD pmos_vtg W=145n","Mp2 VOUT B VDD VDD pmos_vtg W=290n"))
        self.assertNotEqual(mixed,self.nand_cdl)
        result=solve(self.nand_project,mixed,options=Options(timeout=30))
        self.assertTrue(result.report["verified"],result.report)
        devices=result.report["verification"]["extracted"]["devices"]
        self.assertEqual(sorted((d["kind"],d["w_nm"]) for d in devices),
                         [("nmos",90),("nmos",180),("pmos",145),("pmos",290)])

    def test_gate_drawn_in_pieces(self):
        """Touching or overlapping poly sticks in one column are one gate; a loose stub is not."""
        project=copy.deepcopy(self.nand_project)
        for k,s in enumerate([s for s in project["sticks"] if s["layer"]=="poly"]):
            (x,y0),(_,y1)=sorted([s["a"],s["b"]],key=lambda v:v[1])
            s["a"],s["b"]=[x,y0],[x,(y0+y1)//2+k]  # k=0 touching, k=1 overlapping
            project["sticks"].append({"id":s["id"]+"_top","layer":"poly","a":[x,(y0+y1)//2],"b":[x,y1]})
        drawing,_,_=check(project,self.nand_cdl)
        self.assertEqual([len(g["parts"]) for g in drawing.gates],[2,2])
        x=drawing.gates[0]["a"][0]
        top=max(y for s in project["sticks"] if s["layer"]=="poly" and s["a"][0]==x for y in (s["a"][1],s["b"][1]))
        project["sticks"].append({"id":"stub","layer":"poly","a":[x,top+2],"b":[x,top+4]})
        with self.assertRaisesRegex(DesignError,"share a column without touching"):
            check(project,self.nand_cdl)

    def test_folded_fingers_check(self):
        """Parallel fingers count as one device; a folded series stack may split its middle node."""
        from stick2layout.design import Circuit, Device, reduce_fingers
        d=lambda n,k,g,s,dr,b,w: Device(n,k,g,s,dr,b,w,50)
        folded=Circuit("NAND",("A","B","GND","VDD","Y"),[
            d("1","nmos","B","GND","x1","GND",180), d("2","nmos","A","x1","Y","GND",180),
            d("3","nmos","A","Y","x2","GND",180), d("4","nmos","B","x2","GND","GND",180),
            d("5","pmos","B","VDD","Y","VDD",290), d("6","pmos","A","Y","VDD","VDD",290),
            d("7","pmos","A","VDD","Y","VDD",290), d("8","pmos","B","Y","VDD","VDD",290)])
        reduced,groups=reduce_fingers(folded)
        self.assertEqual(sorted((x.kind,x.g,float(x.w)) for x in reduced.devices),
                         [("nmos","A",360),("nmos","B",360),("pmos","A",580),("pmos","B",580)])
        self.assertEqual(sorted(len(v) for v in groups.values()),[2,2,2,2])
        # Gate B's fingers on different stacks are not interchangeable when one is miswired.
        broken=Circuit("NAND",folded.pins,[*folded.devices[:3],d("4","nmos","B","x2","Y","GND",180),*folded.devices[4:]])
        self.assertEqual(len(reduce_fingers(broken)[0].devices),6)

    def test_folded_nand_against_netlist(self):
        """A drawing with two fingers per device checks against the unfolded netlist, W split per finger."""
        drawn=json.loads((Path(__file__).parent/"data"/"NAND_folded.stick.json").read_text())
        cdl=self.nand_cdl.replace("W=90n","W=180n").replace("W=145n","W=290n")
        drawing,_,_=check(drawn,cdl)
        self.assertEqual({(v.name,float(v.w),v.fingers) for v in drawing.dimensions.values()},
                         {("Mn1",90,2),("Mn2",90,2),("Mp1",145,2),("Mp2",145,2)})
        with self.assertRaisesRegex(DesignError,"per finger"):
            solve(drawn,self.nand_cdl,options=Options(timeout=5))

    def test_poly_straps_and_diffusion_break(self):
        """Folded NAND (B A A B): B's fingers joined by a strap below the rows, A's by a strap between
        them with its contact on the strap; then the NMOS row split at the middle VOUT section."""
        drawn=json.loads((Path(__file__).parent/"data"/"NAND_folded.stick.json").read_text())
        cdl=self.nand_cdl.replace("W=90n","W=180n").replace("W=145n","W=290n")
        strapped=copy.deepcopy(drawn)
        strapped["sticks"]=[s for s in strapped["sticks"] if s["id"] not in ("s2","s5","s6","s7")]
        strapped["cuts"]=[c for c in strapped["cuts"] if c["id"] not in ("c1","c2","c3")]
        strapped["sticks"]+=[
            {"id":"b1","layer":"poly","a":[4,-3],"b":[4,22]},{"id":"b2","layer":"poly","a":[16,-3],"b":[16,22]},
            {"id":"bs","layer":"poly","a":[4,-3],"b":[16,-3]},{"id":"bm","layer":"metal1","a":[4,8],"b":[5,8]},
            {"id":"as","layer":"poly","a":[8,10],"b":[12,10]},{"id":"am","layer":"metal1","a":[10,10],"b":[11,10]}]
        strapped["cuts"].append({"id":"ac","kind":"contact","at":[10,10]})
        strapped["pins"]=[p for p in strapped["pins"] if p["name"]!="A"]+[{"id":"pa","name":"A","layer":"metal1","at":[11,10]}]
        drawing,_,_=check(strapped,cdl)
        self.assertEqual([(s.region,s.gates) for s in drawing.straps],[("below",(0,3)),("between",(1,2))])
        r=solve(strapped,cdl,options=Options(timeout=40))
        self.assertTrue(r.report["verified"],r.report)
        self.assertEqual(len([m for m in r.geometry.masks if m["layer"]=="poly"]),2)  # one poly piece per input

        broken=copy.deepcopy(drawn)
        broken["sticks"]=[s for s in broken["sticks"] if s["id"]!="s0"]+[
            {"id":"n1","layer":"ndiff","a":[0,0],"b":[9,0]},{"id":"n2","layer":"ndiff","a":[11,0],"b":[20,0]}]
        broken["cuts"]=[c for c in broken["cuts"] if c["id"]!="c9"]+[
            {"id":"y1","kind":"contact","at":[9,0]},{"id":"y2","kind":"contact","at":[11,0]}]
        drawing,_,_=check(broken,cdl)
        self.assertEqual(drawing.breaks,{"ndiff":{2},"pdiff":set()})
        r=solve(broken,cdl,options=Options(timeout=40))
        self.assertTrue(r.report["verified"],r.report)
        self.assertEqual(len([m for m in r.geometry.masks if m["layer"]=="active"]),5)  # 2 NMOS pieces, PMOS, 2 taps
        broken["cuts"]=[c for c in broken["cuts"] if c["id"]!="y2"]  # the right piece's VOUT left open
        with self.assertRaises(DesignError):
            check(broken,cdl)

        for edit,message in [
                (lambda p:p["sticks"].append({"id":"x","layer":"poly","a":[4,-3],"b":[6,-3]}),"two or more gate columns"),
                (lambda p:p["sticks"].append({"id":"x","layer":"poly","a":[4,20],"b":[8,20]}),"not along one"),
                (lambda p:p["sticks"].append({"id":"x","layer":"ndiff","a":[22,1],"b":[24,1]}),"one row"),
                (lambda p:p["sticks"].append({"id":"x","layer":"ndiff","a":[22,0],"b":[24,0]}),"no gate")]:
            with self.subTest(message=message):
                bad=copy.deepcopy(strapped)
                edit(bad)
                with self.assertRaisesRegex(DesignError,message):
                    check(bad,cdl)

    def test_row_cell(self):
        """Row cells: rails centred on the edges, fixed well edge."""
        o=Options(row_cell=True,cell_height_nm=1400,rail_width_nm=170,nwell_y_nm=700,timeout=30)
        r=solve(self.nand_project,self.nand_cdl,options=o)
        self.assertTrue(r.report["verified"],r.report)
        self.assertEqual(r.report["height_nm"],1400)
        self.assertEqual(r.report["nwell_y_nm"],700)
        self.assertEqual(r.report["verification"]["bbox_nm"],[r.report["width_nm"],1570])
        g=r.geometry
        per_nm=(g.bounds[3]-g.bounds[1])/1400
        ys=[y for m in g.masks if m["layer"]=="metal1" for _,y in m["points"]]
        self.assertEqual((min(ys),max(ys)),(g.bounds[1]-85*per_nm,g.bounds[3]+85*per_nm))
        with self.assertRaisesRegex(DesignError,"Metal1"):
            Options(row_cell=True,rail_layer="metal2").validate()

    def test_family_runs_past_its_share_until_a_first_solution(self):
        """With nothing verified yet, a family may overrun its share (up to the total limit)."""
        import threading,time
        from ortools.sat.python import cp_model
        from stick2layout.engine import run_solver
        from stick2layout.solver import Model
        drawing,expected,nets=check(self.nand_project,self.nand_cdl)
        model=Model(drawing,expected,nets,Options(),"metal2","metal1")
        now=time.monotonic()
        _,status=run_solver(model.m,now,now+60,threading.Event())  # share already used up
        self.assertIn(status,(cp_model.FEASIBLE,cp_model.OPTIMAL))

    def test_size_errors_reported_by_check(self):
        with self.assertRaisesRegex(DesignError,"off the 2.5 nm layout grid") as err:
            check(self.nand_project,self.nand_cdl.replace("W=90n","W=91n",1))
        self.assertEqual(err.exception.code,"size")
        self.assertTrue(err.exception.entities)
        with self.assertRaisesRegex(DesignError,"same L"):
            check(self.nand_project,self.nand_cdl.replace("L=50n","L=55n",1))

    def test_infeasible_fixed_height(self):
        r=solve(self.nand_project,self.nand_cdl,options=Options(cell_height_nm=400,timeout=10)).report
        self.assertEqual(r["status"],"INFEASIBLE")
        self.assertFalse(r["verified"])

    def test_gds_removing_vias_fails_independent_extraction(self):
        self.assertTrue(self.nand.gds)
        with tempfile.TemporaryDirectory() as work:
            p=Path(work)/"broken.gds"
            p.write_bytes(self.nand.gds)
            l=db.Layout();l.read(str(p))
            l.top_cell().shapes(l.layer(12,0)).clear()
            l.write(str(p))
            report=verify_gds(p,parse_schematic(self.nand_cdl))
            self.assertFalse(report["passed"])
            self.assertFalse(report["extraction_match"])

    def test_gds_well_spacing_rule_missing_from_port(self):
        self.assertTrue(self.nand.gds)
        with tempfile.TemporaryDirectory() as work:
            p=Path(work)/"well.gds"
            p.write_bytes(self.nand.gds)
            l=db.Layout();l.read(str(p))
            top=l.top_cell()
            shapes=top.shapes(l.layer(3,0))
            b=db.Region(top.begin_shapes_rec(l.layer(3,0))).bbox()
            shapes.clear()
            shapes.insert(db.Box(b.left,b.bottom+200,b.right,b.top))  # 100 nm gap: separate wells need 225
            l.write(str(p))
            report=verify_gds(p,parse_schematic(self.nand_cdl))
            self.assertFalse(report["passed"])
            self.assertIn("WELL.2",[i["rule"] for i in report["issues"]])

    def test_skill_parses(self):
        """Balanced parentheses outside strings and comments: the export must load in Virtuoso."""
        with tempfile.TemporaryDirectory() as work:
            il=Path(work)/"t.il"
            self.nand.export(skill=il)
            depth,in_string,escaped=0,False,False
            for line in il.read_text().splitlines():
                for ch in line:
                    if in_string:
                        if escaped: escaped=False
                        elif ch=="\\": escaped=True
                        elif ch=='"': in_string=False
                    elif ch=='"': in_string=True
                    elif ch==";": break
                    elif ch=="(": depth+=1
                    elif ch==")":
                        depth-=1
                        self.assertGreaterEqual(depth,0,line)
                self.assertFalse(in_string,line)
            self.assertEqual(depth,0)
            text=il.read_text()
            self.assertIn("dbCreatePRBoundary(",text)
            self.assertIn('dbCreateTerm(net "A" "input")',text)
            self.assertIn('dbCreateTerm(net "VOUT" "output")',text)
            self.assertIn('dbCreateTerm(net "VDD" "inputOutput")',text)

    def test_virtuoso_cdl_pininfo(self):
        cdl=("*.SCALE METER\n.PARAM\n.SUBCKT NAND A B GND VDD VOUT\n*.PININFO A:I B:I VOUT:O GND:B VDD:B\n"
             "MM1 VOUT B VDD VDD PMOS_VTG W=145.00n L=50n m=1\nMM0 VOUT A VDD VDD PMOS_VTG W=145.00n L=50n m=1\n"
             "MM2 VOUT A net1 GND NMOS_VTG W=90n L=50n m=1\nMM3 net1 B GND GND NMOS_VTG W=90n L=50n m=1\n.ENDS\n")
        circuit=parse_schematic(cdl)
        self.assertEqual(circuit.directions,{"A":"input","B":"input","VOUT":"output","GND":"inputOutput","VDD":"inputOutput"})
        check(self.nand_project,cdl)

    def test_cli_sibling_schematic_and_default_outputs(self):
        from stick2layout.__main__ import main
        project,source=example("INV")
        with tempfile.TemporaryDirectory() as work:
            folder=Path(work)
            (folder/"INV.stick.json").write_text(json.dumps(project))
            (folder/"INV.cdl").write_text(source)
            self.assertEqual(main(["check",str(folder/"INV.stick.json")]),0)
            self.assertEqual(main(["build",str(folder/"INV.stick.json"),"--timeout","18","--quiet"]),0)
            self.assertEqual({p.name for p in folder.iterdir()}, {"INV.stick.json","INV.cdl","INV.il"})
            self.assertEqual(main(["build",str(folder/"INV.stick.json"),"--all-outputs","--quiet"]),0)
            for ext in (".il",".gds",".report.json",".lyrdb",".extracted.spice"):
                self.assertTrue((folder/("INV"+ext)).stat().st_size>0,ext)


if __name__=="__main__":
    unittest.main()
