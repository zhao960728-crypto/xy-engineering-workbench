# Copyright 2026 XY (GitHub: zhao960728-crypto)
# SPDX-License-Identifier: LicenseRef-XY-Source
"""Synthetic regressions for whole-sheet matching and transparent PDF views."""

import json
from pathlib import Path
import subprocess
import sys
import tempfile

import ezdxf
from PIL import Image, ImageDraw
from pypdfium2 import PdfDocument
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen import canvas


SCRIPTS = Path(__file__).resolve().parents[1] / 'skills' / 'xy-drawing-restore' / 'scripts'
sys.path.insert(0, str(SCRIPTS))
from restoration_geometry import restore_pdf_embedded_view
from restore_tools import sha
from sheet_audit import evaluate


def mark(text, x):
    return {'text':text, 'box':[x,15,x+2,17]}


def test_sheet_audit():
    expected = {'pages':[{'page':1,'dimensions':[mark('25',10),mark('25',45),mark('Ø8±0.1',60)],
                          'holes_slots':[{'kind':'slot','box':[61,40,63,43]}],
                          'views':[{'name':'main','box':[10,20,60,25]}]}, {'page':2,'text':[mark('NOTE',10)]}]}
    first = {'pages':[{'page':1,'dimensions':[mark('25',10),mark('25',10),mark('Ø8',60)],
                       'holes_slots':[{'kind':'other','view':'轴测图：长圆孔投影','box':[61,40,63,43]}],
                       'views':[{'name':'main','box':[7,14,63,29]}]}]}
    result = evaluate(expected,first)
    assert result['totals']['dimensions']['matched'] == 1
    assert result['totals']['views']['matched'] == 1
    assert result['totals']['holes_slots']['matched'] == 1
    assert result['totals']['text']['matched'] == 0

    with tempfile.TemporaryDirectory() as folder:
        folder = Path(folder)
        dxf = folder/'drawing.dxf'
        ezdxf.new('R2013').saveas(dxf)
        original = '1'*64
        stored = ({**expected,'source_sha256':original},
                  {**first,'source_sha256':original,'before_generation':True},
                  {**expected,'source_sha256':original,'dxf_sha256':sha(dxf)})
        records = [folder/(kind+'.json') for kind in ('reference','first','final')]
        for path,row in zip(records,stored):
            path.write_text(json.dumps(row),encoding='utf8')
        out = folder/'audit.json'
        cmd = [sys.executable,str(SCRIPTS/'restore_tools.py'),'sheet-audit','--dxf',str(dxf),'--out',str(out)]
        for path in records:
            cmd.extend(('--'+path.stem,str(path)))
        completed = subprocess.run(cmd, capture_output=True, text=True)
        assert completed.returncode == 0, completed.stdout
        report = json.loads(out.read_bytes())
        assert report['final']['totals']['dimensions']['matched'] == 3
        with dxf.open('ab') as stream:
            stream.write(b'\n')
        assert subprocess.run(cmd, capture_output=True).returncode == 2


def test_pdf_embedded_view():
    image = Image.new('RGBA',(160,100),(0,0,0,0))
    draw = ImageDraw.Draw(image)
    draw.rounded_rectangle((16,20,145,80), radius=20, fill=(185,90,42,255))
    draw.ellipse((53,38,85,65),fill=(0,0,0,0))
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder)/'hybrid.pdf'
        pdf = canvas.Canvas(str(path),pagesize=(360,260))
        pdf.drawString(25,220,'Technical view')
        pdf.drawImage(ImageReader(image),120,70,width=100,height=62.5,mask='auto')
        pdf.save()
        with PdfDocument(path) as source:
            doc = ezdxf.new('R2013')
            items = restore_pdf_embedded_view(doc.modelspace(),source[0],1,lambda points: points)
            assert items and {item.dxftype() for item in items} == {'HATCH'}
            assert any(len(item.paths) > 1 for item in items)
            dxf = Path(folder)/'hybrid.dxf'
            doc.saveas(dxf)
            assert not ezdxf.readfile(dxf).audit().errors


if __name__ == '__main__':
    test_sheet_audit()
    test_pdf_embedded_view()
    print('Whole-sheet matching and transparent embedded view passed.')
