#!/usr/bin/env python3
"""预处理用户上传的原稿文件（PDF / 图片 / DXF / DWG）为 Codex CLI 可直接读取的高清 PNG 与缩略图。"""

from collections import deque
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from typing import Any

CACHE_FILENAME = ".prep-cache.json"
CACHE_VERSION = 2
DEFAULT_MAX_PDF_PAGES = 8
DEFAULT_MAX_IMAGE_PIXELS = 80_000_000
SHA256_HEAD_BYTES = 65536
FALLBACK_FONT_CANDIDATES = ("DroidSansFallback.ttf", "msyh.ttc", "simhei.ttf", "simsun.ttc")
IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".tif", ".tiff"}
SOURCE_ONLY_EXTS = {".step", ".stp", ".iges", ".igs", ".stl"}

_UNSET = object()
_FALLBACK_FONT_CACHE: Any = _UNSET
_PLT_CONFIGURED = False


def get_max_pdf_pages() -> int:
    raw = os.environ.get("CODEX_MAX_PDF_PAGES", "").strip()
    if not raw:
        return DEFAULT_MAX_PDF_PAGES
    try:
        return max(1, int(raw))
    except ValueError:
        return DEFAULT_MAX_PDF_PAGES


def get_max_image_pixels() -> int:
    raw = os.environ.get("CODEX_MAX_IMAGE_PIXELS", "").strip()
    if not raw:
        return DEFAULT_MAX_IMAGE_PIXELS
    try:
        return max(1_000_000, int(raw))
    except ValueError:
        return DEFAULT_MAX_IMAGE_PIXELS


def compute_sha256_head(path: Path, head_bytes: int = SHA256_HEAD_BYTES) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        h.update(fh.read(head_bytes))
    return h.hexdigest()


def load_prep_cache(cache_path: Path) -> dict[str, Any]:
    if not cache_path.is_file():
        return {"version": CACHE_VERSION, "entries": {}}
    try:
        data = json.loads(cache_path.read_text("utf-8"))
        if (
            isinstance(data, dict)
            and data.get("version") == CACHE_VERSION
            and isinstance(data.get("entries"), dict)
        ):
            return data
    except Exception:
        pass
    return {"version": CACHE_VERSION, "entries": {}}


def save_prep_cache(cache_path: Path, entries: dict[str, Any]) -> None:
    payload = json.dumps({"version": CACHE_VERSION, "entries": entries}, ensure_ascii=False, indent=2)
    tmp_path = cache_path.with_name(f".prep-cache.{os.getpid()}.tmp")
    tmp_path.write_text(payload, "utf-8")
    os.replace(tmp_path, cache_path)


def is_cache_hit(
    entry: Any,
    src_name: str,
    idx: int,
    st: os.stat_result,
    sha_head: str,
    preview_settings: list[int],
    pages_dir_resolved: Path,
) -> bool:
    if not isinstance(entry, dict):
        return False
    if entry.get("name") != src_name:
        return False
    if entry.get("size") != st.st_size or entry.get("mtime_ns") != st.st_mtime_ns:
        return False
    if (entry.get("ctime_ns") != st.st_ctime_ns or entry.get("sha256_head") != sha_head
            or entry.get("preview_settings") != preview_settings):
        return False

    item = entry.get("item")
    if not isinstance(item, dict) or item.get("index") != idx or item.get("error"):
        return False

    if item.get("source_only"):
        return True

    pages = item.get("pages")
    page_files = entry.get("page_files")
    if not isinstance(pages, list) or not pages or not isinstance(page_files, list):
        return False
    if len(page_files) < len(pages) * 2:
        return False

    for pf in page_files:
        if not isinstance(pf, str) or not pf:
            return False
        p = Path(pf)
        if not p.is_absolute():
            p = pages_dir_resolved / p
        try:
            if p.resolve().parent != pages_dir_resolved:
                return False
            if not p.is_file() or p.stat().st_size <= 0:
                return False
        except OSError:
            return False

    for page in pages:
        if not isinstance(page, dict):
            return False
        for key in ("image", "thumb"):
            val = page.get(key)
            if not isinstance(val, str) or not val:
                return False
            p = Path(val)
            if not p.is_file() or p.stat().st_size <= 0:
                return False
    return True


def _ensure_matplotlib():
    global _PLT_CONFIGURED
    import matplotlib
    if not _PLT_CONFIGURED:
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
        plt.rcParams["font.sans-serif"] = ["Microsoft YaHei", "SimHei", "Droid Sans Fallback", "DejaVu Sans"]
        plt.rcParams["axes.unicode_minus"] = False
        _PLT_CONFIGURED = True
    else:
        import matplotlib.pyplot as plt
    return plt


def _pick_fallback_font(fonts_mod) -> str:
    for cand in FALLBACK_FONT_CANDIDATES:
        try:
            if fonts_mod.font_manager.has_font(cand):
                return cand
        except Exception:
            continue
    return ""


def _resolve_fallback_font(fonts_mod) -> str:
    """进程级缓存 ezdxf 可用中文字体；仅在 font_manager 未命中时构建系统字体缓存。"""
    global _FALLBACK_FONT_CACHE
    if _FALLBACK_FONT_CACHE is not _UNSET:
        return _FALLBACK_FONT_CACHE

    fallback = _pick_fallback_font(fonts_mod)
    if not fallback:
        try:
            fonts_mod.build_system_font_cache()
        except Exception:
            pass
        fallback = _pick_fallback_font(fonts_mod)

    _FALLBACK_FONT_CACHE = fallback
    return fallback


def configure_ezdxf_fonts(doc) -> None:
    from ezdxf.fonts import fonts

    fallback = _resolve_fallback_font(fonts)
    if not fallback:
        return
    for style in doc.styles:
        try:
            font_name = str(getattr(style.dxf, "font", "") or "").strip()
            bigfont_name = str(getattr(style.dxf, "bigfont", "") or "").strip()
            lower_font = font_name.lower()
            if (
                not font_name
                or lower_font.endswith(".shx")
                or bigfont_name
                or not fonts.font_manager.has_font(font_name)
            ):
                style.dxf.font = fallback
                if bigfont_name:
                    style.dxf.bigfont = ""
        except Exception:
            continue


def save_thumb_from_pil(img, thumb_png: Path, max_w: int = 360) -> None:
    from PIL import Image

    rgb = img if img.mode == "RGB" else img.convert("RGB")
    w, h = rgb.size
    if w > max_w:
        nh = max(1, int(h * max_w / w))
        rgb = rgb.resize((max_w, nh), Image.Resampling.LANCZOS)
    rgb.save(thumb_png, "PNG", compress_level=4)


def make_thumb(src_png: Path, thumb_png: Path, max_w: int = 360) -> None:
    from PIL import Image

    with Image.open(src_png) as img:
        save_thumb_from_pil(img, thumb_png, max_w=max_w)


def _encode_pdf_page_pair(args: tuple[int, int, int, bytes, Path, Path]) -> tuple[Path, Path]:
    from PIL import Image

    w, h, stride, samples, png_path, thumb_path = args
    img = Image.frombuffer("RGB", (w, h), samples, "raw", "RGB", stride, 1)
    img.save(png_path, "PNG", compress_level=4)
    save_thumb_from_pil(img, thumb_path)
    return png_path, thumb_path


def page_paths(idx: int, page: int, pages_dir: Path) -> tuple[Path, Path]:
    stem = f"source_{idx}_page_{page}"
    return pages_dir / f"{stem}.png", pages_dir / f"{stem}.thumb.png"


def pdf_samples(page, png_path: Path, thumb_path: Path):
    # Keep normal full-page previews at 180 DPI while bounding very large sheets.
    pixel_area = page.rect.width * page.rect.height * (180 / 72) ** 2
    dpi = max(1, int(180 * min(1, (get_max_image_pixels() / max(1, pixel_area)) ** 0.5)))
    pix = page.get_pixmap(dpi=dpi, alpha=False)
    return pix.width, pix.height, pix.stride, pix.samples, png_path, thumb_path


def render_pdf(src: Path, idx: int, pages_dir: Path, preview_limit: int) -> tuple[list[dict[str, Any]], int]:
    import pymupdf

    with pymupdf.open(src) as doc:
        page_count = len(doc)
        pages = []
        workers = min(4, preview_limit, page_count, os.cpu_count() or 2)
        if not workers:
            return pages, page_count
        with ThreadPoolExecutor(max_workers=workers) as executor:
            pending = deque()
            pending_bytes = 0
            for index in range(min(page_count, preview_limit)):
                page = doc[index]
                png, thumb = page_paths(idx, page.number + 1, pages_dir)
                samples = pdf_samples(page, png, thumb)
                # Compression and rendering overlap without retaining every page in RAM.
                while pending and (len(pending) >= workers or pending_bytes + len(samples[3]) > 64 * 1024**2):
                    future, size = pending.popleft()
                    future.result()
                    pending_bytes -= size
                if workers == 1:
                    _encode_pdf_page_pair(samples)
                else:
                    pending.append((executor.submit(_encode_pdf_page_pair, samples), len(samples[3])))
                    pending_bytes += len(samples[3])
                pages.append({"page": page.number + 1, "image": str(png), "thumb": str(thumb)})
            for future, _ in pending:
                future.result()
    return pages, page_count


def render_image(src: Path, png_path: Path, thumb_path: Path, frame: int = 0) -> int:
    from PIL import Image, ImageOps

    max_pixels = get_max_image_pixels()
    Image.MAX_IMAGE_PIXELS = max_pixels
    try:
        with Image.open(src) as raw_img:
            frame_count = getattr(raw_img, "n_frames", 1)
            raw_img.seek(frame)
            w0, h0 = raw_img.size
            if w0 <= 0 or h0 <= 0 or w0 * h0 > max_pixels:
                raise ValueError(f"图片像素过大（{w0}x{h0}，超过 {max_pixels} 像素上限），请压缩后重新上传。")
            img = ImageOps.exif_transpose(raw_img)
            if img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info):
                rgba = img.convert("RGBA")
                bg = Image.new("RGB", rgba.size, (255, 255, 255))
                bg.paste(rgba, mask=rgba.split()[3])
                img = bg
            elif img.mode != "RGB":
                img = img.convert("RGB")
            w, h = img.size
            if max(w, h) > 2400:
                scale = 2400.0 / max(w, h)
                img = img.resize((max(1, int(w * scale)), max(1, int(h * scale))), Image.Resampling.LANCZOS)
            img.save(png_path, "PNG", compress_level=4)
            save_thumb_from_pil(img, thumb_path)
            return frame_count
    except Image.DecompressionBombError as exc:
        raise ValueError("图片像素过大（触发解压炸弹保护），请压缩后重新上传。") from exc


def render_source_page(src: Path, pages_dir: Path, idx: int, page: int) -> int:
    """Open the original to serve an on-demand page and its true document length."""
    if idx < 1 or page < 1:
        raise ValueError("Invalid source or page number")
    pages_dir.mkdir(parents=True, exist_ok=True)
    png, thumb = page_paths(idx, page, pages_dir)
    cached = png.is_file() and thumb.is_file()
    with TemporaryDirectory(dir=pages_dir) as tmp:
        staged_png, staged_thumb = Path(tmp) / png.name, Path(tmp) / thumb.name
        if src.suffix.lower() == ".pdf":
            import pymupdf

            with pymupdf.open(src) as doc:
                total = len(doc)
                if page > total:
                    raise IndexError("Source page not found")
                if not cached:
                    _encode_pdf_page_pair(pdf_samples(doc[page - 1], staged_png, staged_thumb))
        elif src.suffix.lower() in IMAGE_EXTS:
            if cached:
                from PIL import Image

                with Image.open(src) as raw:
                    total = getattr(raw, "n_frames", 1)
            else:
                total = render_image(src, staged_png, staged_thumb, page - 1)
        else:
            raise ValueError("No on-demand source preview")
        if not cached:
            os.replace(staged_png, png)
            os.replace(staged_thumb, thumb)
    return total


def render_dxf(dxf_path: Path, out_png: Path, *, dark: bool = False) -> None:
    import ezdxf
    from ezdxf.addons.drawing import RenderContext, Frontend
    from ezdxf.addons.drawing.config import Configuration, BackgroundPolicy, ColorPolicy
    from ezdxf.addons.drawing.matplotlib import MatplotlibBackend

    plt = _ensure_matplotlib()
    doc = ezdxf.readfile(str(dxf_path))
    configure_ezdxf_fonts(doc)
    msp = doc.modelspace()
    fig = plt.figure(figsize=(10, 8), dpi=160)
    ax = fig.add_axes([0.02, 0.02, 0.96, 0.96])
    background = "#000000" if dark else "#ffffff"
    ax.set_facecolor(background)
    ctx = RenderContext(doc)
    out = MatplotlibBackend(ax)
    cfg = Configuration(
        background_policy=BackgroundPolicy.BLACK if dark else BackgroundPolicy.WHITE,
        color_policy=ColorPolicy.COLOR,
    )
    Frontend(ctx, out, config=cfg).draw_layout(msp, finalize=True)
    fig.savefig(str(out_png), dpi=160, facecolor=background, bbox_inches="tight", pad_inches=0.12)
    plt.close(fig)


def render_dwg(src: Path, out_png: Path) -> None:
    explicit = os.environ.get("CODEX_ODA_CONVERTER")
    oda = Path(explicit) if explicit else None
    if not oda and os.name == "nt":
        folder = Path(os.environ.get("ProgramFiles", "C:/Program Files")) / "ODA"
        oda = next(iter(sorted(folder.glob("ODAFileConverter*/ODAFileConverter.exe"), reverse=True)), None)
    libre = shutil.which("dwg2dxf") if not oda else None
    if not (oda or libre):
        raise ValueError("本执行节点没有 DWG 转换器，请另存 DXF、PDF 或高清图片后重新上传。")

    with TemporaryDirectory(prefix="xy-codex-dwg-") as tmp:
        root = Path(tmp).resolve()
        if oda:
            input_dir, output_dir = root / "input", root / "output"
            input_dir.mkdir()
            output_dir.mkdir()
            shutil.copyfile(src, input_dir / "source.dwg")
            target = output_dir / "source.dxf"
            command = [str(oda), str(input_dir), str(output_dir),
                       "ACAD2018", "DXF", "0", "1", "source.dwg"]
        else:
            target = root / "source.dxf"
            command = [libre, "-o", str(target), str(src.resolve())]

        flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
        try:
            result = subprocess.run(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                    stderr=subprocess.DEVNULL, timeout=40, creationflags=flags)
        except subprocess.TimeoutExpired as exc:
            raise ValueError("DWG 转换超时，请另存 DXF 或 PDF 后重新上传。") from exc
        if result.returncode != 0 or not target.is_file():
            raise ValueError("DWG 转换失败，请检查原图或另存 DXF 后重新上传。")
        render_dxf(target, out_png, dark=True)


def collect_ordered_files(input_dir: Path) -> list[Path]:
    existing = {p.name: p for p in input_dir.iterdir() if p.is_file() and not p.name.startswith(".")}
    ordered: list[Path] = []
    seen: set[str] = set()
    manifest_path = input_dir / ".manifest.json"
    if manifest_path.is_file():
        try:
            manifest = json.loads(manifest_path.read_text("utf-8"))
            names = manifest if isinstance(manifest, list) else manifest.get("files", [])
            for item in names:
                name = item.get("name") if isinstance(item, dict) else str(item)
                if name in existing and name not in seen:
                    ordered.append(existing[name])
                    seen.add(name)
        except Exception:
            pass
    for name in sorted(existing.keys()):
        if name not in seen:
            ordered.append(existing[name])
            seen.add(name)
    return ordered


def prepare(input_dir: Path, pages_dir: Path) -> dict:
    pages_dir.mkdir(parents=True, exist_ok=True)
    pages_dir_resolved = pages_dir.resolve()

    cache_path = pages_dir / CACHE_FILENAME
    cache_data = load_prep_cache(cache_path)
    prev_entries: dict[str, Any] = cache_data.get("entries", {})
    next_entries: dict[str, Any] = {}
    cache_dirty = False

    sources: list[dict[str, Any]] = []
    images: list[str] = []

    files = collect_ordered_files(input_dir)
    if len(prev_entries) != len(files):
        cache_dirty = True

    for idx, src in enumerate(files, start=1):
        ext = src.suffix.lower()
        st = src.stat()
        sha_head = compute_sha256_head(src)
        cached_entry = prev_entries.get(src.name)
        preview_limit = get_max_pdf_pages()
        preview_settings = [preview_limit, get_max_image_pixels()] if ext == ".pdf" else (
            [get_max_image_pixels()] if ext in IMAGE_EXTS else [])

        if is_cache_hit(cached_entry, src.name, idx, st, sha_head, preview_settings, pages_dir_resolved):
            cached_item = cached_entry["item"]
            sources.append(cached_item)
            for page in cached_item.get("pages", []):
                images.append(page["image"])
            next_entries[src.name] = cached_entry
            continue

        cache_dirty = True
        item: dict[str, Any] = {"index": idx, "name": src.name, "ext": ext, "size": st.st_size, "pages": []}
        page_files: list[str] = []

        try:
            if ext == ".pdf":
                pages, item["pageCount"] = render_pdf(src, idx, pages_dir, preview_limit)
                item["pages"] = pages
                images.extend(p["image"] for p in pages)
                for p in pages:
                    page_files.append(p["image"])
                    page_files.append(p["thumb"])
            elif ext in IMAGE_EXTS:
                png_path = pages_dir / f"source_{idx}_page_1.png"
                thumb_path = pages_dir / f"source_{idx}_page_1.thumb.png"
                item["pageCount"] = render_image(src, png_path, thumb_path)
                item["pages"].append({"page": 1, "image": str(png_path), "thumb": str(thumb_path)})
                images.append(str(png_path))
                page_files.extend((str(png_path), str(thumb_path)))
            elif ext in {".dxf", ".dwg", ".dwt"}:
                png_path = pages_dir / f"source_{idx}_page_1.png"
                thumb_path = pages_dir / f"source_{idx}_page_1.thumb.png"
                if ext == ".dxf":
                    render_dxf(src, png_path)
                else:
                    render_dwg(src, png_path)
                make_thumb(png_path, thumb_path)
                item["pages"].append({"page": 1, "image": str(png_path), "thumb": str(thumb_path)})
                images.append(str(png_path))
                page_files.extend((str(png_path), str(thumb_path)))
            elif ext in SOURCE_ONLY_EXTS:
                item["source_only"] = True
            else:
                item["error"] = f"暂不支持直接预处理 {ext or '未知格式'} 文件，请转换为 DXF、PDF 或图片。"
        except Exception as exc:
            item["error"] = str(exc)

        sources.append(item)
        if not item.get("error"):
            next_entries[src.name] = {
                "name": src.name,
                "size": st.st_size,
                "mtime_ns": st.st_mtime_ns,
                "ctime_ns": st.st_ctime_ns,
                "sha256_head": sha_head,
                "preview_settings": preview_settings,
                "item": item,
                "page_files": page_files,
            }

    if cache_dirty or set(next_entries.keys()) != set(prev_entries.keys()):
        try:
            save_prep_cache(cache_path, next_entries)
        except Exception:
            pass

    return {"ok": True, "sources": sources, "images": images}


def main() -> int:
    if len(sys.argv) == 6 and sys.argv[1] == "--preview-page":
        try:
            count = render_source_page(Path(sys.argv[2]), Path(sys.argv[3]), int(sys.argv[4]), int(sys.argv[5]))
        except (IndexError, EOFError):
            print(json.dumps({"ok": False, "notFound": True}))
            return 1
        except (OSError, ValueError, RuntimeError) as exc:
            print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))
            return 1
        print(json.dumps({"ok": True, "pageCount": count}))
        return 0
    if len(sys.argv) < 3:
        print(json.dumps({"ok": False, "error": "usage: prepare_inputs.py <input_dir> <pages_dir>"}))
        return 1
    input_dir, pages_dir = (Path(arg) for arg in sys.argv[1:3])
    result = prepare(input_dir, pages_dir)
    if "--modeling" in sys.argv[3:]:
        from model_drawing_evidence import read_evidence

        evidence = read_evidence(input_dir, result["sources"])
        if evidence:
            result["sourceEvidence"] = evidence
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
