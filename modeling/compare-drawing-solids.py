"""Match each native STEP occurrence to its corresponding independently built FreeCAD solid."""
import json
import math
import sys
from pathlib import Path

import FreeCAD
import Part

TOL = 1e-5


def bounds(shape):
    box = shape.optimalBoundingBox(False, False)
    return (box.XMin,box.YMin,box.ZMin,box.XMax,box.YMax,box.ZMax)


def point_key(point):
    return tuple(round(float(value) / TOL) for value in point)


def edge_key(edge):
    curve = edge.Curve
    if isinstance(curve, Part.Circle):
        radius = round(curve.Radius / TOL)
        center = point_key(curve.Center)
        if abs(edge.Length - math.tau * curve.Radius) <= TOL:
            return ("circle", center, radius)
        arc = ("arc", center, radius, point_key(edge.valueAt((edge.FirstParameter + edge.LastParameter) / 2)))
    elif isinstance(curve, (Part.Line, Part.LineSegment)):
        arc = ("line",)
    else:
        return None
    return (*arc, *sorted((point_key(edge.valueAt(edge.FirstParameter)), point_key(edge.valueAt(edge.LastParameter)))))


def extrusion_signature(solid, box):
    """Prove a constant XY section from the complete caps and their side generators."""
    lo, hi = box[2], box[5]
    caps = []
    for face in solid.Faces:
        surface = face.Surface
        fb = face.BoundBox
        if isinstance(surface, Part.Plane):
            axis = abs(surface.Axis.z)
            if axis >= 1 - 1e-9 and (abs(fb.ZMin - lo) <= TOL or abs(fb.ZMax - hi) <= TOL):
                caps.append(face)
                continue
            if axis > 1e-9:
                return None
        elif not isinstance(surface, Part.Cylinder) or abs(surface.Axis.z) < 1 - 1e-9:
            return None
        if abs(fb.ZMin - lo) > TOL or abs(fb.ZMax - hi) > TOL:
            return None
    if len(caps) != 2 or abs(abs(caps[0].CenterOfMass.z - caps[1].CenterOfMass.z) - (hi - lo)) > TOL:
        return None
    loops = []
    for face in sorted(caps, key=lambda f: f.CenterOfMass.z):
        wires = []
        for wire in face.Wires:
            edges = [edge_key(edge) for edge in wire.Edges]
            if any(edge is None for edge in edges):
                return None
            wires.append(tuple(sorted(edges)))
        loops.append(tuple(sorted(wires)))
    return tuple(loops)


def compare_solids(native, independent):
    remaining = [(solid, bounds(solid), solid.Volume) for solid in independent]
    if not native or len(native) != len(remaining):
        raise ValueError('两份模型的实体数量不一致')
    if not all(solid.isValid() and solid.isClosed() for solid in [*native, *independent]):
        raise ValueError('任一对照模型未形成有效闭合实体')
    matches = {"section": 0, "intersection": 0}
    for solid in native:
        box = bounds(solid)
        volume = solid.Volume
        signature = extrusion_signature(solid, box)
        for i, (other, other_box, other_volume) in enumerate(remaining):
            if (not math.isclose(volume, other_volume, rel_tol=1e-7, abs_tol=1e-5)
                    or any(abs(a - b) > 1e-4 for a, b in zip(box, other_box))):
                continue
            identical_section = signature is not None and signature == extrusion_signature(other, other_box)
            if identical_section:
                matches["section"] += 1
            else:
                overlap = solid.common(other).Volume
                difference = abs(volume - overlap) + abs(other_volume - overlap)
                if difference > max(1e-5, volume * 1e-7):
                    continue
                matches["intersection"] += 1
            remaining.pop(i)
            break
        else:
            raise ValueError('SOLIDWORKS 与 FreeCAD 的模型存在实体差异')
    return matches


def verify(folder):
    native = Part.read(str(folder/'model.step')).Solids
    return compare_solids(native, Part.read(str(folder/'freecad/model.step')).Solids)


def verify_source_plate(step, model):
    import drawing_profiles as profiles
    import feature_program as program

    thickness = model["dimensions"]["thickness"]
    if not math.isfinite(thickness) or thickness <= 0:
        raise ValueError("实测平板缺少有效板厚")
    wires = []
    for i, (_, op, plane, start, depth, curves) in enumerate(program.feature_steps(model, direct_extrusion=True)):
        if plane != "XY" or abs(start) > TOL or abs(depth - thickness) > TOL or op != ("cut" if i else "add"):
            raise ValueError("实测轮廓包含需要独立核对的成形特征")
        edges = []
        for curve in curves:
            def point(p):
                return FreeCAD.Vector(p.real, p.imag, 0)
            if isinstance(curve, profiles.Line):
                edge = Part.makeLine(point(curve.start), point(curve.end))
            elif isinstance(curve, profiles.Arc):
                edge = Part.Arc(point(curve.start), point(curve.middle), point(curve.end)).toShape()
            else:
                edge = Part.Circle(point(curve.center), FreeCAD.Vector(0, 0, 1), curve.radius).toShape()
            edges.append(edge)
        wires.append(Part.Wire(edges))
    # Dense perforated plates: building a second solid with FaceMakerCheese
    # sorts every hole against every other hole. Compare both STEP caps directly
    # with independent FreeCAD wires from the drawing instead.
    if len(wires)>64 or sum(len(w.Edges) for w in wires)>600:
        actual = Part.read(str(step))
        solids = actual.Solids
        if len(solids) != 1 or not solids[0].isClosed() or not solids[0].isValid():
            raise ValueError("板件须为单个有效闭合实体")
        solid = solids[0]
        box = bounds(solid)
        program.check_result(model, box, solid.Volume)
        caps = extrusion_signature(solid, box)
        if caps is None:
            raise ValueError("板件上下表面或侧壁不符合等截面拉伸")
        for level, cap in enumerate(caps):
            signature = []
            for wire in wires:
                if not wire.isClosed():
                    raise ValueError("原图孔槽未闭合")
                if level:
                    wire.translate(FreeCAD.Vector(0, 0, thickness))
                signature.append(tuple(sorted(edge_key(edge) for edge in wire.Edges)))
            if tuple(sorted(signature)) != cap:
                raise ValueError("实体端面的完整切割轮廓与原图不符")
        return {"sizeMm": [hi-lo for lo,hi in zip(box[:3],box[3:])],
                "openings": len(wires)-1, "comparison": {"section":1,"intersection":0}}
    face = Part.makeFace(wires, 'Part::FaceMakerCheese')
    expected = face.extrude(FreeCAD.Vector(0, 0, thickness))
    program.check_result(model, bounds(expected), expected.Volume)
    actual = Part.read(str(step))
    comparison = compare_solids(actual.Solids, expected.Solids)
    return {"sizeMm": [hi - lo for lo, hi in zip(bounds(expected)[:3], bounds(expected)[3:])],
            "openings": len(wires) - 1, "comparison": comparison}


if __name__ == '__main__':
    if sys.argv[1] == '--source-plate':
        plan = json.loads(Path(sys.argv[3]).read_bytes())
        print(json.dumps(verify_source_plate(Path(sys.argv[2]), plan), ensure_ascii=False, allow_nan=False))
    else:
        verify(Path(sys.argv[1]))
