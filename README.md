# XY 工程工作台

在本机看图、量尺寸、还原图纸、建模和拆分装配。用浏览器打开一个工作台，就能把生成的 STEP 或 DXF 送入 XYCAD，继续测量、查看装配结构或导出三视图。无需注册，图纸由本机处理。

## 使用与分发

**本项目原创部分可免费使用、商用和闭源二次开发，无需公开源码。** 对外分发原版或衍生版时，只需在 README、随附说明或产品“关于”页等接收者可见的位置，注明一次原始仓库地址。

> 原始仓库　<https://github.com/zhao960728-crypto/xy-engineering-workbench>

整套工作台和单独模块均可使用上面的地址。仅内部使用或向客户交付生成的图纸、模型、报告时，无需在成果上署名或加水印。

原有 MIT 授权继续有效，第三方组件按各自许可使用。详见[授权全文](LICENSE)和[组件出处](NOTICE)。

## 快速开始

安装 Node.js 22.2 或更高版本，运行以下命令。查看器和折弯计算无需 npm 依赖。

```sh
git clone https://github.com/zhao960728-crypto/xy-engineering-workbench.git
cd xy-engineering-workbench
npm start
```

打开 [工作台](http://127.0.0.1:4173/)，从「看图与测量」进入「查看样图」。也可以直接打开 [XYCAD](http://127.0.0.1:4173/viewer) 或 [折弯展开](http://127.0.0.1:4173/bending-calculator/index.html)。

## 安装建模与图纸处理环境

使用两个解释器。普通 Python 负责图纸处理和 CadQuery 几何运算，FreeCAD 自带的 Python 负责参数化建模和回读。以下为 Windows PowerShell 示例。在仓库根目录执行，按安装位置修改 FreeCAD 路径。

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
$env:XY_PYTHON = (Resolve-Path .\.venv\Scripts\python.exe).Path
$env:FREECAD_PYTHON = 'C:\Program Files\FreeCAD 1.1\bin\python.exe'
& $env:FREECAD_PYTHON -c "import FreeCAD, Part, Sketcher, Import"
npm start
```

Windows 也可运行 `.\start.ps1`，自动使用仓库下的虚拟环境，并在本地固定磁盘的 Program Files 目录中查找 FreeCAD 1.1。已有环境变量优先。

已在 Windows、Python 3.10 与 FreeCAD 1.1 上验证。更改环境变量后需从同一终端重启工作台。可用 `XYCAD_PORT` 更换端口。其他系统可将 `XY_PYTHON` 和 `FREECAD_PYTHON` 指向对应解释器的绝对路径。

## 一块带孔板的完整流程

1. 打开「零件建模」，载入示例并生成。默认板长 80 mm、宽 40 mm、厚 5 mm，有一个直径 10 mm 的通孔。回读结果应为 1 个实体，体积约 15,607.301 mm³。
2. 下载可编辑的 FCStd 和交换用的 STEP。点击「打开 model.step 预览与测量」，在三维视图中核对外包尺寸和孔位，选择「生成整套三视图」，按需导出 DXF 或 PDF。
3. 将 STEP 放进「STEP 核对」，查看实体数、体积、边界和预览。切换到「装配建模」，用双板示例生成总装，再到「装配拆分」读取总装 STEP，预期为 1 种零件、共 2 件。

## 工具与产物

| 工具 | 输入与输出 | 运行环境 |
| --- | --- | --- |
| 看图与测量 | DXF、部分 DWG、STEP、STL 等，支持图层、测量、重量估算和三视图 | Node.js，三维需要 WebGL 2 |
| 图纸还原 | PDF 或图片 → 原稿、逐页 PNG、来源记录和可提取的矢量线稿 DXF | 普通 Python |
| DXF 回读 | 实体、图层、标注、坐标 JSON 和 PNG | 普通 Python |
| 零件与装配建模 | [零件](examples/plate/input.json) / [装配](examples/assembly/input.json) 参数 → STEP、FCStd 或装配明细包 | FreeCAD |
| DXF 转 STEP | 有明确单位和闭合轮廓的等厚零件，导出 STEP、网格和核对结果 | 普通 Python + FreeCAD |
| STEP 核对 | 几何回读、实体数、边界尺寸、体积和网格 | 普通 Python |
| 曲面修复 | STEP、IGES 或 BREP → 缝合结果、STEP、STL 和诊断记录，默认关闭自动补洞 | 普通 Python |
| 装配拆分 | 独立零件 STEP、数量清单、可识别的钣金展开及参考包 | 普通 Python |
| 折弯展开 | 通用钣金和四种铜排方案，试算展开长度、折弯扣除和折弯线位置 | 浏览器 |

### 使用边界

- PDF 初稿提取描边直线和部分曲线。纸面比例 1∶2 时填 2。文字、填充、遮挡、裁剪、视图比例和孔位仍需对照原稿。扫描图和照片需按已知尺寸重建。完整的前置核对、原生标注、逐页对比和交付流程见 [还原工具](restore/README.md) 和 [核对记录格式](restore/skills/xy-drawing-restore/references/workflow.md)。
- 建模使用明确的几何参数。DXF 试算板厚、材料识别、修复结果与展开 K 因子都应复核。预览网格的测量和投影精度受原文件与解析器影响。加工前请核对原始尺寸、材料、模具和首件实测结果。
- 服务只监听本机回环地址。请只处理可信文件，勿直接暴露到公网。每次最多同时运行 2 个工程任务，结果临时存于系统临时目录，30 分钟后过期。重新运行同一工具会替换该工具的结果，请先下载。异常退出可能留下临时文件。
- 工作台文件上限为 32 MiB，DXF 建模为 4 MiB，参数 JSON 为 512 KiB。看图器另有[资源上限](docs/resource-limits.md)和[兼容性限制](docs/known-limitations.md)。[格式和可选离线组件](docs/formats.md) · [建模脚本](modeling/README.md)

## 测试

```powershell
npm test
.\.venv\Scripts\python.exe -m pip install -r restore/requirements-dev.txt pytest
.\.venv\Scripts\python.exe -m pytest -q engine restore/tests
```

未设置 `FREECAD_PYTHON` 时，Node 测试会跳过 FreeCAD 建模联测。测试使用合成示例，不包含客户原图或生产资料。
