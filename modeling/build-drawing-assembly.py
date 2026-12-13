"""Build an editable, named plate assembly and its local component geometry."""
from pathlib import Path
import importlib.util
import json
import math
import sys
from zipfile import ZipFile, ZIP_DEFLATED

import FreeCAD as App
import Import
import Part

spec = importlib.util.spec_from_file_location('drawing_part', Path(__file__).with_name('build-drawing-model.py'))
cad = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cad)
V = App.Vector
EPS = 1e-6


def rotation(plane):
    if plane == 'XY':
        return App.Rotation()
    if plane == 'YZ':
        return App.Rotation(V(1, 1, 1), 120)
    if plane == 'XZ':
        return App.Rotation(V(1, 0, 0), 90)
    raise ValueError('不支持的安装平面')


def pad_layer(doc, body, previous, layer, bottom):
    points = [V(x, y, 0) for x, y in layer['outline']]
    curves = cad.polygon(points)
    face = Part.Face(Part.Wire([curve.toShape() for curve in curves]))
    if not face.isValid() or face.Area < EPS:
        raise ValueError('截面层轮廓不能形成有效闭合面')
    sketch = cad.add_sketch(body, 'Section', '截面轮廓', curves)
    sketch.Placement = App.Placement(V(0,0,bottom), App.Rotation())
    feature = body.newObject('PartDesign::Pad','Layer')
    feature.Profile, feature.Length = sketch, layer['thickness']
    doc.recompute()
    expected = (previous.Shape.Volume if previous else 0) + face.Area*layer['thickness']
    cad.check_solid(feature.Shape, expected, '截面层')
    if sketch.ViewObject:
        sketch.Visibility = False
        if previous:
            previous.Visibility = False
    return feature, face


def hole_extent(layers, hole):
    x,y,r = hole['x'],hole['y'],hole['d']/2
    disc = Part.Face(Part.Wire([Part.makeCircle(r, V(x,y,0))]))
    covered = []
    for face,lo,hi in layers:
        area = face.common(disc).Area
        if area < EPS:
            continue
        if abs(area-disc.Area) > max(EPS, disc.Area*1e-7) or (covered and not math.isclose(covered[-1][1],lo,abs_tol=EPS)):
            raise ValueError('圆孔与轮廓边或不连续材料相交')
        covered.append((lo,hi))
    if not covered:
        raise ValueError('圆孔位于板外')
    return covered[0][0], covered[-1][1]


def find_rim(shape,x,y,r,z):
    for index,edge in enumerate(shape.Edges,1):
        c=edge.Curve
        if isinstance(c,Part.Circle) and abs(abs(c.Axis.z)-1)<EPS and (c.Center-V(x,y,z)).Length<EPS and abs(c.Radius-r)<EPS and abs(edge.Length-2*math.pi*r)<EPS:
            return 'Edge'+str(index)
    raise ValueError('未能定位已指定的完整圆孔口')


def component(doc, group, part, idx):
    body=doc.addObject('PartDesign::Body','Definition'+str(idx))
    body.Label=part['name']
    group.addObject(body)
    tip=None
    faces=[]
    z=0.
    for layer in part['layers']:
        tip,face=pad_layer(doc,body,tip,layer,z)
        faces.append((face,z,z+layer['thickness']))
        z+=layer['thickness']
    rims={}
    for i,h in enumerate(part['holes'],1):
        lo,hi=hole_extent(faces,h)
        x,y,r=h['x'],h['y'],h['d']/2
        if sum(h['rims']) >= hi-lo-EPS:
            raise ValueError('孔口倒角后须保留直孔段')
        for c,level in zip(h['rims'],(lo,hi)):
            if c:
                rims.setdefault(c,[]).append((x,y,r,level))
        sketch=cad.add_sketch(body,'HoleSketch','孔 '+str(i),[Part.Circle(V(x,y,0),V(0,0,1),r)])
        sketch.Placement=App.Placement(V(0,0,hi),App.Rotation())
        pocket=body.newObject('PartDesign::Pocket','Hole')
        pocket.Label=str(i)+' · '+h['label']
        pocket.Profile, pocket.Length=sketch,hi-lo
        doc.recompute()
        cad.check_solid(pocket.Shape,tip.Shape.Volume-math.pi*r*r*(hi-lo),'圆通孔 '+str(i))
        if sketch.ViewObject:
            sketch.Visibility=tip.Visibility=False
        tip=pocket
    for c,items in rims.items():
        edges=[find_rim(tip.Shape,*rim) for rim in items]
        feature=body.newObject('PartDesign::Chamfer','HoleRims')
        feature.Label='孔口 C'+str(c)
        feature.Base,feature.Size=(tip,edges),c
        doc.recompute()
        removed=sum(math.pi*(r*c*c+c**3/3) for _,_,r,_ in items)
        cad.check_solid(feature.Shape,tip.Shape.Volume-removed,'孔口倒角')
        if tip.ViewObject:
            tip.Visibility=False
        tip=feature
    return body


def verify_geometry(shape, count, volume, bounds):
    if len(shape.Solids)!=count or not shape.isValid() or not math.isclose(shape.Volume,volume,rel_tol=1e-7,abs_tol=1e-5):
        raise ValueError('装配回读的实例数、有效性或体积不一致')
    if not all(math.isclose(a,b,abs_tol=1e-5) for a,b in zip(cad.bounds(shape),bounds)):
        raise ValueError('装配回读后的包络不一致')


def build(folder, model):
    doc=App.newDocument('AssemblyModel')
    group=doc.addObject('App::DocumentObjectGroup','Definitions')
    group.Label='构件定义'
    root=doc.addObject('App::Part','Assembly')
    root.Label=model['name']
    root.addProperty('App::PropertyString','ReviewNotes','Assembly')
    root.ReviewNotes=model.get('resolution','')
    root.addProperty('App::PropertyBool','ReferenceOnly','Assembly')
    root.ReferenceOnly=model.get('referenceOnly',False)
    manifest={'name':model['name'],'parts':[],'instances':[],'referenceOnly':root.ReferenceOnly,'resolution':root.ReviewNotes}
    shapes=[]
    for i,part in enumerate(model['parts'],1):
        body=component(doc,group,part,i)
        local=body.Shape
        filename=f'part-{i:02}.step'
        local.exportStep(str(folder/filename))
        manifest['parts'].append({'file':filename,'name':part['name'],'volume':local.Volume,'bounds':cad.bounds(local),'holes':part['holes']})
        if body.ViewObject:
            body.Visibility=False
        for j,p in enumerate(part['placements'],1):
            place=App.Placement(V(*p['origin']),rotation(p['plane']))
            link=doc.addObject('App::Link','Instance')
            link.LinkedObject=body
            root.addObject(link)
            link.Placement=place
            link.Label=f"{part['name']} {j}"
            if link.ViewObject:
                link.Visibility=True
            doc.recompute()
            shape=link.Shape.copy()
            cad.check_solid(shape,local.Volume,link.Label)
            shapes.append(shape)
            manifest['instances'].append({'part':i-1,'name':link.Label,**p,'bounds':cad.bounds(shape)})
    doc.recompute()
    count=len(shapes)
    if count < 2 or count > 64:
        raise ValueError('装配实例数超出范围')
    contacts=[]
    for i,a in enumerate(shapes):
        for j,b in enumerate(shapes[:i]):
            if not a.BoundBox.intersect(b.BoundBox):
                continue
            overlap=a.common(b)
            if overlap.Volume>1e-5:
                raise ValueError('构件发生实体干涉：'+manifest['instances'][j]['name']+' / '+manifest['instances'][i]['name'])
            if a.distToShape(b)[0]<=EPS:
                contacts.append([j,i])
    volume=sum(s.Volume for s in shapes)
    bounds=cad.bounds(Part.makeCompound(shapes))
    verify_geometry(root.Shape,count,volume,bounds)
    project,step=folder/'model.FCStd',folder/'model.step'
    doc.saveAs(str(project))
    Import.export([root],str(step))
    App.closeDocument(doc.Name)
    doc=App.openDocument(str(project))
    doc.recompute()
    links=[obj for obj in doc.Assembly.Group if obj.TypeId=='App::Link']
    if len(links)!=count or len(set(link.LinkedObject.Name for link in links))!=len(model['parts']):
        raise ValueError('可编辑装配未保留构件引用关系')
    verify_geometry(doc.Assembly.Shape,count,volume,bounds)
    App.closeDocument(doc.Name)
    verify_geometry(Part.read(str(step)),count,volume,bounds)
    # STEP must retain occurrence records rather than returning an unstructured compound.
    if step.read_text(encoding='ascii',errors='replace').count('NEXT_ASSEMBLY_USAGE_OCCURRENCE') < count:
        raise ValueError('STEP 缺少装配实例层级')
    summary={'solids':count,'definitions':len(model['parts']),'volume':volume,'bounds':bounds,'contacts':contacts}
    manifest['summary']=summary
    with ZipFile(folder/'components.zip','w',ZIP_DEFLATED) as archive:
        archive.writestr('assembly.json',json.dumps(manifest,ensure_ascii=False,indent=2))
        for part in manifest['parts']:
            archive.write(folder/part['file'],part['file'])
    return summary


if __name__=='__main__':
    folder=Path(sys.argv[1])
    try:
        result=build(folder,json.loads((folder/'input.json').read_bytes()))
    except Exception as exc:
        result={'error':str(exc)}
    (folder/'result.json').write_text(json.dumps(result,ensure_ascii=False,allow_nan=False),encoding='utf8')
