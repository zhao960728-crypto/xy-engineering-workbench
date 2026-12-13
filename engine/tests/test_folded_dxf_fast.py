import math
from pathlib import Path
import sys
import unittest

import ezdxf

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from model_folded_dxf import native_section


def drawing(thickness=1.5, extra=""):
    doc = ezdxf.new("R2013")
    doc.units = 4
    msp = doc.modelspace()
    bulge = math.tan(math.pi / 8)
    msp.add_lwpolyline([(0,-.75,0),(50,-.75,bulge),(54,3.25,0),(54,33.25,0),
                        (52.5,33.25,0),(52.5,3.25,-bulge),(50,.75,0),(0,.75,0)],
                       format="xyb",close=True)
    for note in [
        "G1 复核用角板 | 单位 mm",
        f"名义板厚 {thickness} mm | 沿 Y 方向通长 82 mm",
        "折弯内 R 2.5 | 从 A 至 B 转向 +90°（逆时针为正）",
        "各直段切点到切点的长度（自由端取端面） 50 / 30",
        "外包络 X 54 × Y 82 × Z 34",
        "A 为起点端面板厚中点 X=0, Z=0 | 图纸前端 Y=0",
        "起段方向 +X | XZ 单一等厚截面",
        "通孔总数 1 段号 / 沿段距离 s / 距前端 y / 直径 D",
        "孔 1 S1 s=21 y=45 D=8.4",
        "A–B 截面，X 向右，Z 向上；孔沿各直段法向贯穿",
        extra,
    ]:
        if note:
            msp.add_text(note)
    return doc


class FoldedDxfReadTest(unittest.TestCase):
    def test_section_avoids_overlapping_flange_hole_projections(self):
        from model_folded_dxf import clear_section
        self.assertEqual(clear_section(100, []), 50)
        self.assertEqual(clear_section(100, [(0,20,0,8),(0,27,0,5),(0,80,0,4)]), 54)

    def test_legacy_hole_table_requires_continuous_serial_numbers(self):
        doc = drawing()
        m = doc.modelspace()
        for item in list(m.query("TEXT")):
            if "起段方向" in item.dxf.text:
                m.delete_entity(item)
            elif "通孔总数" in item.dxf.text:
                item.dxf.text = "通孔表 段号 / 沿直段起点的距离 s / 距前端 y / 直径 Ø"
        facts, _, _ = native_section(doc)
        self.assertIsNone(facts["axis"])
        self.assertEqual(facts["holes"], [[1,21.,45.,8.4]])
        m.add_text("孔 3 S1 s=38 y=35 D=6.8")
        self.assertIsNone(native_section(doc))

    def test_section_preserves_explicit_hole_table(self):
        facts, edges, _ = native_section(drawing())
        self.assertEqual(facts["bends"], [[90., 2.5]])
        self.assertEqual(facts["holes"], [[1, 21., 45., 8.4]])
        self.assertEqual(len(edges), 8)

    def test_extra_manufacturing_note_or_geometry_requires_full_reader(self):
        self.assertIsNone(native_section(drawing(extra="S1 增加压铆 M4")))
        self.assertIsNone(native_section(drawing(extra="另有加工规定")))
        doc = drawing()
        doc.modelspace().add_circle((17, 43), 2)
        self.assertIsNone(native_section(doc))

    def test_figures_with_uncounted_holes_or_changed_units_require_full_reader(self):
        doc = drawing(extra="孔 2 S1 s=38 y=35 D=6.8")
        self.assertIsNone(native_section(doc))
        doc = drawing()
        doc.units = 1
        self.assertIsNone(native_section(doc))

    def test_conflicting_thickness_is_not_a_verified_section(self):
        self.assertIsNone(native_section(drawing(extra="板厚 1.8 mm")))

    def test_stroke_width_or_hidden_layer_requires_full_reader(self):
        doc = drawing()
        doc.modelspace().query("LWPOLYLINE").first.dxf.const_width = 0.3
        self.assertIsNone(native_section(doc))
        doc = drawing()
        doc.layers.get("0").freeze()
        self.assertIsNone(native_section(doc))


if __name__ == "__main__":
    unittest.main()
