"""Read planar machining contours from model space. All geometry below is in mm."""
import math
import unicodedata
import re
from dataclasses import dataclass
from pathlib import Path

from ezdxf import edgeminer
from ezdxf.lldxf.encoding import decode_dxf_unicode
from shapely.geometry import Point, Polygon


TOL = 1e-6
TAU = math.tau
FRAME = re.compile(r'(?:^|[ _-])(?:frame|border|title(?:[ _-]?block)?)(?:$|[ _-])|图框|图签|标题栏', re.I)
ANNOTATION = re.compile(r'(?:^|[_ -])(?:dims?|dimensions?|texts?|notes?|cent(?:er|re)(?:lines?)?|axis|view_labels|source_header|shad(?:e|ing))(?:$|[_ -])|标注|中心线|注释', re.I)
HIDDEN = re.compile(r'hidden|虚线', re.I)
SPECIAL = re.compile(r'焊|组件|总成|装配|折弯|弯折|折边|翻边|回折|返边|卷边|刨槽|开槽折|槽折|沉[孔头台]|锪|盲孔|螺纹|攻[牙丝]|铣槽|车削|剖[面视]|阶梯|台阶|凸台|背面加工|孔口倒角|孔深|深\s*\d|(?<![a-z])M\s*\d|counter(?:bore|sink)|blind|thread|pocket|bend|weld|section|depth', re.I)
THICK_LABEL = r'(?:板厚|厚度|名义板厚|料厚|材料厚度|(?<![A-Z0-9])(?:THK\.?|THICKNESS)(?![A-Z])|(?<![A-Z0-9])T(?=\s*[=:]))'
THICK = re.compile(THICK_LABEL + r'\s*[=:]?\s*(\d+(?:\.\d+)?|\.\d+)\s*(mm|毫米|cm|in|英寸)?'
                   r'(?:\s*[(][^)]*[)])?\s*$', re.I)
THICK_PREFIX = re.compile(THICK_LABEL, re.I)
BEND_MARK = re.compile(r'^(?:BEND(?:[_ -](?:UP|DOWN|LINES?))?|[上下]折弯标线|折弯线)$', re.I)
FORMED = re.compile(r'回边|卷弯|卷圆|折返|压死边|压铆|中空|空腔|内腔|敞口|开口盒|拉深|拉伸成形|冲压成形|翻孔|压筋|'
                    r'(?<![a-z])(?:formed|fold(?:ed|ing)?|flange|hem(?:med)?|hollow|enclosure|drawn cup)(?![a-z])', re.I)
NEGATED = re.compile(r'(?:无需|不用|无|禁止|不得|不做|不)\s*(?:再|进行|做)?\s*(?:折弯|翻边|回边|卷边|折边)'
                     r'|(?:折弯|翻边|回边|卷边|折边)\s*[:=]\s*(?:无|否|不适用|N/?A)(?=\s|[,;。]|$)', re.I)


def thickness_note(text):
    """Only read a whole field, or the unit-qualified suffix of a part title."""
    text = unicodedata.normalize('NFKC', text or '').strip()
    # Allow the explicit quantity suffix emitted by sheet cutting exporters.
    text = re.sub(r'(?<=mm)\s*[x×*]\s*[1-9]\d*\s*(?:件)?$', '', text, flags=re.I)
    # T is a thickness prefix only inside an explicit thickness field.
    # A material grade (e.g. T2 copper) is not a thickness.
    text = re.sub(r'((?:厚度|板厚|料厚|THK\.?|THICKNESS)\s*[=:]\s*)T\s*(?=\d)', r'\1', text, flags=re.I)
    # Keep a labelled field between columns, without swallowing other thickness notes.
    if len(re.findall(r'板厚|厚度|料厚|THK|THICKNESS', text, re.I)) == 1:
        column = re.search(r'(?:^|\s)((?:板厚|厚度|料厚)\s*[:=]?\s*(?:T\s*[:=]?\s*)?'
                           r'(\d+(?:\.\d+)?)(mm|毫米)?)\s+(?:数量|件数)\s*[:=]?\s*\d+(?=\s|$)', text, re.I)
        if column and not THICK_PREFIX.search(text[:column.start()] + text[column.end():]):
            text = '板厚 ' + column[2] + (column[3] or '')
    labels = list(THICK_PREFIX.finditer(text))
    if not labels:
        return None, False
    first = labels[0]
    m = THICK.fullmatch(text[first.start():])
    if not m or len(labels) != 1 or (first.start() and not m[2]):
        return None, True
    return m, False


LAYOUT_MARKS = {'画线', '上折弯标线', '下折弯标线', '定位圆标线', '定位直线标线'}
ENGRAVING = {'刻字刻线', '刻字刻字', '刻字', '图号打标'}
STUD_LAYER = re.compile(r'储能焊螺钉M\d+(?:\.\d+)?', re.I)
LAYOUT_SCHEMA = {'画线', '上折弯标线', '下折弯标线', '折弯注释', '零件信息'}


def xy(v, scale):
    return complex(v[0] * scale, v[1] * scale)


def pair(z):
    return [round(z.real, 10), round(z.imag, 10)]


def near(a, b):
    return abs(a - b) <= TOL


@dataclass(frozen=True)
class Segment:
    a: complex
    b: complex
    center: complex = 0j
    sweep: float = 0.

    def point(self, t):
        if not self.sweep:
            return self.a + (self.b - self.a) * t
        angle = self.sweep * t
        return self.center + (self.a - self.center) * complex(math.cos(angle), math.sin(angle))

    def reverse(self):
        return Segment(self.b, self.a, self.center, -self.sweep)


def poly_segment(a, b, bulge):
    if near(a, b):
        raise ValueError('多段线有重合端点')
    if not bulge:
        return Segment(a, b)
    center = (a + b) / 2 + 1j * (b - a) * ((1 / bulge - bulge) / 4)
    return Segment(a, b, center, 4 * math.atan(bulge))


def check_plane(e):
    extrusion = e.dxf.get('extrusion', (0, 0, 1)) if e.dxf.is_supported('extrusion') else (0, 0, 1)
    if not (near(extrusion[0], 0) and near(extrusion[1], 0) and near(abs(extrusion[2]), 1)):
        raise ValueError('图元不在 XY 平面内')
    if e.dxf.is_supported('thickness') and abs(e.dxf.get('thickness', 0)) > TOL:
        raise ValueError('图元自身带三维厚度')
    return 1 if extrusion[2] > 0 else -1


class Loop:
    def __init__(self, segments, refs, circle=None):
        self.segments, self.refs, self.circle = segments, sorted(set(refs)), circle
        self.arc_count = sum(bool(s.sweep) for s in segments)
        if circle:
            c, r = circle
            self.area = math.pi * r * r
            self.bounds = (c.real-r, c.imag-r, c.real+r, c.imag+r)
            self.polygon = Point(c.real, c.imag).buffer(r, quad_segs=90)
            self.chord_error = r * (1-math.cos(math.pi/360))
            self.kind = 'circle'
            return
        points, extrema = [], []
        twice_area = 0.
        self.chord_error = 0.
        origin = segments[0].a
        for s in segments:
            # Green's theorem with the exact signed circular-segment correction.
            twice_area += ((s.a-origin).conjugate() * (s.b-origin)).imag
            points.append(pair(s.a))
            extrema.extend([s.a, s.b])
            if s.sweep:
                radius = abs(s.a - s.center)
                twice_area += radius**2 * (s.sweep - math.sin(s.sweep))
                count = max(2, math.ceil(abs(s.sweep) / (math.pi / 180)))
                self.chord_error = max(self.chord_error, radius*(1-math.cos(s.sweep/(2*count))))
                points.extend(pair(s.point(i/count)) for i in range(1, count))
                start = math.atan2((s.a-s.center).imag, (s.a-s.center).real)
                for angle in (0, math.pi/2, math.pi, -math.pi/2):
                    travel = ((angle-start) * (1 if s.sweep > 0 else -1)) % TAU
                    if travel < abs(s.sweep):
                        extrema.append(s.center + radius * complex(math.cos(angle), math.sin(angle)))
        self.area = abs(twice_area) / 2
        self.polygon = Polygon(points)
        if self.area < TOL or not self.polygon.is_valid:
            raise ValueError('轮廓自交、重叠或面积为零')
        self.bounds = (min(p.real for p in extrema), min(p.imag for p in extrema),
                       max(p.real for p in extrema), max(p.imag for p in extrema))
        self.kind = 'path'
        # An unordered LINE/ARC chain must serialize identically on successive reads.
        if twice_area < 0:
            segments = [s.reverse() for s in reversed(segments)]
        first = min(range(len(segments)),key=lambda i:(pair(segments[i].a),pair(segments[i].b)))
        self.segments = segments[first:]+segments[:first]
        if len(segments) == 4 and not self.arc_count:
            vectors = [s.b-s.a for s in segments]
            if all(abs((v/w).real) <= 1e-7 * abs(v/w) for v,w in zip(vectors, vectors[1:]+vectors[:1])):
                self.kind = 'square' if near(abs(vectors[0]), abs(vectors[1])) else 'rectangle'
        if len(segments) == 4 and self.arc_count == 2:
            arcs = [s for s in segments if s.sweep]
            # Two semicircles have to alternate with their common straight tangents.
            a, b = arcs
            if (not near(a.center, b.center) and all(near(abs(s.sweep), math.pi) for s in arcs) and near(a.sweep, b.sweep)
                and near(abs(a.a-a.center), abs(b.a-b.center))
                and all(bool(s.sweep) != bool(t.sweep) for s,t in zip(segments,segments[1:]+segments[:1]))
                and all(abs(((s.b-s.a) / (b.center-a.center)).imag) < 1e-7 for s in segments if not s.sweep)):
                self.kind = 'slot'

    @property
    def aligned_rect(self):
        return self.kind in ('rectangle','square') and all(near(s.a.real,s.b.real) or near(s.a.imag,s.b.imag) for s in self.segments)

    def info(self):
        return dict(kind=self.kind, bounds=[round(n,8) for n in self.bounds], area=round(self.area,8),
                    arcs=self.arc_count, handles=self.refs[:32])

    def perimeter(self):
        if self.circle:
            return TAU * self.circle[1]
        return sum(abs(s.sweep) * abs(s.a-s.center) if s.sweep else abs(s.b-s.a) for s in self.segments)

    def sketch(self, origin):
        if self.circle:
            c, r = self.circle
            return 'circle', pair(c-origin) + [2*r]
        if self.aligned_rect:
            x,y,X,Y = self.bounds
            return 'rect', pair(complex(x,y)-origin) + pair(complex(X-x,Y-y))
        coords = [pair(self.segments[0].a-origin)]
        for s in self.segments:
            coords.append((pair(s.point(.5)-origin) if s.sweep else []) + pair(s.b-origin))
        return 'path', coords


def read_geometry(e, scale, ref, loops, edges, segment_limit):
    typ = e.dxftype()
    sign = check_plane(e)
    def wcs(point):
        if abs(point[2]*scale) > TOL:
            raise ValueError('图元具有非零标高')
        return xy(point, scale)
    if typ in ('ARC','CIRCLE'):
        c = wcs(e.ocs().to_wcs(e.dxf.center))
        r = e.dxf.radius * scale
        if not r > TOL:
            raise ValueError('圆半径无效')
        if typ == 'CIRCLE':
            loops.append(Loop([], [ref], (c, r)))
            return
        sweep = math.radians((e.dxf.end_angle - e.dxf.start_angle) % 360) * sign
        segment = Segment(wcs(e.start_point), wcs(e.end_point), c, sweep)
        if not sweep or near(segment.a, segment.b):
            raise ValueError('圆弧端点或扫角无效')
        segments = [segment]
    elif typ == 'LINE':
        segments = [Segment(wcs(e.dxf.start), wcs(e.dxf.end))]
    else:
        if typ == 'LWPOLYLINE':
            if e.has_width or abs(e.dxf.elevation*scale) > TOL:
                raise ValueError('多段线具有线宽或标高')
            pts = [(complex(x*sign,y)*scale, b*sign) for x,y,b in e.get_points('xyb')]
            closed = e.closed
        else:
            if (not e.is_2d_polyline or abs(e.dxf.elevation.z*scale) > TOL or e.dxf.flags & 6
                or e.dxf.default_start_width or e.dxf.default_end_width
                or any(v.dxf.start_width or v.dxf.end_width for v in e.vertices)):
                raise ValueError('非平面、带宽或拟合多段线')
            pts = [(complex(v.dxf.location.x*sign,v.dxf.location.y)*scale,v.dxf.bulge*sign) for v in e.vertices]
            closed = e.is_closed
        if len(pts)>segment_limit or len(pts)<2:
            raise ValueError('多段线顶点数超出可用范围')
        if near(pts[0][0], pts[-1][0]):
            pts = pts[:-1]
            closed = True
        if len(pts)<2:
            raise ValueError('闭合多段线缺少有效边')
        segments = [poly_segment(a,b,bulge) for (a,bulge),(b,_) in zip(pts,pts[1:]+(pts[:1] if closed else []))]
        if closed:
            if len(segments)>=segment_limit:
                raise ValueError('闭合轮廓超过草图段数上限')
            loops.append(Loop(segments,[ref]))
            return
    for s in segments:
        if near(s.a,s.b):
            raise ValueError('图元有零长度边')
        edges.append(edgeminer.make_edge(pair(s.a),pair(s.b),payload=(s,ref)))


def side_projection(side, main, holes, details, concealed, dimensions, scale, texts):
    if not side.aligned_rect or not any(re.search(r'(侧视|side view).*?(厚|thick)',t,re.I) for t in texts):
        return None
    x,y,X,Y = side.bounds
    w,h = X-x, Y-y
    if near(w,h):
        return None
    axis = 0 if w>h else 1
    short,long = min(w,h),max(w,h)
    projected = [i for i in (0,1) if near(long,main.bounds[i+2]-main.bounds[i])]
    if not projected:
        return None
    marks = []
    explicitly_through = any(re.search(r'通孔|贯穿|\bthru\b|through',t or '',re.I) for t in texts)
    hidden_marks = [pair(s.a)[axis]-side.bounds[axis] for s in concealed]
    for i in projected:
        points = [pair(s.a)[i] for s in main.segments]
        for loop in [main,*holes]:
            points.extend([loop.bounds[i],loop.bounds[i+2]])
        hole_edges = [loop.bounds[j]-main.bounds[i] for loop in holes for j in (i,i+2)]
        for mirrored in (False,True):
            def offset(pos):
                return long-pos if mirrored else pos
            if explicitly_through or all(any(near(offset(edge),p) for p in hidden_marks) for edge in hole_edges):
                marks.append([offset(p-main.bounds[i]) for p in points])
    # Extra visible side edges may only be complete generators of the extrusion.
    if not marks:
        return None
    for s in details+concealed:
        a,b = pair(s.a),pair(s.b)
        if (s.sweep or not near(a[axis],b[axis]) or not x-TOL <= a[0] <= X+TOL or not y-TOL <= a[1] <= Y+TOL
            or not near(min(a[1-axis],b[1-axis]),side.bounds[1-axis])
            or not near(max(a[1-axis],b[1-axis]),side.bounds[3-axis])):
            return None
        offset = a[axis]-side.bounds[axis]
        marks = [m for m in marks if any(near(offset,p) for p in m)]
        if not marks:
            return None
    corners = [complex(u,v) for u in (x,X) for v in (y,Y)]
    for d in dimensions:
        if d.dimtype not in (0,1) or d.dxf.text not in ('','<>') or not near(d.override().get('dimlfac',1),1):
            continue
        a,b = (xy(v,scale) for v in (d.dxf.defpoint2,d.dxf.defpoint3))
        if (all(any(near(p,c) for c in corners) for p in (a,b)) and near(abs(a-b),short)
            and near(abs(d.get_measurement())*scale,short)):
            return short,'侧视图厚度尺寸 DIMENSION #'+d.dxf.handle
    return None


def join_cut_chain(segments, repairs):
    """Resolve exchange noise on already connected, explicitly labelled cut contours."""
    for i, current in enumerate(segments):
        previous = segments[i-1]
        gap = abs(previous.b-current.a)
        if gap <= 1e-9:
            continue
        if gap > 1e-5 or (previous.sweep and current.sweep):
            raise ValueError('切割轮廓连接处有未确定的间隙')
        if not current.sweep:
            segments[i] = Segment(previous.b, current.b)
        else:
            segments[i-1] = Segment(previous.a, current.a)
        repairs['maxGapMm'] = max(repairs.get('maxGapMm', 0), gap)
    i = 0
    while i<len(segments) and len(segments)>3:
        a, b = segments[i-1], segments[i]
        i += 1
        if a.sweep or b.sweep:
            continue
        u, v = a.b-a.a, b.b-b.a
        product = u.conjugate()*v
        if (product.real<0 and max(abs(u),abs(v))<=.55 and abs(a.a-b.b)>1e-4
                and abs(product.imag) <= 1e-9 * min(abs(u),abs(v))):
            segments[i-2] = Segment(a.a,b.b)
            segments.pop(i-1)
            repairs['retraces'] = repairs.get('retraces',0)+1
            i = max(0,i-2)
    if any(near(s.a,s.b) for s in segments):
        raise ValueError('切割轮廓连接处出现零长度边')


def recognize(doc, scale, filename, papers=False, *, flat_blank=False, direct_extrusion=False, reference_guides=False):
    result = dict(status='review', reasons=[], candidates=[], frames=[])
    # A single native extrusion can take more wires than an editable feature history.
    segment_limit, loop_limit, edge_limit = (2048, 1536, 6000) if direct_extrusion else (400, 180, 2500)
    reasons = result['reasons']
    def issue(message):
        if message not in reasons and len(reasons)<12:
            reasons.append(message)
    if not scale:
        issue('DXF 缺少可换算的长度单位')
        return result
    if papers is True:
        issue('图纸另含布局视图，需要合读')
    loops, edges, dimensions, texts, hidden = [], [], [], [], []
    guides = []
    trial_guides = reference_guides and flat_blank and direct_extrusion
    layers = {}
    layer_colors = {layer.dxf.name: layer.color for layer in doc.layers}
    # Some cutting-layout exports put both cut and marking geometry on layer 0.
    # Recover marking colors only when the layer table identifies that layout convention.
    marking_colors = set()
    engraving_colors = set()
    layout_blank = flat_blank and LAYOUT_SCHEMA.issubset(layer_colors)
    # Explicit cut, mark and note layers let a blank retain downstream process notes.
    explicit_blank = flat_blank and direct_extrusion and any(
        re.fullmatch(r'(?:\d+[-_ ])?切割(?:轮廓|外形|外轮廓)', name) for name in layer_colors)
    studs, reliefs, bend_marks = [], [], []
    if layout_blank:
        engraving_colors = {layer_colors[name] for name in ENGRAVING if name in layer_colors}
        engraving_colors -= {0, 7, 256}
        engraving_colors -= {color for name, color in layer_colors.items()
                             if name not in ENGRAVING | LAYOUT_MARKS | {'折弯注释'} and not STUD_LAYER.fullmatch(name)}
    if LAYOUT_SCHEMA.issubset(layer_colors):
        marking_colors = {layer_colors[name] for name in LAYOUT_MARKS if name in layer_colors}
        marking_colors.difference_update(color for name, color in layer_colors.items() if name not in LAYOUT_MARKS)
    marks = []
    result['markingEntities'] = marks
    budget = 0
    def visit(e, parent='', chain=(), prefix='', in_frame=False, paper=False):
        nonlocal budget
        budget += 1
        if budget > 15000:
            raise ValueError('图元超出单件轮廓核对范围')
        layer = e.dxf.layer if e.dxf.layer!='0' else parent
        typ = e.dxftype()
        original = e.origin_of_copy
        ref = prefix + str(e.dxf.handle or (original.dxf.handle if original else None) or typ)
        layers[ref] = layer or '0'
        framed = bool(in_frame or FRAME.search(layer) or (typ=='INSERT' and FRAME.search(e.dxf.name)))
        if paper and typ=='VIEWPORT':
            return
        if typ in ('TEXT','MTEXT','ATTRIB','ATTDEF'):
            text = e.plain_text() if hasattr(e,'plain_text') else e.dxf.text
            text = decode_dxf_unicode(text)
            if layer == '折弯注释' and text.strip():
                result['hasBendNotes'] = True
                if not flat_blank:
                    issue('图中有折弯注释，须区分成形零件和展开板坯')
            if typ=='ATTRIB' and re.fullmatch(r'厚度|板厚|T|THK|THICKNESS',e.dxf.tag.strip(),re.I):
                text='板厚 '+text
            if typ!='ATTDEF':  # Attribute definitions are defaults, not values on this insert.
                texts.extend(unicodedata.normalize('NFKC', text).splitlines())
                if paper and not framed and not thickness_note(text)[0]:
                    issue('布局另有独立标注，须核对布局视图')
            return
        if framed and not in_frame and len(result['frames'])<24:
            result['frames'].append(ref)
        if framed and typ!='INSERT':
            return
        if paper and not framed and typ!='INSERT':
            issue('布局另有尺寸或几何，须合读所有视图')
            return
        if typ == 'DIMENSION':
            dimensions.append(e)
            texts.append(decode_dxf_unicode(e.dxf.text or ''))
            if e.dimtype in (0,1):
                label = (e.dxf.text or '').strip()
                if (not near(e.override().get('dimlfac',1),1) or
                    (re.fullmatch(r'\d+(?:\.\d+)?',label) and not math.isclose(float(label),abs(e.get_measurement()),abs_tol=.001))):
                    issue('线性尺寸使用比例或标注值与实体不一致，需核实图纸比例')
            return
        if typ == 'INSERT':
            if e.dxf.name in chain or len(chain)>=10 or not doc.blocks.get(e.dxf.name):
                issue('无法展开的图块 '+ref)
                return
            for n,insert in enumerate(e.multi_insert() if e.mcount>1 else [e]):
                block_prefix=ref+(f'[{n}]' if e.mcount>1 else '')+'/'
                for attr in insert.attribs:
                    visit(attr,layer,chain,block_prefix,framed,paper)
                for child in insert.virtual_entities(skipped_entity_callback=lambda _,why:issue('图块含未展开的实体 '+str(why))):
                    visit(child,layer,chain+(e.dxf.name,),block_prefix,framed,paper)
            return
        if layer.upper().startswith('REF_'):
            issue('参考下料含试算假设，不能作为确认的切割轮廓')
            return
        if explicit_blank and typ == 'LINE' and re.fullmatch(
                r'(?:\d+[-_ ])?(?:打标[-_ ].*折弯|文字说明|尺寸说明)', layer):
            marks.append(ref)
            return
        if BEND_MARK.fullmatch(layer):
            result['hasBendNotes'] = True
            if not flat_blank:
                issue('图中存在折弯标线，须区分成形零件和展开板坯')
            if typ != 'LINE':
                issue('折弯图层含非直线图元，需核对切割与成形范围')
            elif layout_blank:
                bend_marks.append(e)
            marks.append(ref)
            return
        if layer == '防拉孔线' and layout_blank and typ == 'LINE':
            reliefs.append((ref,e))
            return
        if STUD_LAYER.fullmatch(layer):
            if not layout_blank or typ != 'CIRCLE':
                issue('焊钉定位图层须核对是否开孔')
                return
            studs.append(ref)
        if typ=='HATCH' and ('section' in layer.lower() or '剖' in layer):
            issue('剖面图须核对截取长度或回转结构')
        line_type = e.dxf.get('linetype','BYLAYER').upper()
        if line_type=='BYLAYER' and layer and layer in doc.layers:
            line_type=doc.layers.get(layer).dxf.linetype.upper()
        if HIDDEN.search(layer) or line_type.startswith('HIDDEN'):
            hidden.append(e)
            return
        if ANNOTATION.search(layer) or line_type.startswith(('CENTER','CENTRE')) or typ in ('POINT','LEADER','MULTILEADER','MLEADER'):
            return
        if layout_blank and not layer and typ in ('LINE', 'SPLINE') and not e.dxf.hasattr('true_color'):
            if e.dxf.get('color', 256) in engraving_colors:
                marks.append(ref)
                return
        if layer in LAYOUT_MARKS or (not layer and e.dxf.get('color', 256) in marking_colors
                                    and not e.dxf.hasattr('true_color')):
            marks.append(ref)
            return
        if not layer and (e.dxf.get('color', 256) not in (7, 256) or e.dxf.hasattr('true_color')):
            if trial_guides and typ == 'LINE' and not chain:
                check_plane(e)
                guides.append((ref, (e.dxf.color, e.dxf.get('true_color')), xy(e.dxf.start, scale), xy(e.dxf.end, scale)))
                return
            issue('0 层包含用途未明确的颜色图元，需要区分切割与划线')
            return
        if typ not in ('LINE','ARC','CIRCLE','LWPOLYLINE','POLYLINE'):
            issue('未能作为平面切割边界的图元 '+typ)
            return
        try:
            read_geometry(e, scale, ref, loops, edges, segment_limit)
        except (ValueError, ArithmeticError) as exc:
            issue(str(exc))
    try:
        for e in doc.modelspace():
            visit(e)
        if papers and papers is not True:
            for layout in papers:
                for e in layout:
                    visit(e,prefix=layout.name+'/',paper=True)
        if len(edges)>edge_limit or len(loops)>loop_limit:
            raise ValueError('独立轮廓或散边数量过多')
        loose = []
        cut_layers = {'CUT_OUTER','CUT_INNER'}
        cut_only = edges and all(layers[e.payload[1]].upper() in cut_layers for e in edges)
        join_tol = 1e-5 if cut_only else TOL
        repairs = {}
        chains = edgeminer.find_all_simple_chains(edgeminer.Deposit(edges,gap_tol=join_tol)) if edges else []
        for chain in chains:
            segs = [edge.payload[0].reverse() if edge.is_reverse else edge.payload[0] for edge in chain]
            if len(segs)>1 and abs(segs[0].a-segs[-1].b)<=join_tol:
                if len(segs)>=segment_limit:
                    issue('闭合轮廓超过草图段数上限')
                else:
                    try:
                        refs = [edge.payload[1] for edge in chain]
                        if cut_only:
                            if len({layers[ref].upper() for ref in refs}) != 1:
                                raise ValueError('同一轮廓混用内外切割图层')
                            join_cut_chain(segs, repairs)
                        loops.append(Loop(segs, refs))
                    except ValueError as exc:
                        issue(str(exc))
            else:
                loose.extend(segs)
        if repairs:
            result['contourRepairs'] = repairs
        if len(loops)>loop_limit:
            raise ValueError('闭合轮廓数量过多')
    except (ValueError,ArithmeticError) as exc:
        issue(str(exc))
        return result
    loops.sort(key=lambda l:(-l.area,l.bounds,l.refs))
    result['candidates'] = [l.info() for l in loops]
    if not loops:
        issue('没有完整的闭合轮廓')
        return result
    parents = {}
    boundaries = [l.polygon.boundary for l in loops]
    for i, loop in enumerate(loops):
        parents[i] = None
        x, y, X, Y = loop.bounds
        for j in range(i-1,-1,-1):
            a, b, A, B = loops[j].bounds
            if X < a-TOL or A < x-TOL or Y < b-TOL or B < y-TOL:
                continue
            outer = loops[j].polygon
            error = loops[j].chord_error + loop.chord_error + TOL
            if boundaries[j].distance(boundaries[i])<=error:
                issue('轮廓交叉、相切或重复，孔的归属待核对')
            if outer.disjoint(loop.polygon):
                continue
            if outer.contains_properly(loop.polygon):
                if parents[i] is None:
                    parents[i] = j
            else:
                issue('轮廓交叉、相切或重复，孔的归属待核对')
    def children(i):
        return [j for j,parent in parents.items() if parent==i]
    roots = children(None)
    if len(roots)==1:
        frame = loops[roots[0]]
        inner_ids = children(roots[0])
        if frame.aligned_rect and len(inner_ids)>1 and all(layers.get(ref,'0')=='0' for ref in frame.refs):
            large_plain = [i for i in inner_ids if loops[i].kind not in ('circle','slot') and loops[i].area>frame.area*.12
                           and all(layers.get(ref,'0')=='0' for ref in loops[i].refs)]
            if len(large_plain)>1:
                issue('矩形内有多个未分层的大轮廓，需区分图框内零件与加工开口')
        if (frame.aligned_rect and len(inner_ids)==1 and
                not any(layers.get(ref, '').upper() == 'CUT_OUTER' for ref in frame.refs)):
            interior = loops[inner_ids[0]]
            x,y,X,Y = frame.bounds
            a,b,A,B = interior.bounds
            margins = [a-x,b-y,X-A,Y-B]
            balanced = min(margins)>TOL and max(margins)/min(margins)<4 and interior.area/frame.area<.8
            # On layer 0 a border alone is indistinguishable from a rectangular ring.
            interior_features = children(inner_ids[0])
            paper_sizes = [(210,297),(297,420),(420,594),(594,841),(841,1189),(215.9,279.4)]
            size = sorted((X-x,Y-y))
            is_paper = any(max(abs(s-t) for s,t in zip(size,standard)) < 1 for standard in paper_sizes)
            def part_layer(loop):
                return any(re.search(r'outline|contour|外形|轮廓',layers.get(ref,''),re.I) for ref in loop.refs)
            separate_layers = part_layer(interior) and not part_layer(frame)
            if balanced and (len(interior_features)>=2 or (interior_features and (is_paper or separate_layers))):
                result['frames'].extend(frame.refs)
                roots = inner_ids
            elif balanced and (children(inner_ids[0]) or (interior.aligned_rect and interior.area/frame.area>.25)):
                issue('未分层的嵌套边界可能是纸框或加工开口，需核对视图')
    side = thickness = None
    if len(roots)==2:
        for index in roots:
            other = next(j for j in roots if j!=index)
            if children(index) or not children(other):
                continue
            concealed = [Segment(xy(e.dxf.start,scale),xy(e.dxf.end,scale)) for e in hidden if e.dxftype()=='LINE']
            if len(concealed)!=len(hidden):
                continue
            side = side_projection(loops[index],loops[other],[loops[j] for j in children(other)],
                                   loose,concealed,dimensions,scale,texts)
            if side:
                thickness = side
                result['sideView'] = loops[index].info()
                roots = [other]
                break
    if len(roots)!=1:
        issue('存在多个独立主轮廓，需要区分视图或构件')
    # An anti-stretch line can also denote a slit. Only recognize the
    # zero-width indication when it lies between matching fold marks.
    for ref, relief in reliefs:
        start, end = relief.dxf.start, relief.dxf.end
        direction = end-start
        if direction.magnitude < TOL or len(reliefs)*len(bend_marks) > 10000:
            issue('防拉孔线缺少可核对的折弯位置')
            break
        unit = direction.normalize()
        offsets = [(point-start).dot(unit) for mark in bend_marks
                   if all((v-start).cross(unit).magnitude * scale < .001 for v in (mark.dxf.start, mark.dxf.end))
                   for point in (mark.dxf.start, mark.dxf.end)]
        if not offsets or min(offsets) >= 0 or max(offsets) <= direction.magnitude:
            issue('防拉孔线与折弯标线不对应')
        else:
            marks.append(ref)
    if loose and not side:
        issue('存在未归属的开放边或投影线')
    if hidden and not side:
        issue('存在待核对的隐藏加工或其他视图')
    notes = [NEGATED.sub('', t or '') for t in texts]
    if any(FORMED.search(t) for t in notes):
        result['hasFormingFeatures'] = True
        issue('存在成形、空腔或附加结构标注，不能仅凭平面轮廓建模')
    if any(re.search(r'刨槽|槽折|折弯|弯折|折边|翻边|回折|返边|卷边|bend',t,re.I) for t in notes):
        result['hasBendNotes'] = True
    if any(SPECIAL.search(t) for t in notes):
        if (explicit_blank and loops and all(
                re.fullmatch(r'(?:\d+[-_ ])?切割(?:轮廓|外形|外轮廓|孔|内孔)', layers.get(ref, ''))
                for loop in loops for ref in loop.refs) and not any(
                re.search(r'剖[面视]|沉[孔头台]|盲孔|孔深|阶梯|螺纹|攻[牙丝]|倒角|铣槽|台阶|背面|装配|组件|总成|blind|pocket|thread|depth', t, re.I)
                for t in notes)):
            result.setdefault('processNotes', []).append('按明确切割层建平板毛坯，折弯、打标和焊接要求保留在原图。')
        else:
            issue('图中有装配、剖视或专用加工标注，须核对三维结构')
    if len(roots)!=1:
        return result
    outer = loops[roots[0]]
    holes = [loops[j] for j in children(roots[0])]
    if studs or reliefs:
        process_notes = result.setdefault('processNotes', [])
        if reliefs:
            process_notes.append(f'{len(reliefs)} 条防拉孔线与折弯标线共线，按零宽工艺线保留在原图，未模拟切缝宽度。')
        if studs:
            process_notes.append(f'{len(studs)} 处焊钉圆按切孔计入，含这些圆的切割周长与原图激光总长核对。')
        lengths = [float(m[1]) for t in texts if (m := re.fullmatch(
            r'\s*激光总长\s*[=:]\s*(\d+(?:\.\d+)?)\s*(?:mm)?\s*', t, re.I))]
        perimeter = outer.perimeter() + sum(h.perimeter() for h in holes)
        # Stud circles can be locations rather than cuts. An independent
        # laser length must account for every such circle, including slits.
        if studs and not lengths:
            issue('焊钉圆缺少激光总长依据，须区分定位与切孔')
        if lengths and (scale != 1 or any(abs(total - perimeter) > .02 for total in lengths)):
            issue('闭合切割周长与激光总长不符，须核对开缝和焊钉孔')
        if studs and (set(studs) - {h.refs[0] for h in holes if h.circle}):
            issue('焊钉圆不对应独立内孔')
    if guides:
        from shapely.geometry import LineString
        # Only consider isolated parallel marking lines within the complete outer contour.
        # Allow endpoint contact within exchange precision, but never erase a closed loop.
        lines = [LineString([pair(a), pair(b)]) for _, _, a, b in guides]
        directions = [(b-a)/abs(b-a) for _, _, a, b in guides if abs(b-a) > .001]
        if (len(guides) > 96 or len(guides) < 2 or len({g[1] for g in guides}) != 1
                or dimensions or studs or hidden or side or outer.circle
                or len(directions) != len(lines)
                or any(not any(i != j and abs((d * e.conjugate()).imag) < .01
                               for j, e in enumerate(directions)) for i, d in enumerate(directions))
                or any(line.length < .01 or line.difference(outer.polygon).length > .001
                       or line.intersection(outer.polygon.boundary).length > .001
                       or any(line.intersects(other) for other in lines[:i]) for i, line in enumerate(lines))):
            issue('彩色线可能与切割轮廓相连，需核对')
        else:
            marks.extend(g[0] for g in guides)
            result['guideAssumption'] = f'{len(guides)} 条独立彩色开放线按标线保留，未切缝。请核实切割与折弯工艺。'
    if any(children(j) for j in children(roots[0])):
        issue('孔内另有轮廓，需核对台阶、岛或沉孔')
    result.update(outer=outer.info(),holes=[l.info() for l in holes],openEdges=len(loose))
    if any(layers.get(ref,'').upper() == 'CUT_INNER' for ref in outer.refs) or any(
            layers.get(ref,'').upper() == 'CUT_OUTER' for hole in holes for ref in hole.refs):
        issue('内外切割图层与轮廓包含关系冲突')
    if direct_extrusion and sum(max(1,len(l.segments)) for l in loops)>edge_limit:
        issue('轮廓总边数超出单次实体拉伸上限')
    if not direct_extrusion and len(holes)>119:
        issue('孔数超过单件加工步骤上限')
    if reasons:
        return result
    fields = [(thickness_note(t),t) for t in texts]
    notes = [(m,t) for (m,_),t in fields if m]
    values = [(float(m[1])*({'mm':1,'毫米':1,'cm':10,'in':25.4,'英寸':25.4}.get((m[2] or '').lower(),scale)),t) for m,t in notes]
    if thickness:
        values.append(thickness)
    unresolved = [t for (_,ambiguous),t in fields if ambiguous]
    if unresolved:
        field = dict(value=None,source='板厚标注需核对 '+'、'.join(unresolved)[:160],confidence='uncertain')
    elif values and all(near(v,values[0][0]) for v,_ in values) and 0<values[0][0]<=20000:
        field = dict(value=values[0][0], source=values[0][1], confidence='geometry')
    else:
        field = dict(value=None,source='板厚标注冲突或无效' if values else '本张 DXF 没有可确认的板厚',confidence='uncertain')
        if not values:
            field['missing'] = True
    x,y,X,Y = outer.bounds
    steps = []
    kinds = {'circle':'圆孔','slot':'腰孔','square':'方孔','rectangle':'矩形孔','path':'异形孔'}
    for i,loop in enumerate([outer,*holes]):
        shape,coords = loop.sketch(complex(x,y))
        label = '外轮廓' if not i else kinds[loop.kind]+str(i)
        steps.append(dict(op='cut' if i else 'add',plane='XY',at=0,depth='thickness',shape=shape,
                          coords=coords,label=label,source='DXF '+', '.join(loop.refs[:24])))
    net = outer.area - sum(l.area for l in holes)
    counts = [f'{sum(h.kind==k for h in holes)} 个{label}' for k,label in kinds.items() if any(h.kind==k for h in holes)]
    result['description'] = 'DXF 外轮廓 '+f'{X-x:g} × {Y-y:g} mm'+'，'+('、'.join(counts) if counts else '无内部开口')
    if result['frames']:
        result['description'] += '，已排除图框'
    result.update(status='measured',netArea=net,origin=[x,y],
                  part=dict(name=Path(filename).stem,profile='featureProgram',blockers=[],values={'thickness':dict(
                      label='板厚（mm）',**field)},program=dict(steps=steps,check=dict(size=[X-x,Y-y,'thickness'],
                      volume=f'{net:.15g} * thickness',source='DXF 实体的圆弧极值包络及精确外轮廓面积减去全部孔槽面积'))))
    return result
