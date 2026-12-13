import unittest

import cadquery as cq
import numpy as np

import split_assembly as ab


class Classification(unittest.TestCase):
    def test_half_turn_neutral_length_without_virtual_vertex(self):
        from unfold_reference import bend_parameters
        half = bend_parameters(np.pi, 40, 2, .4, "STEP")
        self.assertIsNone(half["deductionMm"])
        self.assertAlmostEqual(half["allowanceMm"], np.pi*40.8, places=4)
        self.assertAlmostEqual(bend_parameters(np.pi/2, 2, 2, .4, "STEP")["deductionMm"],
                               8 - np.pi*1.4, places=4)

    def test_dense_drilled_member_and_short_hex_bushing(self):
        tube = cq.Solid.makeBox(500, 40, 40).cut(cq.Solid.makeBox(500, 36, 36, (0, 2, 2)))
        drills = [cq.Solid.makeCylinder(.5, 4, (x, y, -1)) for x in range(120, 300, 5)
                  for y in (10, 15, 20, 25, 30)]
        drilled = tube.cut(*drills)
        result = self.classify(drilled.wrapped, "RHS")
        self.assertEqual(result["subtype"], "closed_profile")
        self.assertEqual(result["holeCount"], len(drills))
        hexagon = cq.Workplane("XY").polygon(6, 14).extrude(6).faces(">Z").workplane().hole(7).val()
        self.assertEqual(self.classify(hexagon.wrapped)["subtype"], "hex_sleeve")

    def test_angle_inference_needs_peer_and_same_cross_section(self):
        def member(name, w):
            shape = cq.Solid.makeBox(450,w,50).cut(cq.Solid.makeBox(450,w,50,(0,5,5)))
            dims, reset = ab.compute_obb_and_reset_pose(shape.wrapped)
            sig = ab.compute_signature(reset, True, dims)
            return dict(name=name, sig=sig, shape=reset, cls=ab.classify_part(name, sig, reset))
        beam, other = member("横梁", 60), member("支座", 70)
        ab._match_angle_members([beam, other])
        self.assertEqual(beam["cls"]["category"], "sheet_metal")
        ab._match_angle_members([member("角钢", 60), beam, other])
        self.assertEqual(beam["cls"]["subtype"], "angle_stock")
        self.assertEqual(other["cls"]["category"], "sheet_metal")

    def test_opening_provenance_follows_wire_edges_not_area(self):
        from shapely.geometry import Polygon, box
        from unfold_reference import trace_openings, InvalidLayout, Skin, Panel
        source = box(1, 1, 1.01, 1.01)
        span = box(2, 2, 3, 3)
        gap = box(5, 5, 8, 8)
        drawing = Polygon(box(0, 0, 10, 10).exterior, [h.exterior for h in (source, span, gap)])
        a = Skin(7, box(1, 2, 2, 3), None)
        b = Skin(9, box(2, 1, 4, 4).difference(span), None)
        placements = {i: (skin, np.eye(2), np.zeros(2)) for i, skin in enumerate((a, b))}
        panels = [Panel((a,), "A"), Panel((b,), "B", {"angleDeg": 90})]
        result = trace_openings(drawing, [source], panels, placements, [gap.exterior])
        self.assertEqual([r["kind"] for r in result], ["source", "across_bend", "trial_join"])
        self.assertEqual(trace_openings(drawing, [source], panels, placements, [])[-1]["kind"], "unresolved")
        with self.assertRaises(InvalidLayout):
            trace_openings(drawing, [box(7, 1, 8, 2)], panels, placements, [])

    def classify(self, solid, name="Body"):
        dims, shape = ab.compute_obb_and_reset_pose(solid)
        return ab.classify_part(name, ab.compute_signature(shape, True, dims), shape)

    def test_translated_spline_plate_preserves_through_holes(self):
        from OCP.BRepBuilderAPI import BRepBuilderAPI_NurbsConvert
        plate = cq.Solid.makeBox(133,70,5).cut(cq.Solid.makeCylinder(4,5,(45,21,0)))
        placed = plate.rotate((0,0,0),(1,2,3),47).translate((830,620,441))
        spline = BRepBuilderAPI_NurbsConvert(placed.wrapped, True).Shape()
        info = self.classify(spline)
        self.assertTrue(info["prismatic_plate"])
        self.assertEqual(info["thicknessMm"], 5)
        self.assertEqual(info["holeCount"], 1)

    def test_profile_with_cross_drill_retains_actual_span(self):
        tube = cq.Solid.makeBox(400,40,30).cut(cq.Solid.makeBox(400,36,26,(0,2,2)))
        drilled = tube.cut(cq.Solid.makeCylinder(4,8,(200,20,-3)))
        result = self.classify(drilled.wrapped)
        self.assertEqual(result["subtype"], "closed_profile")
        self.assertEqual(result["sectionLengthMm"], 400)
        self.assertEqual(result["thicknessMm"], 2)
        self.assertEqual(result["holeCount"], 1)
        slotted = drilled.cut(cq.Solid.makeBox(20,5,6,(100,15,-2)))
        self.assertEqual(self.classify(slotted.wrapped)["holeCount"],2)
        self.assertEqual(self.classify(cq.Solid.makeBox(180,80,8).wrapped,"角钢架_6")["category"],"sheet_metal")

    def test_escaped_labels_and_device_brackets(self):
        self.assertEqual(ab._decode_step_label("A_X2_94F094fe_X0_座"),"A铰链座")
        for bad in ("_X2_0001_X0_", "_X2_11111_X0_", "_X2_d800_X0_"):
            self.assertEqual(ab._decode_step_label(bad), bad)
        for name in ("触摸屏安装板", "显示器支架", "铰链主体", "铰链固定板"):
            self.assertIsNone(ab._named_mechanical_subtype(name))
        self.assertEqual(ab._named_mechanical_subtype("21寸显示屏"),"electrical_device")

    def test_long_bent_strip_is_not_a_thick_flat_plate(self):
        # A constant-width extrusion along the bend line has two different
        # possible stock directions. The two skins determine the true gauge.
        s = (cq.Workplane("XY").moveTo(0,0).lineTo(180,0).radiusArc((190,10),-10)
             .lineTo(190,170).lineTo(188,170).lineTo(188,10).radiusArc((180,2),8)
             .lineTo(0,2).close().extrude(50).val())
        info = self.classify(s.wrapped)
        self.assertEqual((info["thicknessMm"],info["bendCount"]), (2,1))

    def test_surface_rejection_still_accepts_same_shape(self):
        cube = cq.Solid.makeBox(12,12,12)
        self.assertFalse(ab._outside_vertices(cube.wrapped, cube.copy().wrapped))
        self.assertTrue(ab._outside_vertices(cube.wrapped, cube.translate((.1,0,0)).wrapped))

    def test_bom_key_uses_standard_and_grade(self):
        shape = cq.Solid.makeCylinder(4,12).wrapped
        bodies = [ab.AssemblyBody(name,shape,True) for name in
                  ("DIN 912 M8x12","ISO 4762 M8x12","DIN 912 M8x12","SUS304L","SUS304","AL6061-T6","AL6061-T4")]
        self.assertEqual([g["quantity"] for g in ab.group_instances(bodies)], [2,1,1,1,1,1])

    def test_machine_accessory_does_not_override_support_geometry(self):
        for name in ("Screw mounting plate", "Bearing bracket", "螺丝安装板","主轴座","油封压板"):
            self.assertFalse(ab._is_fastener_name(name))
            self.assertIsNone(ab._named_mechanical_subtype(name))
        self.assertTrue(ab._is_fastener_name("ISO 4762 M8x12"))
        self.assertTrue(ab._is_fastener_name("CLS-M3-2"))

    def test_material_evidence_and_quantity_precision(self):
        def weight(name):
            return ab.infer_material_and_weight(name, 1,0,None,10000)
        self.assertEqual(weight("Part_304")["materialHint"], "材质未标注")
        self.assertEqual(weight("面板 304×180×2")["materialHint"], "材质未标注")
        self.assertEqual(weight("Q235B SUS304")["materialHint"], "材质标识冲突")
        self.assertEqual(weight("AL6061-T6")["materialHint"], "铝合金")
        self.assertAlmostEqual(weight("SUS304L")["totalWeightKg"], .0793)

    def test_tangent_retrace_is_trimmed_but_not_a_real_notch(self):
        def contour(height):
            pts = np.array([(0,0),(.4,0),(.2,height),(.2,3),(0,3)],dtype=float)
            return [{"kind":"line","p0":p,"p1":q} for p,q in zip(pts,np.roll(pts,-1,axis=0))]
        for offset in range(5):
            original = contour(0)
            changed = ab._clean_bend_boundary(original[offset:]+original[:offset])
            self.assertEqual(len(changed),4)
            self.assertEqual(ab._cut_loop_count(changed),1)
            self.assertEqual(len(original),5)
        self.assertEqual(len(ab._clean_bend_boundary(contour(.001))),5)


if __name__ == "__main__":
    unittest.main()
