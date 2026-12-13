"""Recognize material, openings and sections from the delivered B-rep."""

from itertools import chain

import numpy as np
from PIL import Image, ImageDraw, ImageFont
from OCP.BRepAdaptor import BRepAdaptor_Surface
from OCP.Bnd import Bnd_OBB
from OCP.BRepAlgoAPI import BRepAlgoAPI_Section
from OCP.BRepBndLib import BRepBndLib
from OCP.IntCurveSurface import IntCurveSurface_Tangent
from OCP.IntCurvesFace import IntCurvesFace_ShapeIntersector
from OCP.gp import gp_Dir, gp_Lin, gp_Pln, gp_Pnt
import cadquery as cq


REQUIRED_FAMILIES = {
    "open_enclosure": {"open_enclosure"},
    "hollow": {"open_enclosure", "enclosed_void", "tube"},
    "through_passage": {"tube", "through_bore"},
}


def frame_for(shape, box):
    center = np.array(box.center.toTuple())
    size = np.array([box.xlen, box.ylen, box.zlen])
    axes = np.eye(3)
    obb = Bnd_OBB()
    BRepBndLib.AddOBB_s(shape.wrapped, obb, True, False, False)
    if not obb.IsVoid():
        lengths = 2 * np.array([obb.XHSize(), obb.YHSize(), obb.ZHSize()])
        if min(lengths) > 0 and np.prod(lengths) < .99 * np.prod(size):
            center = np.array(obb.Center().Coord())
            axes = np.array([direction.Coord() for direction in
                             (obb.XDirection(), obb.YDirection(), obb.ZDirection())])
            size = lengths
    return center, axes, size


def walls_at(intersector, point, axes, reach):
    """Use exact face intersections. A tangent hit alone supplies no wall."""
    origin = gp_Pnt(*point)
    near = np.zeros((3, 2))
    thickness = np.zeros((3, 2))
    for i, axis in enumerate(axes):
        intersector.Perform(gp_Lin(origin, gp_Dir(*axis)), -reach, reach)
        if not intersector.IsDone():
            return None
        crossings = sorted({round(intersector.WParameter(k), 6)
                            for k in range(1, intersector.NbPnt() + 1)
                            if intersector.Transition(k) != IntCurveSurface_Tangent})
        for j, sign in enumerate((-1, 1)):
            hits = sorted(value * sign for value in crossings if value * sign > 1e-6)
            if len(hits) >= 2:
                near[i, j] = hits[0]
                thickness[i, j] = hits[1] - hits[0]
    return near, thickness


def sheet_faces(solid, faces, size):
    """Find overlapping planar skins using a point in the actual material."""
    thin = min(sorted(size)[1] * .18, max(size) * .08)
    major = [(face, face.Center(), face.normalAt(), face.Area())
             for face in faces if face.geomType() == "PLANE"]
    major.sort(key=lambda row: row[-1], reverse=True)
    major = major[:12]
    for outer, center, normal, area in major:
        for inner, inner_center, opposite, other_area in major:
            gap = (center - inner_center).dot(normal)
            if not 1e-5 < gap <= thin or other_area < area * .2 or normal.dot(opposite) > -1 + 1e-8:
                continue
            points = [center, *(v.Center() * .9 + center * .1 for v in outer.Vertices()[:8])]
            for point in points:
                inner_point = point - normal * gap
                if (outer.distance(cq.Vertex.makeVertex(*point.toTuple())) <= 1e-5
                        and inner.distance(cq.Vertex.makeVertex(*inner_point.toTuple())) <= 1e-5
                        and solid.isInside(point - normal * (gap / 2), 1e-6)):
                    return gap, np.array(normal.toTuple())
    return None


def feature_points(faces, center, axes, size):
    """Look inside off-center recesses and bores using their own face geometry."""
    floors, bores = [], []
    for face in faces:
        kind = face.geomType()
        if kind == "CYLINDER":
            cylinder = BRepAdaptor_Surface(face.wrapped).Cylinder()
            origin = np.array(cylinder.Location().Coord())
            axis = np.array(cylinder.Axis().Direction().Coord())
            midpoint = np.array(face.Center().toTuple())
            bores.append((face.Area(), origin + axis * ((midpoint - origin) @ axis)))
        elif kind == "PLANE":
            point = np.array(face.Center().toTuple())
            normal = np.array(face.normalAt().toTuple())
            axis = int(np.argmax(np.abs(axes @ normal)))
            if abs(normal @ axes[axis]) < .999:
                continue
            space = size[axis] / 2 - (point - center) @ normal
            if 1e-4 < space < size[axis] - 1e-4:
                floors.append((face.Area(), point + normal * space / 2))
    for candidates in (floors, bores):
        candidates.sort(key=lambda row: row[0], reverse=True)
        yield from (point for _, point in candidates[:8])


def cavity_at(shape, solids, faces, center, axes, size, fill, requirement):
    """Verify wall pairs and free-space extents at candidate interior points."""
    intersector = IntCurvesFace_ShapeIntersector()
    intersector.Load(shape.wrapped, 1e-7)
    reach = 2 * float(np.linalg.norm(size))
    void_centers = [np.array(shell.BoundingBox().center.toTuple()) for solid in solids
                    for shell in solid.Shells()[1:]]
    points = [center, *void_centers]
    if requirement or fill < .62:
        points.extend(center + axis * length * sign * .22
                      for axis, length in zip(axes, size) for sign in (-1, 1))
    best = None
    accepted = REQUIRED_FAMILIES.get(requirement, {"open_enclosure", "enclosed_void", "tube"})
    candidates = chain(points, feature_points(faces, center, axes, size))
    for point in candidates:
        if any(solid.isInside(cq.Vector(*point), 1e-7) for solid in solids):
            continue
        walls = walls_at(intersector, point, axes, reach)
        if walls is None:
            continue
        near, thickness = walls
        opened = np.argwhere(near == 0)
        pairs = np.flatnonzero(np.all(near > 0, axis=1))
        span = near.sum(axis=1)
        broad = len(pairs) >= 2 and np.all(span[pairs] >= size[pairs] * .52)
        thin = bool(np.all(thickness <= size[:, None] * .25))
        opening = None
        if len(opened) == 1 and len(pairs) == 2:
            family = "open_enclosure" if broad and thin and fill < .67 else "pocket"
            axis, sign = opened[0]
            opening = axes[axis] * (1 if sign else -1)
        elif len(pairs) == 2 and len(opened) == 2 and opened[0, 0] == opened[1, 0]:
            family = "tube" if broad and fill < .73 else "through_bore"
            opening = axes[opened[0, 0]]
        elif len(pairs) == 3:
            family = "enclosed_void"
        else:
            continue
        if opening is not None:
            transverse = list(pairs)
            right = axes[max(transverse, key=lambda i: size[i])]
            vertical = opening
        else:
            order = np.argsort(span)
            right, vertical = axes[order[-1]], axes[order[0]]
        profile = {
            "family": family,
            "wallDirections": int(np.count_nonzero(near)),
            "clearSpansMm": [round(float(span[i]), 3) for i in pairs],
        }
        if opening is not None:
            profile["openingDirection"] = np.round(opening, 6).tolist()
        result = profile, point, right, vertical, opening
        if family in accepted:
            return result
        if best is None or (family == "enclosed_void" and best[0]["family"] == "pocket"):
            best = result
    return best


def inspect_structure(shape, solids, box, volume, requirement):
    # Detailed analysis is bounded for assemblies with many or highly patterned parts.
    if len(solids) > (32 if requirement else 16):
        return {"family": "assembly", "detail": "limited"}, None
    faces = shape.Faces()
    if len(faces) > (2400 if requirement else 650):
        return {"family": "assembly" if len(solids) > 1 else "unclassified", "detail": "limited"}, None
    center, axes, size = frame_for(shape, box)
    fill = volume / float(np.prod(size))
    sheet = None
    smallest, width, length = sorted(size)
    if not requirement and len(solids) == 1 and smallest < .18 * width:
        sheet = sheet_faces(solids[0], faces, size)
        if sheet and abs(smallest - sheet[0]) <= max(.02, sheet[0] * .01):
            return {"family": "flat_plate", "skinThicknessMm": round(sheet[0], 4),
                    "materialFillRatio": round(fill, 4)}, None
    cavity = cavity_at(shape, solids, faces, center, axes, size, fill, requirement)
    if cavity:
        profile, point, right, vertical, opening = cavity
        section = point, right, vertical, opening
    elif len(solids) > 1:
        profile, section = {"family": "assembly"}, None
    else:
        sheet = sheet or sheet_faces(solids[0], faces, size)
        section = None
        if sheet:
            gap, normal = sheet
            axis = int(np.argmax(np.abs(axes @ normal)))
            if abs(axes[axis] @ normal) > .999 and abs(size[axis] - gap) <= max(.02, gap * .01):
                family = "flat_plate"
            else:
                family = "open_section" if fill < .45 and width < .42 * length else "folded_sheet"
                walls = [(face.Area(), np.array(face.normalAt().toTuple())) for face in faces
                         if face.geomType() == "PLANE" and abs(face.normalAt().toTuple() @ normal) < .15]
                right = (max(walls, key=lambda item: item[0])[1] if walls else
                         min((u for u in axes if abs(u @ normal) < .9), key=lambda u: abs(u @ axes.T) @ size))
                right = right - normal * (right @ normal)
                section = center, right / np.linalg.norm(right), normal, None
            profile = {"family": family, "skinThicknessMm": round(gap, 4)}
        else:
            areas = [(face.geomType(), face.Area()) for face in faces]
            cylindrical = sum(area for kind, area in areas if kind == "CYLINDER")
            profile = {"family": "round_solid" if cylindrical > .55 * sum(area for _, area in areas)
                       else "solid_form"}
    profile["materialFillRatio"] = round(fill, 4)
    return profile, section


def fit(points, width, height, offset):
    flat = points.reshape(-1, 2)
    lo, hi = flat.min(axis=0), flat.max(axis=0)
    scale = min((width - 60) / max(hi[0] - lo[0], 1e-6),
                (height - 98) / max(hi[1] - lo[1], 1e-6))
    return lambda data: np.rint((data - (lo + hi) / 2) * scale +
                                [offset + width / 2, height / 2 + 15]).astype(int)


def render_section(shape, section, mesh, file):
    point, right, vertical, opening = section
    normal = np.cross(right, vertical)
    cut = BRepAlgoAPI_Section(shape.wrapped, gp_Pln(gp_Pnt(*point), gp_Dir(*normal)))
    if not cut.IsDone() or cut.Shape().IsNull():
        return None
    basis = np.stack((right, -vertical), axis=1)
    curves = []
    for edge in cq.Shape.cast(cut.Shape()).Edges():
        if edge.Length() <= 1e-7:
            continue
        points, _ = edge.sample(2 if edge.geomType() == "LINE" else 48)
        curves.append(np.array([v.toTuple() for v in points]) @ basis)
    if not curves:
        return None

    width, height = 640, 500
    image = Image.new("RGB", (width * 2, height), "#f4f8f7")
    draw = ImageDraw.Draw(image)
    try:
        font = ImageFont.truetype("DejaVuSans.ttf", 22)
    except OSError:
        try:
            font = ImageFont.load_default(size=20)
        except TypeError:
            font = ImageFont.load_default()
    draw.line([(width, 22), (width, height - 22)], fill="#aabbb9")
    draw.text((28, 20), "Open-side view" if opening is not None else "Model view",
              font=font, fill="#183c40")
    draw.text((width + 28, 20), "STEP section A-A", font=font, fill="#183c40")
    project = fit(np.concatenate(curves), width, height, width)
    for curve in curves:
        draw.line([tuple(p) for p in project(curve)], fill="#076b64", width=3)

    points, normals, areas = mesh
    if len(points) > 6000:
        keep = np.argpartition(areas, -6000)[-6000:]
        points, normals = points[keep], normals[keep]
    out = opening if opening is not None else normal
    up = np.cross(out, right)
    eye = out + .24 * right + .18 * up
    eye /= np.linalg.norm(eye)
    horizontal = np.cross(up, eye)
    horizontal /= np.linalg.norm(horizontal)
    projection = points @ np.stack((horizontal, -np.cross(eye, horizontal)), axis=1)
    transform = fit(projection, width, height, 0)
    pixels = transform(projection)
    depth = (points @ eye).mean(axis=1)
    split = max(float(np.ptp(depth)), 1e-6)
    intensity = .40 + .30 * np.abs(normals @ eye) + .27 * (depth - depth.min()) / split
    colors = np.rint(intensity[:, None] * [84, 200, 184]).astype(int)
    for i in np.argsort(depth, kind="stable"):
        draw.polygon([tuple(p) for p in pixels[i]], fill=tuple(colors[i]))
    image.save(file, compress_level=3)
    return {"originMm": np.round(point, 4).tolist(), "normal": np.round(normal, 6).tolist()}
