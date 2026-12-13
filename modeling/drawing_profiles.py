"""Dimensioned planar curves shared by the FreeCAD and SOLIDWORKS model builders.

Complex numbers store (x, y) coordinates in millimetres in a sketch plane.
"""
import math
from typing import NamedTuple

EPS = 1e-6


class Line(NamedTuple):
    start: complex
    end: complex


class Arc(NamedTuple):
    start: complex
    middle: complex
    end: complex


class Circle(NamedTuple):
    center: complex
    radius: float


def polygon(points):
    return [Line(a, b) for a, b in zip(points, points[1:] + points[:1])]


def arc(cx, cy, radius, start, end):
    def at(angle):
        return complex(cx + radius * math.cos(angle), cy + radius * math.sin(angle))
    return Arc(at(start), at((start + end) / 2), at(end))


def rounded_rectangle(length, width, radius):
    if 2 * radius >= min(length, width) - EPS:
        raise ValueError('圆角 R 须小于板长、板宽的一半')
    quarter = math.pi / 2
    corners = [
        (length - radius, radius, -quarter, 0),
        (length - radius, width - radius, 0, quarter),
        (radius, width - radius, quarter, 2 * quarter),
        (radius, radius, 2 * quarter, 3 * quarter),
    ]
    curves = [arc(x, y, radius, start, end) for x, y, start, end in corners]
    return [edge for a, b in zip(curves, curves[1:] + curves[:1])
            for edge in (a, Line(a.end, b.start))]


def folded_profile(model):
    thickness = model['thickness']
    bends = model['bends']
    turns = [math.radians(b['angle']) for b in bends]
    if any(abs(turn) < EPS for turn in turns):
        raise ValueError('折弯转角不能为零')
    setbacks = [(b['radius'] + thickness) * math.tan(abs(turn) / 2) for b, turn in zip(bends, turns)]
    lengths = []
    for i, flange in enumerate(model['flanges']):
        length = flange['length']
        if flange['basis'] == 'outside':
            length -= sum(setbacks[j] for j in (i - 1, i) if 0 <= j < len(bends))
        if length <= EPS:
            raise ValueError(f'直段 {i + 1} 的尺寸扣除折弯切点后须大于零')
        lengths.append(length)
    center = complex(0, 0)
    heading = 0
    sides = [[], []]
    flanges = []
    for i, length in enumerate(lengths):
        tangent = complex(math.cos(heading), math.sin(heading))
        normal = complex(-tangent.imag, tangent.real)
        flanges.append((center, tangent, normal, length))
        finish = center + tangent * length
        for side, sign in zip(sides, (-1, 1)):
            offset = normal * (sign * thickness / 2)
            side.append(Line(center + offset, finish + offset))
        center = finish
        if i == len(bends):
            break
        turn = turns[i]
        sign = math.copysign(1, turn)
        middle_radius = bends[i]['radius'] + thickness / 2
        pivot = center + normal * (sign * middle_radius)
        start = heading - sign * math.pi / 2
        for side, offset in zip(sides, (-1, 1)):
            side.append(arc(pivot.real, pivot.imag, middle_radius - sign * offset * thickness / 2, start, start + turn))
        heading += turn
        center = pivot + complex(math.cos(start + turn), math.sin(start + turn)) * middle_radius
    lower, upper = sides
    # A Sketcher wire can join shared endpoints in either direction.
    curves = lower + [Line(lower[-1].end, upper[-1].end)] + list(reversed(upper))
    curves.append(Line(upper[0].start, lower[0].start))
    mid_length = sum(lengths) + sum((b['radius'] + thickness / 2) * abs(a) for b, a in zip(bends, turns))
    return curves, flanges, mid_length * thickness


def hole_profile(hole):
    x, y, r = hole['x'], hole['y'], hole['d'] / 2
    if hole['type'] == 'circle':
        return [Circle(complex(x, y), r)], math.pi * r * r, r, r
    straight = hole['length'] - 2 * r
    if straight <= EPS:
        raise ValueError('腰孔总长须大于槽宽')
    half = straight / 2
    if hole['axis'] == 'x':
        a = arc(x + half, y, r, -math.pi / 2, math.pi / 2)
        b = arc(x - half, y, r, math.pi / 2, 3 * math.pi / 2)
        rx, ry = half + r, r
    else:
        a = arc(x, y + half, r, 0, math.pi)
        b = arc(x, y - half, r, math.pi, 2 * math.pi)
        rx, ry = r, half + r
    curves = [a, Line(a.end, b.start), b, Line(b.end, a.start)]
    return curves, math.pi * r * r + straight * 2 * r, rx, ry


def polyline(points):
    return [Line(a, b) for a, b in zip(points, points[1:]) if abs(a - b) > EPS]


def rect(x, y, width, height):
    return polygon([complex(x, y), complex(x + width, y),
                    complex(x + width, y + height), complex(x, y + height)])


def contour_curves(vertices):
    """Build tangent arcs from the theoretical intersections of adjacent lines."""
    if not 3 <= len(vertices) <= 80:
        raise ValueError('闭合截面的顶点数应在 3 到 80 之间')
    points = [complex(x, y) for x, y, _ in vertices]
    ends = []
    arcs = []
    setbacks = []
    for i, (_, _, radius) in enumerate(vertices):
        p = points[i]
        before, after = points[i-1]-p, points[(i+1) % len(points)]-p
        if min(abs(before), abs(after)) <= EPS:
            raise ValueError('截面含重复或长度为零的边')
        if not radius:
            ends.append((p, p))
            arcs.append(None)
            setbacks.append(0)
            continue
        u, v = before/abs(before), after/abs(after)
        angle = math.acos(max(-1., min(1., (u.conjugate()*v).real)))
        if radius < 0 or min(angle, math.pi-angle) <= EPS:
            raise ValueError('截面圆角需要两个有效的相邻转向边')
        setback = radius/math.tan(angle/2)
        a, b = p+u*setback, p+v*setback
        bisector = (u+v)/abs(u+v)
        center = p+bisector*(radius/math.sin(angle/2))
        arcs.append(Arc(a, center-bisector*radius, b))
        ends.append((a,b))
        setbacks.append(setback)
    curves = []
    for i in range(len(points)):
        if setbacks[i-1]+setbacks[i] > abs(points[i]-points[i-1])+EPS:
            raise ValueError('相邻圆角超出中间直边的可用长度')
        a, b = ends[i-1][1], ends[i][0]
        if abs(a-b) > EPS:
            curves.append(Line(a,b))
        if arcs[i] is not None:
            curves.append(arcs[i])
    return curves


def arch(cx, cy, radius, bottom):
    cap = arc(cx, cy, radius, 0, math.pi)
    return [cap] + polyline([cap.end, complex(cx-radius, bottom),
                             complex(cx+radius, bottom), cap.start])


def section_geometry(m):
    """Outer wire and area, with optional through cavities in section coordinates."""
    profile = m['profile']
    if profile == 'rectangularTube':
        w, h, iw, ih = m['width'], m['height'], m['innerWidth'], m['innerHeight']
        x, y = m['leftWall'], m['floor']
        if min(w-x-iw, h-y-ih) <= EPS:
            raise ValueError('内腔必须完全位于外矩形内，四周须保留壁厚')
        return rect(0, 0, w, h), w*h, [(rect(x, y, iw, ih), iw*ih)]
    if profile == 'slottedRound':
        r = m['diameter']/2
        a, b = m['offset']-m['slotWidth']/2, m['offset']+m['slotWidth']/2
        y = m['floor']-r
        if max(abs(a), abs(b)) >= r-EPS:
            raise ValueError('槽的两侧均须位于圆截面内')
        ya, yb = math.sqrt(r*r-a*a), math.sqrt(r*r-b*b)
        if abs(y) >= min(ya, yb)-EPS:
            raise ValueError('槽底两端须在圆内，槽应自上方开口')
        crown = Arc(complex(r+a, r+ya), complex(r, 0), complex(r+b, r+yb))
        wire = [crown] + polyline([crown.end, complex(r+b, r+y), complex(r+a, r+y), crown.start])
        def integral(x):
            return .5*(x*math.sqrt(r*r-x*x) + r*r*math.asin(x/r))
        area = math.pi*r*r - (integral(b)-integral(a)-(b-a)*y)
        return wire, area, []
    if profile == 'archedTube':
        r, inner = m['radius'], m['innerRadius']
        center, floor, ic, dx = m['height']-r, m['floor'], m['innerCenterHeight'], m['offset']
        if center < 0 or ic < floor or math.hypot(dx, max(0, ic-center))+inner >= r-EPS:
            raise ValueError('内外拱圆心、半径或壁厚不相容，请核对截面')
        outer_area = math.pi*r*r/2 + 2*r*center
        inner_area = math.pi*inner*inner/2 + 2*inner*(ic-floor)
        return arch(r, center, r, 0), outer_area, [(arch(r+dx, ic, inner, floor), inner_area)]
    x, z, r = m['axisX'], m['axisHeight'], m['radius']
    bore, length, base = m['boreDiameter']/2, m['length'], m['thickness']
    if x-r < -EPS or x+r > length+EPS or z < base or bore >= min(r, z)-EPS:
        raise ValueError('耳座、导向孔和底板尺寸不相容，请核对端距、轴高和孔径')
    cap = arc(x, z, r, 0, math.pi)
    # A lug ending flush with the base has one continuous side, without a
    # return to the top of the foot at that end.
    points = [cap.end]
    if x-r > EPS:
        points += [complex(x-r, base), complex(0, base)]
    points += [complex(0, 0), complex(length, 0)]
    if x+r < length-EPS:
        points += [complex(length, base), complex(x+r, base)]
    points.append(cap.start)
    area = length*base + 2*r*(z-base) + math.pi*r*r/2
    return [cap]+polyline(points), area, [([Circle(complex(x, z), bore)], math.pi*bore*bore)]
