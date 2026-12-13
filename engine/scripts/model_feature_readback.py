"""Read dimensioned circular features against analytic surfaces of the STEP."""

import math

import cadquery as cq
import numpy as np
from OCP.BRepAdaptor import BRepAdaptor_Surface
from OCP.IntCurveSurface import IntCurveSurface_Tangent
from OCP.IntCurvesFace import IntCurvesFace_ShapeIntersector
from OCP.gp import gp_Dir, gp_Lin, gp_Pnt


def vector(value):
    if (not isinstance(value, list) or len(value) != 3 or any(
            type(v) not in (int, float) or not math.isfinite(v) for v in value)):
        raise ValueError("圆孔核对项须提供 STEP 坐标系中的孔轴点及方向")
    return np.array(value, dtype=float)


def positive(value):
    if type(value) not in (int, float) or not math.isfinite(value) or value <= 0:
        raise ValueError("圆形特征直径、半径及深度须为有效毫米尺寸")
    return value


def cylinders(solids):
    for i, solid in enumerate(solids):
        for face in solid.Faces():
            if face.geomType() != "CYLINDER":
                continue
            surface = BRepAdaptor_Surface(face.wrapped)
            cylinder = surface.Cylinder()
            origin = np.array(cylinder.Location().Coord())
            axis = np.array(cylinder.Axis().Direction().Coord())
            mid_v = (surface.FirstVParameter() + surface.LastVParameter()) / 2
            mid_u = (surface.FirstUParameter() + surface.LastUParameter()) / 2
            point = surface.Value(mid_u, mid_v).Coord()
            center = origin + mid_v * axis
            inward = face.normalAt(cq.Vector(*point)).dot(cq.Vector(*(np.array(point) - center))) < 0
            yield (i, cylinder.Radius(), center, axis, inward,
                   abs(surface.LastUParameter() - surface.FirstUParameter()),
                   abs(surface.LastVParameter() - surface.FirstVParameter()))


def axis_probe(solid):
    size = solid.BoundingBox()
    reach = 2 * math.hypot(size.xlen, size.ylen, size.zlen)
    probe = IntCurvesFace_ShapeIntersector()
    probe.Load(solid.wrapped, 1e-7)
    return probe, reach


def axis_open(probe_data, point, axis):
    probe, reach = probe_data
    probe.Perform(gp_Lin(gp_Pnt(*point), gp_Dir(*axis)), -reach, reach)
    return probe.IsDone() and all(probe.Transition(i) == IntCurveSurface_Tangent
                                 for i in range(1, probe.NbPnt() + 1))


def compare_circular_features(specs, solids):
    if not isinstance(specs, dict) or any(not isinstance(specs.get(key, []), list)
                                         for key in ("holes", "outlineArcs")):
        raise ValueError("圆形特征核对项须为孔和外轮廓圆弧数组")
    features = list(cylinders(solids))
    # Index only inward faces. Keep the exact sweep and through checks below.
    inward = [row for row in features if row[4]]
    diameters = np.array([2 * row[1] for row in inward])
    centers = np.array([row[2] for row in inward]).reshape(-1, 3)
    axes = np.array([row[3] for row in inward]).reshape(-1, 3)
    probes = {}
    holes, arcs = [], []
    for spec in specs.get("holes", []):
        if not isinstance(spec, dict) or type(spec.get("through")) not in (bool, type(None)):
            raise ValueError("孔回读项必须正确标明直径、孔轴和已知的贯通要求")
        point, axis = (vector(spec.get(k)) for k in ("pointMm", "axis"))
        axis_length = np.linalg.norm(axis)
        if axis_length < 1e-8:
            raise ValueError("孔轴方向不能为零")
        axis /= axis_length
        diameter = positive(spec.get("diameterMm"))
        depth = positive(spec["depthMm"]) if "depthMm" in spec else None
        candidates = np.flatnonzero((np.abs(diameters - diameter) <= .025) & (np.abs(axes @ axis) > .9999))
        distances = np.linalg.norm(np.cross(point - centers[candidates], axis), axis=1)
        matching = [inward[j] for j in candidates[distances <= .025]]
        # STEP can trim one circular wall into several faces. Only combine arcs
        # that occupy the same axial interval on the same solid.
        verified = None
        for i, radius, center, _, _, _, length in matching:
            sweep = sum(row[5] for row in matching if row[0] == i
                        and abs((row[2] - center) @ axis) < .025 and abs(row[6] - length) < .025)
            if sweep < 2 * math.pi - .01 or (depth is not None and abs(depth - length) > .025):
                continue
            if spec.get("through") is not None:
                if i not in probes:
                    probes[i] = axis_probe(solids[i])
                if axis_open(probes[i], center, axis) != spec["through"]:
                    continue
            verified = {"diameterMm": round(2 * radius, 5), "pointMm": point.tolist(),
                        "axis": axis.tolist(), "cylindricalDepthMm": round(length, 5)}
            if spec.get("through") is not None:
                verified["through"] = spec["through"]
            break
        if verified is None:
            raise ValueError(f"STEP 未在 {point.tolist()} 量到符合要求的 Ø{diameter:g} 孔及孔深或贯通条件")
        # A duplicate or coaxial signed-axis claim cannot raise the verified hole count.
        if not any(abs(prior["diameterMm"] - diameter) <= .025
                   and math.dist(prior["pointMm"], verified["pointMm"]) <= .036
                   and abs(np.array(prior["axis"]) @ axis) > .9999
                   and np.linalg.norm(np.cross(np.array(prior["pointMm"]) - point, axis)) <= .025
                   and abs((np.array(prior["pointMm"]) - point) @ axis) <= .025 for prior in holes):
            holes.append(verified)

    for spec in specs.get("outlineArcs", []):
        if not isinstance(spec, dict):
            raise ValueError("轮廓圆弧核对项须记录半径和数量")
        radius, count = positive(spec.get("radiusMm")), spec.get("minimumCount", 1)
        if type(count) is not int or count < 1:
            raise ValueError("轮廓圆弧数量须为正整数")
        actual = sum(1 for row in features if abs(row[1] - radius) <= .025 and .01 < row[5] < 2 * math.pi - .01)
        if actual < count:
            raise ValueError(f"STEP 仅量到 {actual} 段 R{radius:g} 轮廓圆弧，原图核对记录至少 {count} 段")
        arcs.append({"radiusMm": radius, "matchedSurfaces": actual})
    return {"holes": holes, "outlineArcs": arcs}
