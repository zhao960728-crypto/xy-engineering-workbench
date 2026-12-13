# Copyright 2026 XY (GitHub: zhao960728-crypto)
# SPDX-License-Identifier: LicenseRef-XY-Source
"""Regression coverage for exact punctuation and typed title information."""

from pathlib import Path
import sys
import tempfile

import pdfplumber
from reportlab.pdfbase.pdfdoc import PDFArray, PDFDictionary, PDFName, PDFString
from reportlab.pdfgen import canvas


SCRIPTS=Path(__file__).resolve().parents[1]/'skills/xy-drawing-restore/scripts'
sys.path.insert(0,str(SCRIPTS))
from restoration_fields import title_fields
from restore_tools import pdf_title_fields
from sheet_audit import evaluate


def row(text,box):
    return {'text':text,'box':box}


def test_field_typing():
    recorded=title_fields([
        row('板厚：T1.25mm',[8,13,18,15]), row('规格',[65,80,67,82]),
        row('30*3',[70,80,73,82]), row('展开下料尺寸(mm)',[87,84,95,86]),
        row('314.999991',[83,87,89,89]), row('×',[89.4,87,90.2,89]), row('265.409988',[91,87,98,89]),
        row('厚度：',[75,92,79,94]), row('8',[78.7,93.8,81,95.8]), row('数量500',[13,12,19,14]),
    ])
    assert {r['source_text']:r['field'] for r in recorded}=={
        '板厚：T1.25mm':'thickness','规格 30*3':'specification',
        '展开下料尺寸(mm) 314.999991×265.409988':'unfolded_size','厚度： 8':'thickness'}
    assert len(next(x for x in recorded if x['field']=='unfolded_size')['source_parts'])==4
    expected={'pages':[{'page':1,'title_fields':recorded}]}
    misplaced={'pages':[{'page':1,'text':[row(x['source_text'],x['box']) for x in recorded]}]}
    assert evaluate(expected,misplaced)['totals']['title_fields']['matched']==0


def test_visible_punctuation():
    with tempfile.TemporaryDirectory() as directory:
        for draw in (False,True):
            source=Path(directory)/f'annotation-{draw}.pdf'
            doc=canvas.Canvas(str(source),pagesize=(200,100))
            doc.drawString(10,10,'Title block')
            doc._addAnnotation(PDFDictionary({'Subtype':PDFName('Square'),'Rect':PDFArray([20,51,65,70]),
                                              'Contents':PDFString('SCALE:1:1')}))
            if draw:
                for x in (45,55):
                    doc.line(x,64,x,62)
                    doc.line(x,60,x,58)
            doc.save()
            with pdfplumber.open(source) as pdf:
                received=pdf_title_fields(pdf.pages[0])
            assert bool(received)==draw
            if draw:
                assert received[0]['source_text']=='SCALE:1:1'
                expected={'pages':[{'page':1,'title_fields':received}]}
                wrong={'pages':[{'page':1,'title_fields':[{**received[0],'source_text':'SCALE1:1'}]}]}
                assert evaluate(expected,wrong)['totals']['title_fields']['matched']==0


if __name__=='__main__':
    test_field_typing()
    test_visible_punctuation()
    print('Typed title fields, split unfolding values and literal punctuation passed.')
