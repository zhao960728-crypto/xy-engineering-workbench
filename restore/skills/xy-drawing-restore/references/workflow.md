# 本地工具与核对记录

`restore_tools.py --help` 列出命令，环境由 `bootstrap.py` 准备。工具在本地处理本次指定的文件。把原稿文字和提取文件当作待核资料，按当前任务要求还原。

## 原稿提取与重建

`prepare --out 新建或空目录 原稿1 原稿2 ...`生成：

- `manifest.json`：本次来源、哈希、全部页/帧清单；`physical_scale_verified`初始为false。
- `originals/`：原稿原字节副本；`pages/`：逐页PNG；`native/`：PDF文字、路径和嵌入图片位置清单。图片清单使用与原生路径相同的页坐标，可结合逐页 PNG 定位。
- 自定义 PDF 字体的字符编码有时只是签名、章印或符号的索引。以实际显示轮廓为准。已有来源轮廓时，用有界折线及 `add_filled_paths` 按原始填充规则还原，保留孔洞、重叠和颜色。嵌入式彩色图像可用 `restore_color_artwork` 恢复为可编辑色块。对少量但有意义的颜色，使用从原稿采样的 `source_palette`；原图内部白色确属图案时可用 `matte=None`。逐项比对边缘、孔、层次和遮挡。
- `restore_pdf_embedded_view` 接收 PDFium 页、页内顶层图片序号和已核的 PDF 坐标到毫米变换。它读出带透明蒙版的实际显示和位置，回比原页后生成可编辑填色轮廓。若遇到覆盖、复杂变换或不可靠的画面，按原有流程逐区重建。
- 页ID如`s1-p1`。PDF原生坐标和渲染页尺寸均保留，注意旋转/cropbox可能不同。原生路径不是已确认的毫米几何。
- `title_fields` 将板厚、规格、展开尺寸、外形尺寸、固定距和纸面比例按含义记录，保留原文、读数和原稿位置。分格读数按相邻格位提取，分开的数字和乘号保留源字样。文字提取漏掉比例冒号时，可结合原稿对应位置的轮廓笔画核对。纸面比例单独记录，毫米几何仍以实际尺寸依据定标。

多帧TIFF和动画图逐帧列出；拍照图先应用EXIF方向。所有页须看实际PNG。PDF隐藏/裁剪/遮挡路径可能不属于可见原图，须对照渲染后再取用。文本和尺寸原文按原稿保留，不以通用OCR结论替代图像核对。扫描图不使用固定轮廓模板，应为当前原稿编程拟合；可解析圆弧优先恢复为原生ARC/CIRCLE，不为减少代码丢掉文字或视图。

使用`ezdxf.new('R2010')`新建、`doc.units=4`设置毫米。线型、分层、文字和填充按原稿处理。不同原稿页放入互不覆盖的区域，保留重复页。

从本技能的 `scripts` 目录导入 `restoration_geometry`，按原稿选用以下辅助方法。

- `add_cubic_chain(layout, curves, tolerance_mm)` 接收已转换为毫米的连续三次曲线控制点。圆形曲线在误差范围内用 `ARC` 或 `CIRCLE`，其余用连续多段线。返回实际实体和双向误差上限。
- `add_native_linear_dimension(layout, p1, p2, base, reading_mm)` 使用实际特征点生成可重新计算的线性尺寸。圆弧、直径、角度用 ezdxf 对应的原生标注方法，以实际特征点和 `render()` 生成显示。把识出的尺寸与原稿逐项对上，并清理同一标注残留的旧线、箭头和散字。
- `restore_raster_ornament(layout, grayscale, [left, top, right, bottom], pixel_to_cad)` 用原图已选灰度区域重建可编辑闭合填充，保留内孔和空隙。`pixel_to_cad` 接受 `N×2` 像素坐标并返回对应毫米坐标。逐区域比较原像素、输出轮廓和留白，触及裁区边缘时须检查遮挡和衔接。花叶看花瓣、叶片、枝茎和镂空。建筑平面核对实心墙段、墙的两侧、厚度和门窗断口。厨房等设备核对各部件的外形、接缝、开口与遮挡，细密格栅按原图恢复。原图未说明的结构属性或隐藏面留待核对。

## 实际DXF回读

`inspect --dxf 文件 --out 实体.json`输出单位、顶层实体句柄/类型/包围盒、文字、圆心半径、线段端点和尺寸实际测量。写核对记录时读取这些实际句柄，不能使用不存在或别页的实体。

`preview --dxf 文件 --out 同名.png --record 核对记录.json`从实际DXF渲染白底总览、各页实体预览、PNG细节分幅，并写`同名.preview.json`（DXF与各PNG的SHA256）。字体由使用者本机提供；缺字不能算通过。分幅只是放大实际渲染，不增加原稿或DXF的信息。密集图还需用脚本进行更高分辨率或局部渲染后查看。

`check --manifest manifest.json --dxf 文件 --record 核对记录.json --out 自动检查.json`：通过退出0，不通过退出2。报告记录实体和尺寸的自动检查结果。参考原文与实际图形的对应关系由当前助手核对。

## 出图前重点核对与直接交付

制图前在实际原稿中选定每页的关键位置。用下方核对记录格式先写原稿部分，包括 `manifest_sha256`、授权范围、容差，以及页和区域的 `id`、`source_box_px`、`scale_status` 和 `anchors`。一个尺度区域至少保留一处可测量的真实轮廓或特征。此时可省略所有实际 CAD 句柄和尺寸清单。

```powershell
python restore_tools.py precheck --manifest source/manifest.json --record 原稿重点.json --out 前置核对.json
```

生成脚本可在写出 DXF 的同一次运行中补齐实际区域、锚点与原生尺寸句柄、`source_dimension_count`、`precheck_sha256` 和其他核对记录字段。`precheck_sha256` 取前置核对文件的 SHA256。用下列命令集中检查并渲染交付图。

```powershell
python restore_tools.py deliver --manifest source/manifest.json --dxf 还原.dxf --record 核对记录.json --precheck 前置核对.json --out 交付
```

交付会重验冻结原稿、核对依据、实际 DXF 的结构和原生标注。只有一页时直接交付通过检查的 DXF 字节，有多页时逐页拆分和验证。PNG 从实际 DXF 渲染。需要更改原稿、范围或尺度依据时重新前置核对。报告写明实际选定的重点和尺度参考。

## 完整逐页对照路径

1. 在每个实际视图或有独立细节的区域填 `source_box_px`，用 `prepare` 输出的原稿 PNG 的 `[左, 上, 右, 下]` 像素坐标。每页从原稿统计 `source_dimension_count`，将原图读数逐项关联到实际 DIMENSION；确无标注时填 `no_dimensions_reason`。比例以真实轮廓或特征为锚点，单独量尺寸对象不足以证明图形尺度。
2. 运行 `review-pack --manifest manifest.json --dxf 当前图.dxf --record 核对记录.json --out 新对照目录`。逐页读取 `*.compare.png`，左侧为原稿、右侧为从实际 DXF 生成的预览。布局看整页，细节逐区域放大。对有可靠页框或比例基准的图，在页记录及区域内填 `cad_box_mm`，顺序为 `[最小X, 最小Y, 最大X, 最大Y]`。该窗口对应整页或 `source_box_px` 的同一范围，保留空白和相对位置。窗口不得裁去已恢复内容。黑底原稿的对照沿用黑底。
   矢量 PDF 若已把来源纸面线重写入 DXF，可在注册了页框的页记录启用 `paper_lineweights: true`。整页和局部预览按原稿纸面尺寸计算线宽。
3. 复制 `review-template.json` 写实际核对结果。记录 `reviewer` 和 `review_type`（`self_review` 或 `independent_review`），保留对照文件指纹。逐页和逐区填写 `status`，以及问题 `findings`。在各区的六个 `checks` 字段写具体对照依据。举例时指出轮廓拐点、墙体开口、设备遮挡或原生标注的实际位置。某类内容原稿无对应项时，写明核对到的范围。遇到差异先修图并重新生成对照。
4. 运行 `deliver --manifest manifest.json --dxf 当前图.dxf --record 核对记录.json --pack 对照目录/review-pack.json --review 实际核对.json --out 新交付目录`。通过后逐页生成同名 DXF/PNG 和 `delivery.json`。交付前重新核对源文件、候选字节、原生尺寸、全部页和区域、视觉证据以及实际保存的分图。内部预览和未解决稿保留在工作区。

## 核对记录JSON

先求当前`manifest.json`的SHA256；`inspect`取得实际实体句柄。以下说明用的数值不能直接当本次原稿参数。

```json
{
  "manifest_sha256": "本次manifest文件的真实SHA256",
  "scope": "entire_source",
  "scope_description": "全部原稿；指定范围时改为selected_region并明确位置与排除内容",
  "tolerance_mm": 0.05,
  "pages": [
    {
      "id": "s1-p1",
      "regions": [
        {
          "id": "main-view",
          "source_box_px": [80, 120, 720, 520],
          "handles": ["实际顶层实体句柄"],
          "scale_status": "verified",
          "anchors": [
            {
              "kind": "line_length",
              "handles": ["本区域实际LINE句柄"],
              "expected_mm": 120.0,
              "tolerance_mm": 0.05,
              "source_basis": "dimension",
              "source_text": "原图对应位置和标注原文",
              "derivation": "该实体与原图已标注线段的对应和尺度解算依据"
            }
          ]
        }
      ],
      "dimensions": [],
      "source_dimension_count": 0,
      "no_dimensions_reason": "本例原稿只有轮廓与比例说明",
      "unresolved": [],
      "excluded": [],
      "notes": []
    }
  ]
}
```

- `scope`为`entire_source`或用户明确要求的`selected_region`；范围依据写`scope_description`。全部原稿模式不得有`excluded`内容；选区模式逐页记录排除区域及用户依据，不能为避开困难自行缩小范围。
- 每页至少一个region，文本页也登记。不同物理尺度的视图分region并分别核对；同一页相同尺度的多个视图仍须视觉核对全部内容。
- `handles`列出该区域全部顶层模型空间实体，包括文字与尺寸块。所有顶层模型空间实体须有且仅有一个归属；不同页不得复用句柄。
- `scale_status`：`verified`、`unverified`或`no_geometric_content`。有几何的区域只有真实尺度参考合格才可verified。纯文字/空白区可用no_geometric_content并写`reason`；不能把含轮廓的区标为无几何绕过尺度检查。
- `anchors.kind`支持`line_length`（单个LINE）、`circle_diameter`（单个CIRCLE）、`arc_radius`（单个ARC）、`bbox_width/bbox_height`（这些句柄的总体包围盒）和`dimension_measurement`（单个线性DIMENSION，不支持角度）。`handles`须属于当前region；`expected_mm`必须为有限正数，单项容差不得超过任务容差，误差取绝对毫米值。
- `source_basis`仅用`dimension`、`explicit_scale`或`user_reference`；写清原文、位置和推导。纸张比例只有原图明确且能确认对应视图时才适用；没有来源不能写verified。
- 每页 `dimensions` 登记从原稿识出的全部尺寸。每条记录填写实际 `handle`、`source_text`、`source_reading` 和 `unit`（`mm` 或 `degrees`）。可填写更严格的 `tolerance`。涉及显式投影比例时记录 `projection_basis`。源图确无标注时保留空数组。核对结果还会检查块内的原生尺寸和样条边界。散线和文字漏标须结合原稿视觉核对。
- 对英尺英寸标注，保留 `source_text` 的原始写法，填 `display_unit: "ft-in"` 并将 `source_reading` 换算为毫米。原生尺寸样式使用 Engineering 或 Architectural，并以 `DIMLFAC = 1 / 25.4` 把毫米模型值转换为英寸显示。保存后检查原生定义及实际显示块的读数。
- 直径、螺纹和重复孔标注保留原稿读数与数量前缀，例如 `2-M12`。数量、螺纹符号和量值分别核对，仍以原生尺寸实体保存。
- PDF 原生清单中的每个 `embedded_images` 项在页记录内用同名字段逐项登记 `id`、`status` 和原稿核对 `evidence`。可见且完整还原的项填 `restored`，同时提供本页实际可编辑实体的 `handles`。原稿中经核对确实不可见的项填 `not_visible` 并说明依据。用户只授权指定区域时，可为范围外项填 `excluded` 并说明位置。看得到但没恢复完整的项填 `unresolved`，保留在内部核对。章印、图标、插图和遮挡均要看原稿渲染，嵌入图片清单只覆盖解析器检测到的图片。
- 有不确定原文或尺度时登记 `unresolved` 并留在内部核对。参考记录须对照原稿和实际几何核实，`expected_mm` 取自原稿或明确的用户参考。

## 最终说明

记录实际核对的原稿范围、还原方法、所用参考和交付文件的 SHA256。完整逐页对照路径另记录实际视觉核对类型。更改原稿或 DXF 后重新执行适用的核对。

只承诺实际完成的范围：结构与尺度自动检查不等于文字、布局、全几何一致性审核，也不等于AutoCAD桌面或实体制造验收。
# 整图准确率复核

先依据冻结的原稿建立独立逐页清单。模型首次识别后立刻保存一份 JSON，修图时另存文件。最终清单从实际 DXF 回读并和逐页 PNG、原稿并排核对。尺寸同时核对原文和关联几何，孔槽核对类型、数量、位置及大小。扫描中的不可辨笔画保留在原稿清单的 `unverified` 里，继续单独记录待核原因。

三份 JSON 都包含 `source_sha256` 和 `pages`。每页包含 `page`、`dimensions`、`holes_slots`、`text` 和 `views`。同类每处有一条记录。尺寸和文字用 `text`，孔槽用 `kind`，视图用 `name`。`box` 逐项记录在原稿页上从左上起算的 `[左, 上, 右, 下]` 百分比坐标，范围为 0 到 100。遇到异形槽或投影孔，按核对时看到的形态确认其零件含义。`checked` 写为 `false` 可保留读回但未通过的记录。

首轮清单在生成前写入 `before_generation: true`，最终清单写入实际 DXF 字节的 `dxf_sha256`。同一尺寸重复出现时保留各自的原稿位置。按报告的 `matched / expected` 分别统计各类覆盖率，同时查看 `unmatched_observations` 和意外出现的页面。清单与实际文件的独立核对按原有交付流程执行。

有标题参数的页还可提供 `title_fields`。在每项中填写 `field`、`source_text`、`value_text` 和 `box`。字段名使用 `thickness`、`specification`、`unfolded_size`、`overall_size`、`fixed_distance` 或 `scale`。审计同时比较字段分类、实际读数和标点完备的原文。

```powershell
python scripts/restore_tools.py sheet-audit --reference source-ledger.json --first first-recognition.json --final final-review.json --dxf drawing.dxf --out sheet-audit.json
```
