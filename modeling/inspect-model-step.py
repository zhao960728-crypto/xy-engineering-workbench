"""Measure the delivered STEP surfaces and project its actual edges for the drawing reviewer."""
import json
import math
from pathlib import Path
import sys



def xyz(v):
    return [round(float(x),6) for x in v]


def bounds(shape):
    b=shape.optimalBoundingBox(False,False)
    return [round(v,6) for v in (b.XMin,b.YMin,b.ZMin,b.XMax,b.YMax,b.ZMax)]


def inspect(file):
    import FreeCAD
    import Part
    shape=Part.read(str(file))
    if shape.isNull() or not shape.isValid() or not shape.Solids:
        raise ValueError('STEP 实体无法复核')
    surfaces=[]
    census={}
    for face in shape.Faces:
        surface=face.Surface
        kind=type(surface).__name__
        census[kind]=census.get(kind,0)+1
        if len(surfaces)>=350: continue
        row={'type':kind,'bounds':bounds(face),'area':round(face.Area,5)}
        for prop in ('Radius','MajorRadius','MinorRadius','SemiAngle','Center','Apex','Axis'):
            v=getattr(surface,prop,None)
            if v is not None:row[prop]=round(v,7) if isinstance(v,(int,float)) else xyz(v)
        surfaces.append(row)
    edges=[]
    for edge in shape.Edges[:900]:
        if edge.Length < 1e-8 or edge.Degenerated:
            continue
        pts=edge.discretize(Number=22)
        edges.append([xyz(v) for v in pts])
    return {'solids':len(shape.Solids),'volume':shape.Volume,'bounds':bounds(shape),'faceCounts':census,
            'surfaces':surfaces,'faceListComplete':len(surfaces)==len(shape.Faces),'edges':edges}


def views(raw, target):
    from PIL import Image, ImageDraw
    edges=raw.pop('edges')
    image=Image.new('RGB',(1200,860),'white')
    draw=ImageDraw.Draw(image)
    for i,(text,project) in enumerate([
        ('TOP X/Y',lambda x,y,z:(x,y)), ('FRONT X/Z',lambda x,y,z:(x,z)),
        ('SIDE Y/Z',lambda x,y,z:(y,z)), ('ISOMETRIC',lambda x,y,z:((x-y)*.7071068,z*.8164966-(x+y)*.4082483))]):
        lines=[[project(*p) for p in edge] for edge in edges]
        flat=[p for line in lines for p in line]
        if not flat: continue
        xs,ys=zip(*flat); x0,x1,y0,y1=min(xs),max(xs),min(ys),max(ys)
        factor=min(550/max(x1-x0,1e-6),365/max(y1-y0,1e-6))
        ox,oy=i%2*600,i//2*430
        draw.text((ox+15,oy+10),text,fill='black')
        for line in lines:
            if len(line)>=2:draw.line([(ox+300+(x-(x0+x1)/2)*factor,oy+222-(y-(y0+y1)/2)*factor) for x,y in line],fill=(24,35,51),width=2)
    image.save(target,quality=92)


if __name__=='__main__':
    if sys.argv[1]=='--views':
        source=Path(sys.argv[2]);data=json.loads(source.read_bytes())
        views(data,sys.argv[3]);source.write_text(json.dumps(data,allow_nan=False),encoding='utf-8')
    else:
        result=inspect(Path(sys.argv[1]))
        Path(sys.argv[2]).write_text(json.dumps(result,allow_nan=False),encoding='utf-8')
