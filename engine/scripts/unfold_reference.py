"""Reference developments for solid sheet parts with incomplete process evidence."""

from collections import defaultdict, deque
from dataclasses import dataclass
from itertools import combinations, product
import math
from typing import Callable

import ezdxf
import numpy as np
from OCP.BRep import BRep_Tool
from OCP.BRepAdaptor import BRepAdaptor_Curve
from OCP.BRepTools import BRepTools, BRepTools_WireExplorer
from OCP.GCPnts import GCPnts_UniformDeflection
from OCP.GeomAbs import GeomAbs_BezierSurface, GeomAbs_BSplineSurface, GeomAbs_Line
from OCP.GeomAPI import GeomAPI_ProjectPointOnSurf
from OCP.gp import gp_Pnt, gp_Vec
from OCP.TopAbs import TopAbs_EDGE, TopAbs_FACE, TopAbs_REVERSED, TopAbs_WIRE
from OCP.TopExp import TopExp
from OCP.TopoDS import TopoDS
from OCP.TopTools import TopTools_IndexedDataMapOfShapeListOfShape, TopTools_IndexedMapOfShape
from shapely import set_precision
from shapely.affinity import affine_transform, translate
from shapely.errors import GEOSException
from shapely.geometry import LineString, Point, Polygon
from shapely.geometry.polygon import orient
from shapely.ops import unary_union
from shapely.validation import explain_validity


CHORD_MM = 0.02
JOIN_TOL_MM = 0.04
UNION_OVERLAP_MM = 0.002


@dataclass
class Skin:
    index: int
    polygon: Polygon
    project: Callable
    lift: Callable | None = None


@dataclass
class Panel:
    skins: tuple
    label: str
    bend: dict | None = None
    transition: dict | None = None

    def skin(self, index):
        return next(skin for skin in self.skins if skin.index == index)


@dataclass
class Join:
    panels: tuple
    sides: tuple
    angle: float
    length: float
    hem_offsets: dict | None = None


class InvalidLayout(Exception):
    pass


def unit(vector):
    norm = np.linalg.norm(vector)
    if norm < 1e-8:
        raise InvalidLayout("退化接边")
    return vector / norm


def points_on_edge(api, edge, straight_types):
    curve = BRepAdaptor_Curve(edge)
    if curve.GetType() in straight_types:
        points = [curve.Value(curve.FirstParameter()), curve.Value(curve.LastParameter())]
    else:
        sample = GCPnts_UniformDeflection(curve, CHORD_MM)
        if not sample.IsDone() or sample.NbPoints() < 2:
            raise InvalidLayout("源边界无法按公差提取")
        points = [sample.Value(i) for i in range(1, sample.NbPoints() + 1)]
    if edge.Orientation() == TopAbs_REVERSED:
        points.reverse()
    return [api._vec(point) for point in points]


def project_skin(api, index, face, project, straight_types=(GeomAbs_Line,)):
    wires = TopTools_IndexedMapOfShape()
    TopExp.MapShapes_s(face, TopAbs_WIRE, wires)
    exterior = BRepTools.OuterWire_s(face)
    outer, holes = None, []
    for i in range(1, wires.Extent() + 1):
        wire = TopoDS.Wire_s(wires.FindKey(i))
        walk = BRepTools_WireExplorer(wire, face)
        points = []
        while walk.More():
            edge_points = np.array([project(p) for p in points_on_edge(api, walk.Current(), straight_types)])
            if points and np.linalg.norm(edge_points[0] - points[-1]) > JOIN_TOL_MM:
                raise InvalidLayout("源轮廓边界存在间断")
            points.extend(edge_points if not points else edge_points[1:])
            walk.Next()
        if not points or np.linalg.norm(points[0] - points[-1]) > JOIN_TOL_MM:
            raise InvalidLayout("源轮廓无法闭合")
        # Reuse the starting vertex exactly. OCC can evaluate a periodic seam a few ulps apart.
        points = [np.round(point, 7) for point in points[:-1]]
        if wire.IsSame(exterior):
            outer = points
        else:
            holes.append(points)
    poly = Polygon(outer, holes)
    if not poly.is_valid or poly.is_empty or poly.area < 0.01:
        raise InvalidLayout("源曲面轮廓自交或退化 " + explain_validity(poly))
    return Skin(index, poly, project)


def planar_skin(api, plane):
    face = plane["face"]
    mat = api._flat_plate_frame(plane, BRepTools.OuterWire_s(face))
    skin = project_skin(api, plane["idx"], face, lambda p: mat[:2, :3] @ p + mat[:2, 3])
    skin.lift = lambda p: mat[:2, :3].T @ p + plane["com"]
    return skin


def measured_bends(api, signature, thickness):
    cylinders = api._extract_cylinders(signature)
    partial = [c for c in cylinders if 0.02 < c["angle"] <= math.pi + 0.002]
    candidates = defaultdict(list)
    for inner in partial:
        if not inner["is_inner"]:
            continue
        for outer in partial:
            if (outer["is_inner"] or abs(outer["radius"] - inner["radius"] - thickness) > 0.08
                    or abs(outer["angle"] - inner["angle"]) > 0.002
                    or float(inner["mid_radial"] @ outer["mid_radial"]) < 0.99999
                    or not api._coaxial(inner, outer)):
                continue
            common = min(outer["ax_hi"], inner["ax_hi"]) - max(outer["ax_lo"], inner["ax_lo"])
            span = max(inner["height"], outer["height"])
            if common > 0 and common >= 0.75 * span:
                candidates[inner["idx"]].append(outer)
    counts = {}
    for matches in candidates.values():
        for outer in matches:
            counts[outer["idx"]] = counts.get(outer["idx"], 0) + 1
    for inner in partial:
        matches = candidates[inner["idx"]]
        if len(matches) == 1 and counts[matches[0]["idx"]] == 1:
            yield inner, matches[0]


def cylinder_skin(api, cylinder, neutral_radius):
    surf = api.BRepAdaptor_Surface(cylinder["face"])
    lo, hi = surf.FirstUParameter(), surf.LastUParameter()
    v = (surf.FirstVParameter() + surf.LastVParameter()) / 2
    axis, origin = cylinder["axis_dir"], cylinder["axis_pt"]
    radial = cylinder["mid_radial"]
    tangent = np.cross(axis, radial)
    if (api._vec(surf.Value(hi, v)) - api._vec(surf.Value(lo, v))) @ tangent < 0:
        tangent = -tangent

    def project(point):
        p = point - origin
        arc = math.atan2(float(p @ tangent), float(p @ radial))
        return np.array([p @ axis, neutral_radius * arc])

    # Circular trim edges are also sampled, since a cut can lie in an oblique plane.
    return project_skin(api, cylinder["idx"], cylinder["face"], project)


def bend_parameters(angle, radius, thickness, k_factor, source):
    allowance = angle * (radius + k_factor * thickness)
    # Parallel return legs have no virtual sharp intersection. Retain the
    # neutral arc length, never publish tan(pi/2) as a bend deduction.
    deduction = None
    if round(math.degrees(angle), 4) < 180:
        deduction = round(2 * (radius + thickness) * math.tan(angle / 2) - allowance, 4)
    return {"angleDeg": round(math.degrees(angle), 4), "innerRadiusMm": round(radius, 4),
            "allowanceMm": round(allowance, 4), "deductionMm": deduction, "radiusSource": source}


def surface_bounds(surf):
    return np.array([[surf.FirstUParameter(), surf.LastUParameter()],
                     [surf.FirstVParameter(), surf.LastVParameter()]])


def near_developable(api, surf, thickness):
    bounds = surface_bounds(surf)
    for u, v in product(*(lo + np.array([0.15, 0.35, 0.65, 0.85]) * (hi - lo) for lo, hi in bounds)):
        p, du, dv, d2u, d2v, duv = gp_Pnt(), gp_Vec(), gp_Vec(), gp_Vec(), gp_Vec(), gp_Vec()
        surf.D2(u, v, p, du, dv, d2u, d2v, duv)
        cross = np.cross(api._vec(du), api._vec(dv))
        den = cross @ cross
        if den < 1e-12:
            return False
        normal = cross / math.sqrt(den)
        gaussian = ((normal @ api._vec(d2u)) * (normal @ api._vec(d2v)) - (normal @ api._vec(duv)) ** 2) / den
        if abs(gaussian) * thickness ** 2 > 0.0001:
            return False
    return True


def circle_intersection(a, b, la, lb, sign):
    base = float(np.linalg.norm(b - a))
    axis = unit(b - a)
    along = (base * base + la * la - lb * lb) / (2 * base)
    delta = la * la - along * along
    if delta <= 1e-10:
        raise InvalidLayout("曲面网格三角形发生退化")
    return a + along * axis + sign * math.sqrt(delta) * np.array([-axis[1], axis[0]])


def develop_grid(xyz):
    rows, cols = xyz.shape[:2]
    flat = np.zeros((rows, cols, 2))
    edge_lengths = np.linalg.norm(np.diff(xyz[0], axis=0), axis=1)
    lengths = np.r_[0.0, np.cumsum(edge_lengths)]
    if np.max(np.abs(lengths - np.linalg.norm(xyz[0] - xyz[0, 0], axis=1))) > 0.10:
        raise InvalidLayout("曲面展开缺少直线基准")
    flat[0, :, 0] = lengths
    for i in range(1, rows):
        p = xyz[i, 0]
        flat[i, 0] = circle_intersection(flat[i - 1, 0], flat[i - 1, 1],
                                         np.linalg.norm(p - xyz[i - 1, 0]), np.linalg.norm(p - xyz[i - 1, 1]), 1)
        for j in range(1, cols):
            p = xyz[i, j]
            flat[i, j] = circle_intersection(flat[i - 1, j], flat[i, j - 1],
                                             np.linalg.norm(p - xyz[i - 1, j]), np.linalg.norm(p - xyz[i, j - 1]), -1)
    deltas = []
    for dy, dx in ((0, 1), (1, 0), (1, 1), (1, -1)):
        a = (slice(0, rows - dy), slice(max(0, -dx), min(cols, cols - dx)))
        b = (slice(dy, rows), slice(max(dx, 0), min(cols, cols + dx)))
        source_edges = np.linalg.norm(xyz[a] - xyz[b], axis=2)
        error = abs(np.linalg.norm(flat[a] - flat[b], axis=2) - source_edges)
        if np.any(error > 0.12) or np.any(error > 0.003 * source_edges):
            raise InvalidLayout("曲面展开网格边长误差超限")
        deltas.append(float(error.max()))
    return flat, max(deltas)


def transition_skin(api, index, face, surf, neutral_offset, area):
    bounds = surface_bounds(surf)
    ranges = bounds[:, 1] - bounds[:, 0]
    if not np.all(np.isfinite(bounds)) or min(ranges) < 1e-8:
        raise InvalidLayout("曲面参数域无效")
    u, v = (np.linspace(lo, hi, size) for (lo, hi), size in zip(bounds, (33, 17)))

    def neutral(a, b):
        p, du, dv = gp_Pnt(), gp_Vec(), gp_Vec()
        surf.D1(a, b, p, du, dv)
        return api._vec(p) + neutral_offset * unit(np.cross(api._vec(du), api._vec(dv)))

    samples = np.array([[neutral(a, b) for a in u] for b in v])
    # Try both parameters and both ends for an approximately straight seed boundary.
    candidates = [(samples, False, False), (samples[::-1], False, True),
                  (samples.swapaxes(0, 1), True, False), (samples.swapaxes(0, 1)[::-1], True, True)]
    for xyz, swapped, reversed_rows in candidates:
        try:
            flat, error = develop_grid(xyz)
            break
        except InvalidLayout:
            continue
    else:
        raise InvalidLayout("过渡曲面未通过近似可展校核")
    geom = BRep_Tool.Surface_s(face)
    n, m = flat.shape[:2]

    def project(point):
        nearest = GeomAPI_ProjectPointOnSurf(gp_Pnt(*point), geom)
        if not nearest.IsDone() or not nearest.NbPoints() or nearest.LowerDistance() > JOIN_TOL_MM:
            raise InvalidLayout("曲面修边无法投影至原参数域")
        scaled = (nearest.LowerDistanceParameters() - bounds[:, 0]) / ranges
        if min(scaled) < -1e-4 or max(scaled) > 1.0001:
            raise InvalidLayout("曲面修边超出展开参数域")
        col, row = np.clip(scaled[::-1] if swapped else scaled, 0, 1)
        if reversed_rows:
            row = 1 - row
        col, row = col * (m - 1), row * (n - 1)
        i, j = min(int(row), n - 2), min(int(col), m - 2)
        y, x = row - i, col - j
        a, b, c, d = flat[i, j], flat[i, j + 1], flat[i + 1, j], flat[i + 1, j + 1]
        return (1 - x - y) * a + x * b + y * c if x + y <= 1 else (1 - y) * b + (1 - x) * c + (x + y - 1) * d

    skin = project_skin(api, index, face, project, ())
    if abs(skin.polygon.area - area) > area * 0.025:
        raise InvalidLayout("过渡曲面展开面积偏差超限")
    return skin, error


def paired_surface_offset(api, first, second, thickness):
    _, _, surf, _, _ = first
    _, opposite, _, _, _ = second
    base = BRep_Tool.Surface_s(opposite)
    signed = []
    for u, v in product(*(lo + np.array([0.25, 0.5, 0.75]) * (hi - lo) for lo, hi in surface_bounds(surf))):
        p, du, dv = gp_Pnt(), gp_Vec(), gp_Vec()
        surf.D1(u, v, p, du, dv)
        nearest = GeomAPI_ProjectPointOnSurf(p, base)
        if not nearest.IsDone() or not nearest.NbPoints() or abs(nearest.LowerDistance() - thickness) > 0.08:
            return None
        normal = unit(np.cross(api._vec(du), api._vec(dv)))
        signed.append(float((api._vec(nearest.NearestPoint()) - api._vec(p)) @ normal))
    if min(signed) > 0 or max(signed) < 0:
        return math.copysign(thickness / 2, signed[0])
    return None


def developable_panels(api, signature, thickness):
    candidates = [(i, face, surf, area, center)
                  for i, (face, surf, kind, area, center) in enumerate(signature.faces, 1)
                  if kind in (GeomAbs_BSplineSurface, GeomAbs_BezierSurface) and area > 8 * thickness ** 2]
    matches = defaultdict(list)
    for a, b in combinations(candidates, 2):
        if (np.linalg.norm(a[4] - b[4]) > 3 * thickness or
                abs(a[3] - b[3]) > 0.10 * max(a[3], b[3])):
            continue
        try:
            if not all(near_developable(api, surf, thickness) for surf in (a[2], b[2])):
                continue
            ab, ba = paired_surface_offset(api, a, b, thickness), paired_surface_offset(api, b, a, thickness)
        except (InvalidLayout, RuntimeError):
            continue
        if ab is not None and ba is not None:
            matches[a[0]].append((a, b, ab, ba))
            matches[b[0]].append((b, a, ba, ab))
    for index, pairs in matches.items():
        if len(pairs) != 1:
            continue
        (a, b, ab, ba), = pairs
        if index > b[0] or len(matches[b[0]]) != 1:
            continue
        try:
            first, error_a = transition_skin(api, *a[:3], ab, a[3])
            second, error_b = transition_skin(api, *b[:3], ba, b[3])
        except (InvalidLayout, RuntimeError):
            continue
        yield Panel((first, second), f"曲面 {index}", transition={"meshEdgeErrorMm": round(max(error_a, error_b), 5)})


def straight_joins(api, shape, signature, panels):
    panel_indexes = {skin.index: i for i, panel in enumerate(panels) for skin in panel.skins}
    faces = TopTools_IndexedMapOfShape()
    edges = TopTools_IndexedDataMapOfShapeListOfShape()
    TopExp.MapShapes_s(shape, TopAbs_FACE, faces)
    TopExp.MapShapesAndAncestors_s(shape, TopAbs_EDGE, TopAbs_FACE, edges)
    grouped = defaultdict(lambda: defaultdict(list))
    for i in range(1, edges.Extent() + 1):
        attached = {faces.FindIndex(f) for f in edges.FindFromIndex(i)} & panel_indexes.keys()
        if len(attached) != 2:
            continue
        a, b = sorted(attached, key=lambda idx: (panel_indexes[idx], idx))
        key = (panel_indexes[a], panel_indexes[b])
        if key[0] == key[1]:
            continue
        edge = TopoDS.Edge_s(edges.FindKey(i))
        curve = BRepAdaptor_Curve(edge)
        p, q = api._edge_endpoints_3d(edge)
        if np.linalg.norm(p - q) <= JOIN_TOL_MM:
            continue
        if curve.GetType() != GeomAbs_Line:
            if not any(panels[k].transition for k in key):
                continue
            samples = np.array([api._vec(curve.Value(value)) for value in np.linspace(
                curve.FirstParameter(), curve.LastParameter(), 17)])
            if np.max(np.linalg.norm(np.cross(samples - p, unit(q - p)), axis=1)) > CHORD_MM:
                continue
        grouped[key][a, b].append((p, q))
    results = []
    for (i, j), sides in grouped.items():
        a, b = (skin.index for skin in panels[i].skins)
        c, d = (skin.index for skin in panels[j].skins)
        matches = [((a, x), (b, y)) for x, y in ((c, d), (d, c)) if (a, x) in sides and (b, y) in sides]
        if len(matches) != 1:
            continue
        mapped = tuple((u, v, sides[u, v]) for u, v in matches[0])
        angle = 0.0
        if not any(panels[k].bend or panels[k].transition for k in (i, j)):
            normals = []
            for index in mapped[0][:2]:
                face, surface, _, area, center = signature.faces[index - 1]
                normals.append(api._plane_face_info(face, surface, area, center, index)["normal"])
            angle = math.acos(np.clip(normals[0] @ normals[1], -1, 1))
            if not 0.001 < angle < math.pi - 0.001:
                continue
        length = min(sum(np.linalg.norm(q - p) for p, q in side[2]) for side in mapped)
        results.append(Join((i, j), mapped, angle, length))
    return results


def closed_hem_joins(api, shape, signature, panels, thickness, unmatched):
    """Recognize a collapsed 180° hem from its outside half cylinder and two tangent skins."""
    candidates = {c["idx"]: c for c in unmatched
                  if not c["is_inner"] and abs(c["radius"] - thickness) <= JOIN_TOL_MM and
                  abs(c["angle"] - math.pi) < 0.01 and c["height"] > 3 * thickness}
    if not candidates:
        return
    skin_to_panel = {skin.index: i for i, panel in enumerate(panels)
                     if not panel.bend and not panel.transition for skin in panel.skins}
    faces = TopTools_IndexedMapOfShape()
    edges = TopTools_IndexedDataMapOfShapeListOfShape()
    TopExp.MapShapes_s(shape, TopAbs_FACE, faces)
    TopExp.MapShapesAndAncestors_s(shape, TopAbs_EDGE, TopAbs_FACE, edges)
    tangents = defaultdict(list)
    for i in range(1, edges.Extent() + 1):
        attached = {faces.FindIndex(f) for f in edges.FindFromIndex(i)}
        curved = attached & candidates.keys()
        flat = attached & skin_to_panel.keys()
        if len(curved) != 1 or len(flat) != 1:
            continue
        edge = TopoDS.Edge_s(edges.FindKey(i))
        if BRepAdaptor_Curve(edge).GetType() == GeomAbs_Line:
            tangents[next(iter(curved))].append((next(iter(flat)), api._edge_endpoints_3d(edge)))
    for idx, links in tangents.items():
        if len(links) != 2:
            continue
        (a, ends_a), (b, ends_b) = links
        i, j = skin_to_panel[a], skin_to_panel[b]
        if i == j:
            continue
        cyl = candidates[idx]
        axis = cyl["axis_dir"]
        p0, p1 = sorted(ends_a, key=lambda p: p @ axis)
        q0, q1 = sorted(ends_b, key=lambda p: p @ axis)
        d = q0 - p0
        normals = []
        for k in (a, b):
            face, surf, _, area, center = signature.faces[k - 1]
            normals.append(api._plane_face_info(face, surf, area, center, k)["normal"])
        normal_a, normal_b = normals
        if (abs(float(d @ axis)) > JOIN_TOL_MM or np.linalg.norm(q1 - p1 - d) > JOIN_TOL_MM or
                abs(float(d @ normal_a) + 2 * thickness) > JOIN_TOL_MM or
                normal_a @ normal_b > -0.99999 or
                abs(np.linalg.norm(p1 - p0) - cyl["height"]) > JOIN_TOL_MM):
            continue
        mate_a = next(s.index for s in panels[i].skins if s.index != a)
        mate_b = next(s.index for s in panels[j].skins if s.index != b)
        inner_a = [(p0 - normal_a * thickness, p1 - normal_a * thickness)]
        inner_offset = d + (normal_a - normal_b) * thickness
        try:
            projected_line(panels[i].skin(mate_a), inner_a)
            projected_line(panels[j].skin(mate_b), [(p + inner_offset, q + inner_offset) for p, q in inner_a])
        except InvalidLayout:
            continue
        yield Join((i, j), ((a, b, [(p0, p1)]), (mate_a, mate_b, inner_a)), math.pi, cyl["height"],
                   {a: d, mate_a: inner_offset})


def projected_line(skin, segments):
    p, q = max(segments, key=lambda edge: np.linalg.norm(edge[1] - edge[0]))
    anchor = skin.project(p)
    axis = unit(skin.project(q) - anchor)
    inward = np.array([-axis[1], axis[0]])
    signs = set()
    for a, b in segments:
        p2, q2 = skin.project(a), skin.project(b)
        if max(abs((p2 - anchor) @ inward), abs((q2 - anchor) @ inward)) > JOIN_TOL_MM:
            raise InvalidLayout("相邻边分布于不同接线")
        midpoint = (p2 + q2) / 2
        for probe in (0.1, 0.025, 0.005):
            plus = skin.polygon.contains(Point(midpoint + inward * probe))
            minus = skin.polygon.contains(Point(midpoint - inward * probe))
            if plus != minus:
                signs.add(1 if plus else -1)
                break
        else:
            raise InvalidLayout("无法确定板面接边内侧")
    if len(signs) != 1:
        raise InvalidLayout("接边沿同一直线反向分布")
    return anchor, axis, signs.pop() * inward


def mapped_polygon(poly, mat, shift):
    return affine_transform(poly, (*mat.ravel(), *shift))


def clip_panel(poly, origin, axis, inward, setback, extents):
    # Limit the setback to the actual joining spans. A flange can extend past a
    # short bend, with tabs or notches on the other side of its extended line.
    start = origin - JOIN_TOL_MM * inward
    finish = origin + setback * inward
    region = unary_union([Polygon([start + (a - JOIN_TOL_MM) * axis, start + (b + JOIN_TOL_MM) * axis,
                                   finish + (b + JOIN_TOL_MM) * axis, finish + (a - JOIN_TOL_MM) * axis])
                          for a, b in extents])
    holes = [Polygon(h) for h in poly.interiors]
    near_bend = [hole for hole in holes if region.intersects(hole)]
    # A hole crossing the trial setback is a post-form reference. Preserve its source
    # contour in the drawing without interpreting a clipped fragment as a cut hole.
    outline = Polygon(poly.exterior, [hole.exterior for hole in holes if not region.intersects(hole)])
    clipped = outline.difference(region)
    if clipped.geom_type != "Polygon" or clipped.is_empty or not clipped.is_valid:
        raise InvalidLayout("折弯退距使板面中断")
    if len(clipped.interiors) != len(holes) - len(near_bend):
        raise InvalidLayout("折弯退距使孔槽轮廓相切")
    return clipped, near_bend


def joining_intervals(poly, anchor, axis, inward, extent, overlap):
    test = anchor + inward * (overlap / 2)
    section = poly.intersection(LineString((test + extent[0] * axis, test + extent[1] * axis)))
    lines = (section,) if section.geom_type == "LineString" else getattr(section, "geoms", ())
    return [(float(min(values)), float(max(values))) for seg in lines
            if seg.geom_type == "LineString" and seg.length > JOIN_TOL_MM
            for values in [(np.array(seg.coords) - test) @ axis]]


def curve_centerlines(panel, skin, matrix, offset):
    if not panel.bend:
        return []
    left, _, right, _ = skin.polygon.bounds
    section = skin.polygon.intersection(LineString([(left, 0), (right, 0)]))
    segments = [section] if section.geom_type == "LineString" else getattr(section, "geoms", [])
    if matrix is None:
        matrix, offset = np.eye(2), np.zeros(2)
    return [(matrix @ np.array(segment.coords[0]) + offset, matrix @ np.array(segment.coords[-1]) + offset)
            for segment in segments if segment.geom_type == "LineString" and segment.length > JOIN_TOL_MM]


def trace_openings(polygon, source_holes, panels, placements, trial_edges):
    """Match original inner wires first. Trace new loops against untrimmed STEP skins."""
    remaining = list(source_holes)
    traced = []
    boundaries = None
    for ring in polygon.interiors:
        hole = Polygon(ring)
        original = next((h for h in remaining if abs(h.area - hole.area) < max(.001, h.length * 1e-6)
                         and h.boundary.hausdorff_distance(ring) < 2e-5), None)
        if original is not None:
            remaining.remove(original)
            traced.append({"kind": "source"})
            continue
        if boundaries is None:
            boundaries = [(i, skin.index, mapped_polygon(skin.polygon, mat, shift).exterior.buffer(2e-5))
                          for i, (skin, mat, shift) in placements.items()]
        edges = [(i, face, ring.intersection(band)) for i, face, band in boundaries if band.intersects(ring)]
        faces = [face for _, face, edge in edges if edge.length > .001]
        missing = ring.difference(unary_union([edge for _, _, edge in edges])).length
        allowance = max(.0001, ring.length * 1e-6)
        kind = "unresolved"
        if missing <= allowance and len(faces) > 1 and any(
                panels[i].bend and edge.length > .001 for i, _, edge in edges):
            kind = "across_bend"
        elif missing > allowance and any(ring.intersection(edge.buffer(2e-5)).length > .001
                                         for edge in trial_edges):
            kind = "trial_join"
        traced.append({"kind": kind, "faceIndices": faces, "areaMm2": round(hole.area, 6),
                       "sourceBoundaryFraction": round(1 - missing / ring.length, 6)})
    if remaining:
        raise InvalidLayout("原孔槽未在试算图中逐一匹配")
    return traced


def layout(panels, joins, root, root_skin, thickness, k_factor):
    adjacency = defaultdict(list)
    for join in joins:
        for node in join.panels:
            adjacency[node].append(join)
    placements = {root: (root_skin, np.eye(2), np.zeros(2))}
    trims = defaultdict(list)
    bridges, marks, post_form = [], defaultdict(list), []
    pending = deque([root])
    while pending:
        i = pending.popleft()
        parent, rotation, shift = placements[i]
        for join in adjacency[i]:
            j = next(k for k in join.panels if k != i)
            if j in placements:
                continue
            parent_pos = join.panels.index(i)
            selected = next(side for side in join.sides if side[parent_pos] == parent.index)
            side, other, edges = selected if parent_pos == 0 else (selected[1], selected[0], selected[2])
            opposite = next(s[2] for s in join.sides if s[parent_pos] != side)
            child = panels[j].skin(other)
            child_edges = edges
            if join.hem_offsets is not None:
                offset = join.hem_offsets[selected[0]]
                child_edges = [(p + offset, q + offset) for p, q in edges]
                if parent_pos == 1:
                    edges, child_edges = child_edges, edges
            p, axis, inward = projected_line(parent, edges)
            q, child_axis, child_inward = projected_line(child, child_edges)
            x, y = rotation @ axis, rotation @ inward
            origin = rotation @ p + shift
            extents = [tuple(sorted((parent.project(v) - p) @ axis for v in segment)) for segment in edges]
            allowance, first, second = 0.0, 0.0, 0.0
            if join.hem_offsets is not None:
                allowance = math.pi * k_factor * thickness
            elif join.angle:
                setback = math.tan(join.angle / 2)
                radius = thickness
                side_difference = float((parent.project(opposite[0][0]) - p) @ inward)
                if abs(abs(side_difference) - thickness * setback) > JOIN_TOL_MM:
                    raise InvalidLayout("两侧尖角边未达到等厚折弯关系")
                cut = (radius + (thickness if side_difference > 0 else 0)) * setback
                allowance = join.angle * (radius + k_factor * thickness)
                first = second = cut
                trims[i].append((origin, x, y, first, extents))
            child_rotation = np.outer(x, child_axis) - np.outer(y, child_inward)
            opposite_origin = origin + (first + second - allowance) * y
            placements[j] = (child, child_rotation, opposite_origin - child_rotation @ q)
            pending.append(j)
            if join.angle and join.hem_offsets is None:
                trims[j].append((opposite_origin, x, -y, second, extents))
            # The opposite skin can end before this one at a trim. Use only verified shared spans.
            other_extents = ([tuple(sorted((parent.project(v) - p) @ axis for v in segment)) for segment in opposite]
                             if join.angle and join.hem_offsets is None else extents)
            extents = [(max(lo, a), min(hi, b)) for lo, hi in extents for a, b in other_extents
                       if min(hi, b) - max(lo, a) > JOIN_TOL_MM]
            bridges.append((i, j, origin + first * y, x, y, allowance, extents, join))

    polygons = {}
    for i, (skin, mat, shift) in placements.items():
        polygon = mapped_polygon(skin.polygon, mat, shift)
        for trim in trims[i]:
            polygon, near_bend = clip_panel(polygon, *trim)
            post_form.extend(near_bend)
        polygons[i] = polygon
    stock = list(polygons.values())
    overlap_budget = 0.02
    for i, j, anchor, axis, inward, allowance, extents, join in bridges:
        overlap = 2 * CHORD_MM if panels[i].transition or panels[j].transition else UNION_OVERLAP_MM
        overlap_budget += join.length * (2 * overlap + 0.001)
        common = []
        for extent in extents:
            a = joining_intervals(polygons[i], anchor, axis, inward, extent, overlap)
            b = joining_intervals(polygons[j], anchor - allowance * inward, axis, -inward, extent, overlap)
            common.extend((max(p, r), min(q, s)) for p, q in a for r, s in b if min(q, s) - max(p, r) > JOIN_TOL_MM)
        if sum(hi - lo for lo, hi in common) < max(JOIN_TOL_MM, join.length * 0.80):
            raise InvalidLayout("展开后接边交集不足")
        for lo, hi in common:
            p, q = anchor + axis * lo, anchor + axis * hi
            delta = overlap * inward
            width = allowance * inward
            stock.append(Polygon([p + delta, q + delta, q - width - delta, p - width - delta]))
            if join.angle:
                marks["REF_BEND"].append((p - width / 2, q - width / 2))
            elif panels[i].transition or panels[j].transition:
                marks["REF_TRANSITION"].append((p, q))
    result = unary_union(stock)
    if result.geom_type != "Polygon" or not result.is_valid:
        raise InvalidLayout("展开后存在断开的坯料")
    if sum(p.area for p in stock) - result.area > overlap_budget:
        raise InvalidLayout("展开后板面重叠")
    for p in polygons.values():
        if any(result.intersection(Polygon(hole)).area > 0.02 for hole in p.interiors):
            raise InvalidLayout("展开后有源孔槽被覆盖")
    # Remove only negligible holes introduced by the numerical union.
    source_holes = [Polygon(r) for p in polygons.values() for r in p.interiors]
    kept_holes = []
    for ring in result.interiors:
        hole = Polygon(ring)
        a, b, c, d = hole.bounds
        measured = any(s.covers(hole.representative_point()) for s in source_holes)
        if measured or (hole.area > 1e-5 and min(c - a, d - b) > 1.1 * JOIN_TOL_MM):
            kept_holes.append(ring)
    result = Polygon(result.exterior, kept_holes).simplify(1e-6, preserve_topology=True)
    # Resolve floating-point slivers before shifting to DXF coordinates.
    # A valid return edge can otherwise land on top of another after translation.
    snapped = set_precision(result, 1e-7)
    if (snapped.geom_type != "Polygon" or snapped.is_empty or not snapped.is_valid
            or len(snapped.interiors) != len(result.interiors)
            or result.symmetric_difference(snapped).area > max(.001, result.length * 1e-7)):
        raise InvalidLayout("统一输出精度后轮廓或孔槽发生变化")
    result = snapped
    for i, (skin, matrix, offset) in placements.items():
        marks["REF_BEND"].extend(curve_centerlines(panels[i], skin, matrix, offset))
    trial_edges = [p.exterior for p in stock[len(polygons):]]
    trial_edges.extend(polygons[i].exterior for i in trims if trims[i])
    audit = trace_openings(result, source_holes, panels, placements, trial_edges)
    return result, marks, post_form, placements, audit


def spanning_tree(joins, panel_count):
    parents = list(range(panel_count))

    def root(i):
        while i != parents[i]:
            i = parents[i]
        return i

    kept, seams = [], []
    for join in sorted(joins, key=lambda j: (bool(j.angle and j.hem_offsets is None), -j.length)):
        a, b = map(root, join.panels)
        if a != b:
            parents[b] = a
            kept.append(join)
        else:
            seams.append(join)
    return kept, seams


def largest_skin(panel):
    return max(panel.skins, key=lambda skin: (len(skin.polygon.interiors), skin.polygon.area))


def try_development(panels, joins, indices, thickness, k_factor):
    root = max(indices, key=lambda i: largest_skin(panels[i]).polygon.area)
    best, reason = None, None
    source_holes = sum(len(largest_skin(panels[i]).polygon.interiors) for i in indices)
    nominal_area = sum(sum(s.polygon.area for s in panels[i].skins) / 2 for i in indices)
    sharp_delta = sum((j.angle * (1 + k_factor) - 3 * math.tan(j.angle / 2)) * thickness * j.length
                      for j in joins if j.angle and j.hem_offsets is None)
    hem_area = sum(math.pi * k_factor * thickness * j.length for j in joins if j.hem_offsets is not None)
    expected_area = nominal_area + sharp_delta + hem_area
    for skin in sorted(panels[root].skins, key=lambda s: (-len(s.polygon.interiors), -s.polygon.area)):
        try:
            candidate = layout(panels, joins, root, skin, thickness, k_factor)
            if len(candidate[3]) != len(indices):
                raise InvalidLayout("可验证接边无法连通整组板面")
            if sum(item["kind"] == "source" for item in candidate[4]) + len(candidate[2]) < source_holes:
                raise InvalidLayout("展开未保留两侧可辨的孔槽")
            net_area = candidate[0].area - sum(h.area for h in candidate[2])
            if abs(net_area - expected_area) > max(0.5, expected_area * 0.07):
                raise InvalidLayout("接边展开后的净面积偏离源板面与折弯余量")
            if best is None or len(candidate[2]) < len(best[2]):
                best = candidate
                if not best[2]:
                    break
        except InvalidLayout as exc:
            reason = str(exc)
        except (GEOSException, RuntimeError):
            reason = "几何运算未能验证这一组接边"
    return best, reason


def develop_sections(panels, joins, thickness, k_factor):
    groups = {}
    for i, panel in enumerate(panels):
        skin = largest_skin(panel)
        marks = {"REF_BEND": curve_centerlines(panel, skin, None, None)}
        groups[i] = (frozenset((i,)), [], (skin.polygon, marks, [], {i: (skin, None, None)},
                                                       [{"kind": "source"} for _ in skin.polygon.interiors]))
    for join in joins:
        i, j = join.panels
        left, right = groups[i], groups[j]
        if left is right:
            continue
        indices = left[0] | right[0]
        connections = [*left[1], *right[1], join]
        candidate, _ = try_development(panels, connections, indices, thickness, k_factor)
        if candidate is not None:
            updated = (indices, connections, candidate)
            for k in indices:
                groups[k] = updated
    return groups


def seam_evidence(panels, seams):
    return [{"panels": [panels[i].label for i in j.panels], "lengthMm": round(j.length, 3)} for j in seams]


def mark_seams(marks, joins, placements):
    for join in joins:
        for pos, index in enumerate(join.panels):
            if index not in placements:
                continue
            skin, matrix, offset = placements[index]
            if matrix is None:
                matrix, offset = np.eye(2), np.zeros(2)
            side = next((s for s in join.sides if s[pos] == skin.index), None)
            if side is None:
                continue
            for p, q in side[2]:
                shift = join.hem_offsets[side[0]] if pos == 1 and join.hem_offsets is not None else np.zeros(3)
                marks.setdefault("REF_SEAM", []).append((matrix @ skin.project(p + shift) + offset,
                                                         matrix @ skin.project(q + shift) + offset))


def mark_seam_parameters(bends, seam_list):
    released = {" / ".join(seam["panels"]) for seam in seam_list}
    for bend in bends:
        if bend["label"] in released:
            bend["proposedSeam"] = True


def other_skin_details(panels, placements):
    details = []
    for i, (skin, rotation, shift) in placements.items():
        mate = next(s for s in panels[i].skins if s.index != skin.index)
        if mate.lift is None:
            continue
        visible = [Polygon(ring) for ring in skin.polygon.interiors]
        for ring in mate.polygon.interiors:
            profile = Polygon([skin.project(mate.lift(p)) for p in ring.coords])
            if all(profile.centroid.distance(h.centroid) >= 0.2 for h in visible):
                details.append(mapped_polygon(profile, rotation, shift) if rotation is not None else profile)
    return details


def reference_layout(api, shape, signature, info, k_factor, compound):
    thickness = info["thicknessMm"]
    panels, omitted = [], 0
    for i, pair in enumerate(info.get("flange_pairs", ()), 1):
        if sum(face["area"] for face in pair) / 2 < 2 * thickness ** 2:
            continue
        try:
            panels.append(Panel(tuple(planar_skin(api, p) for p in pair), f"平面 {i}"))
        except (api.BlankingError, InvalidLayout, RuntimeError):
            omitted += 1
    for inner, outer in measured_bends(api, signature, thickness):
        try:
            radius = inner["radius"] + k_factor * thickness
            skins = tuple(cylinder_skin(api, c, radius) for c in (inner, outer))
            metadata = bend_parameters(inner["angle"], inner["radius"], thickness, k_factor, "STEP 圆柱面")
            metadata["axialSpansMm"] = [round(c["height"], 3) for c in (inner, outer)]
            panels.append(Panel(skins, f"圆弧 {len(panels) + 1}", metadata))
        except (InvalidLayout, RuntimeError):
            omitted += 1
    nominal_area = signature.volume / thickness
    if not panels or nominal_area <= 0:
        return None
    if compound:
        # Keep the large datum faces for press layout. Volume can bound material usage, not its perimeter.
        panels = [panel for panel in panels if panel.bend is None and
                  max(s.polygon.area for s in panel.skins) >= 0.03 * nominal_area]
        if not panels:
            return None
    if not compound:
        panels.extend(developable_panels(api, signature, thickness))
    joins = straight_joins(api, shape, signature, panels)
    if not compound:
        joins.extend(closed_hem_joins(api, shape, signature, panels, thickness, info.get("unmatched_bends", ())))
    kept, seams = spanning_tree(joins, len(panels))
    coverage = sum(sum(s.polygon.area for s in panel.skins) / 2 for panel in panels) / nominal_area
    bends = [dict(panel.bend, label=panel.label) for panel in panels if panel.bend is not None]
    if not compound:
        for join in joins:
            label = " / ".join(panels[i].label for i in join.panels)
            if join.hem_offsets is not None:
                bends.append({"label": label, "angleDeg": 180, "innerRadiusMm": 0,
                              "outerRadiusMm": thickness, "allowanceMm": round(math.pi * k_factor * thickness, 4),
                              "deductionMm": None, "radiusSource": "STEP 闭合压边", "spanMm": round(join.length, 3)})
            elif join.angle:
                bends.append(dict(bend_parameters(join.angle, thickness, thickness, k_factor, "试算 R=t"), label=label))
    transitions = [dict(panel.transition, label=panel.label) for panel in panels if panel.transition]
    assumptions = [f"板厚 {thickness:g} mm。试算中性层 K={k_factor:g}。边界按 0.02 mm 弦差采样。"]
    if not compound and any(join.angle and join.hem_offsets is None for join in joins):
        assumptions.append(f"源尖角试算内 R={thickness:g} mm。扣除按外侧虚拟交线计算，待同材质与模具首件复核。")
    if any(join.hem_offsets is not None for join in joins):
        assumptions.append("闭合 180° 压边按实测外 R 和零内隙识别。压边展开量按中性层试算，实际扣除以压平首件为准。")
    if any(panel.bend for panel in panels):
        assumptions.append("圆弧按 STEP 实测内 R 展开。圆弧两侧轴向边界有差异时，参考图采用标明的一侧轮廓。")
    if transitions:
        error = max(transition["meshEdgeErrorMm"] for transition in transitions)
        assumptions.append(f"变曲率过渡按两面中面试展，网格边长最大偏差 {error:g} mm。过渡未套用固定内 R 或固定扣除。")
    layout_error = None
    if not compound and not omitted and 0.96 <= coverage <= 1.04 and len(kept) == len(panels) - 1:
        candidate, layout_error = try_development(panels, kept, range(len(panels)), thickness, k_factor)
        if candidate is not None:
            polygon, bend_marks, post_form, placements, audit = candidate
            if 0.90 <= polygon.area / nominal_area <= 1.08:
                label = "开缝试算展开" if seams else "整件试算展开"
                if seams:
                    assumptions.append("闭环沿试算开缝表所列的原连接边断开，按零缝宽画理论边线。拼接及修边余量待确认。")
                    mark_seams(bend_marks, seams, placements)
                if post_form:
                    assumptions.append(f"{len(post_form)} 处原孔槽进入试算折弯区，标在折后加工层并保留原轮廓。")
                assumptions.append("角位按展开几何交集形成。端部释放与修边量待首件确认。")
                seam_list = seam_evidence(panels, seams)
                mark_seam_parameters(bends, seam_list)
                return {"kind": "whole", "openingAudit": audit, "label": label, "assumptions": assumptions, "bends": bends,
                        "seams": seam_list,
                        "panels": [{"panel": panels[i].label, "faceIndex": p[0].index}
                                   for i, p in sorted(placements.items())],
                        "transitions": transitions,
                        "drawings": [(polygon, bend_marks, post_form, label, other_skin_details(panels, placements))],
                        "profileCoverage": round(coverage, 4), "netAreaEstimateMm2": round(nominal_area, 3)}
            layout_error = "展开面积与体积折算偏差过大"
    groups = develop_sections(panels, [] if compound else kept, thickness, k_factor)
    sections = [group for i, group in sorted(groups.items()) if i == min(group[0])]
    seams = [join for join in joins if groups[join.panels[0]] is not groups[join.panels[1]]]
    if compound:
        label = "冲压定位面参考"
        assumptions.append(f"复合曲率成形。等厚净料面积约 {nominal_area:.1f} mm²（成品体积/板厚）。"
                           "坯料外轮廓、压料边、材料拉伸及修边量缺同版坯料或成形记录。")
    else:
        label = "分段试算展开"
        assumptions.append("各段由可校验的接边展开并独立排布。分片处沿原共边标注，"
                           "试算缝宽为零，拼接和修边余量待确认。")
        if layout_error:
            assumptions.append(f"整件试算未通过：{layout_error}。")
        if coverage < 0.96 or omitted:
            assumptions.append("几何中未匹配的过渡面和修边未计入本图。")
        post_count = sum(len(g[2][2]) for g in sections)
        if post_count:
            assumptions.append(f"{post_count} 处原孔槽进入试算折弯区，标在折后加工层并保留原轮廓。")

    fragments, sources, audit = [], [], []
    gap = max(5, thickness * 3)
    width = max(group[2][0].bounds[2] - group[2][0].bounds[0] for group in sections)
    cursor_x, cursor_y, row_height = 0.0, 0.0, 0.0
    for i, (indices, _, (polygon, marks, post_form, placements, trace)) in enumerate(sections, 1):
        audit.extend(trace)
        a, b, c, d = polygon.bounds
        if cursor_x + c - a > width * 1.65:
            cursor_x = 0.0
            cursor_y += row_height + 2 * gap
            row_height = 0.0
        shift = np.array([cursor_x - a, cursor_y - b])
        section = panels[next(iter(indices))].label if len(indices) == 1 else f"分段 {i}"
        if not compound:
            mark_seams(marks, seams, placements)
        fragments.append((translate(polygon, *shift),
                          {layer: [(p + shift, q + shift) for p, q in lines] for layer, lines in marks.items()},
                          [translate(hole, *shift) for hole in post_form], section,
                          [translate(hole, *shift) for hole in other_skin_details(panels, placements)]))
        sources.extend({"panel": panels[k].label, "faceIndex": skin[0].index, "section": section}
                       for k, skin in sorted(placements.items()))
        cursor_x += c - a + gap
        row_height = max(row_height, d - b)
    seam_list = [] if compound else seam_evidence(panels, seams)
    mark_seam_parameters(bends, seam_list)
    return {"kind": "forming" if compound else "sections", "label": label, "assumptions": assumptions,
            "bends": bends, "seams": seam_list,
            "drawings": fragments, "panels": sources, "openingAudit": audit,
            "transitions": transitions,
            "profileCoverage": round(coverage, 4), "netAreaEstimateMm2": round(nominal_area, 3)}


def write_reference(api, dxf_path, svg_path, reference, part_id, name, thickness, quantity):
    drawings = reference.pop("drawings")
    title = f"{part_id} {name} | {reference['label']} | T={thickness:g} mm ×{quantity}"
    details = sum(len(drawing[4]) for drawing in drawings)
    if details:
        reference["assumptions"].append(f"{details} 处另侧可见孔槽标在参考细节层，贯穿及加工方式待核对。")
    x0 = min(p.bounds[0] for p, _, _, _, _ in drawings)
    y0 = min(p.bounds[1] for p, _, _, _, _ in drawings)
    w = max(p.bounds[2] for p, _, _, _, _ in drawings) - x0
    h = max(p.bounds[3] for p, _, _, _, _ in drawings) - y0
    notes = ["参考下料，仅供试制核对 / REFERENCE ONLY", title,
             f"1:1 · 图形总范围 {w:.3f} × {h:.3f} mm", *reference["assumptions"]]
    if any(marks.get("REF_BEND") for _, marks, _, _, _ in drawings):
        notes.append("蓝色虚线为折弯或圆弧中线。")
    if reference["seams"]:
        notes.append("紫色点划线为参考开缝边。")
    if reference["transitions"]:
        notes.append("灰色点线为变曲率过渡边。")
    for bend in reference["bends"]:
        deduction = bend["deductionMm"]
        notes.append(f"{bend['label']}  {bend['angleDeg']:g}°  Ri={bend['innerRadiusMm']:g} "
                     f"BA={bend['allowanceMm']:g} mm  "
                     + (f"BD={deduction:g} mm  " if deduction is not None else "") + bend["radiusSource"]
                     + (" · 按试算开缝" if bend.get("proposedSeam") else ""))
    for seam in reference["seams"]:
        notes.append(f"试算开缝  {' / '.join(seam['panels'])}  原连接长 {seam['lengthMm']:g} mm")
    reference["widthMm"], reference["heightMm"] = round(w, 3), round(h, 3)
    reference["outlineCount"] = len(drawings)
    audit = iter(reference["openingAudit"])
    reference["holeCount"] = sum(item["kind"] == "source" for item in reference["openingAudit"])
    reference["postFormCount"] = sum(len(holes) for _, _, holes, _, _ in drawings)
    reference["otherSkinDetailCount"] = details
    reference["drawingAreaMm2"] = round(sum(poly.area for poly, _, _, _, _ in drawings), 3)
    doc = ezdxf.new("R2010", units=4)
    for layer, color in (("REF_OUTLINE", 7), ("REF_HOLE", 3), ("REF_CROSS_BEND", 5),
                         ("REF_JOIN_GAP", 30), ("REF_UNRESOLVED", 1), ("REF_BEND", 4), ("REF_POSTFORM", 6),
                         ("REF_SIDE_DETAIL", 30), ("REF_NOTE", 6), ("REF_SEAM", 200), ("REF_TRANSITION", 8)):
        doc.layers.new(layer, dxfattribs={"color": color})
    msp = doc.modelspace()
    text_height = max(2.5, min(18, max(w, h) / 60))
    for i, line in enumerate(notes):
        msp.add_text(line, height=text_height, dxfattribs={"layer": "REF_NOTE",
                     "insert": (0, h + (len(notes) - i + 1) * text_height * 1.5)})
    svg = []
    for poly, marks, post_form, label, other_skin in drawings:
        poly = orient(translate(poly, -x0, -y0))
        contours = [(poly.exterior, "REF_OUTLINE", "#162f47")]
        for hole in poly.interiors:
            record = next(audit)
            layer, ink = {"source": ("REF_HOLE", "#087969"), "across_bend": ("REF_CROSS_BEND", "#2942b5"),
                          "trial_join": ("REF_JOIN_GAP", "#be6512"), "unresolved": ("REF_UNRESOLVED", "#ac2331")
                          }[record["kind"]]
            if record["kind"] != "source":
                record["boundsMm"] = [round(v, 5) for v in hole.bounds]
                record["section"] = label
            contours.append((hole, layer, ink))
        contours.extend((translate(hole, -x0, -y0).exterior, "REF_POSTFORM", "#b33b31") for hole in post_form)
        contours.extend((translate(hole, -x0, -y0).exterior, "REF_SIDE_DETAIL", "#9b5a13") for hole in other_skin)
        for ring, layer, color in contours:
            msp.add_lwpolyline(ring.coords[:-1], close=True, dxfattribs={"layer": layer})
            pts = " ".join(f"{x:.5f},{h - y:.5f}" for x, y in ring.coords[:-1])
            dash = ' stroke-dasharray="3 2"' if layer in ("REF_POSTFORM", "REF_SIDE_DETAIL", "REF_JOIN_GAP", "REF_UNRESOLVED") else ""
            svg.append(f'<polygon points="{pts}" stroke="{color}" fill="none"{dash}/>')
        mark_styles = {"REF_BEND": ("#2b6aad", "5 3"), "REF_SEAM": ("#8638a2", "10 3 2 3"),
                       "REF_TRANSITION": ("#6c7585", "2 3")}
        for layer, lines in marks.items():
            color, dash = mark_styles[layer]
            for a, b in lines:
                xa, ya = a - [x0, y0]
                xb, yb = b - [x0, y0]
                msp.add_line((xa, ya), (xb, yb), dxfattribs={"layer": layer})
                svg.append(f'<line x1="{xa:.5f}" y1="{h - ya:.5f}" x2="{xb:.5f}" y2="{h - yb:.5f}" '
                           f'stroke="{color}" stroke-dasharray="{dash}"/>')
        if len(drawings) > 1:
            x, y = poly.representative_point().coords[0]
            msp.add_text(label, height=text_height, dxfattribs={"layer": "REF_NOTE", "insert": (x, y)})
            svg.append(f'<text x="{x:.5f}" y="{h - y:.5f}" fill="#b33b31" stroke="none" '
                       f'font-size="{text_height:g}">{api._svg_escape(label)}</text>')
    dxf_path.parent.mkdir(parents=True, exist_ok=True)
    doc.saveas(dxf_path)
    draw_font = max(text_height, w / 105)
    header = (len(notes) + 2.5) * draw_font * 1.4
    view_width = max(w * 1.02, max(len(line) for line in notes) * draw_font * 0.91)
    text = "".join(f'<text x="0" y="{-(len(notes) - i + .5) * draw_font * 1.4:.5f}" '
                   f'font-size="{draw_font:g}" fill="{"#a82d26" if i == 0 else "#263b4b"}">'
                   f'{api._svg_escape(line)}</text>' for i, line in enumerate(notes))
    svg_path.write_text(f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="{-draw_font:.6f} {-header:.6f} '
                        f'{view_width + 2 * draw_font:.6f} {h + header + draw_font:.6f}" '
                        'font-family="system-ui, sans-serif" style="background:white">'
                        f'{text}<g stroke-width="{max(0.18, max(w,h)/1300):g}">{"".join(svg)}</g></svg>',
                        encoding="utf-8")
