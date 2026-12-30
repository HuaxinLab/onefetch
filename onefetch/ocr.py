"""Cross-platform local-first OCR for OneFetch (macOS / Windows / Linux + cloud fallback).

Priority order (local-first):
1. macOS: Apple Vision Framework (zero-install native OCR via Swift `VNRecognizeTextRequest`)
2. Cross-platform: RapidOCR (`rapidocr-onnxruntime`, lightweight CPU ONNX, great for Chinese/English)
3. Windows: native WinRT OCR (`Windows.Media.Ocr` via PowerShell, zero-install)
4. Cross-platform: Tesseract CLI (`tesseract`, supports `chi_sim+eng`)
5. Cloud fallback: OpenAI-compatible Vision LLM API (`ONEFETCH_OCR_API_KEY`)

Controlled via environment variables:
- ONEFETCH_OCR_BACKEND: auto (default) | macos-vision | rapidocr | winrt | tesseract | cloud | off
- ONEFETCH_OCR_API_BASE / ONEFETCH_OCR_API_KEY / ONEFETCH_OCR_API_MODEL
"""

from __future__ import annotations

import asyncio
import base64
import importlib.util
import os
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote

from onefetch.http import create_async_client

IS_WIN = sys.platform == "win32"
IS_MAC = sys.platform == "darwin"
NO_WINDOW = 0x08000000 if IS_WIN else 0

_MACOS_VISION_SWIFT = r"""
import Foundation
import Vision
import AppKit

guard CommandLine.arguments.count > 1 else { exit(2) }
let path = CommandLine.arguments[1]
guard let img = NSImage(contentsOfFile: path),
      let cgImg = img.cgImage(forProposedRect: nil, context: nil, hints: nil) else {
    fputs("Failed to load image\n", stderr)
    exit(1)
}

let request = VNRecognizeTextRequest()
request.recognitionLevel = .accurate
request.usesLanguageCorrection = true
request.recognitionLanguages = ["zh-Hans", "zh-Hant", "en-US"]

let handler = VNImageRequestHandler(cgImage: cgImg, options: [:])
do {
    try handler.perform([request])
    let observations = request.results ?? []
    for obs in observations {
        if let top = obs.topCandidates(1).first {
            print(top.string)
        }
    }
} catch {
    fputs("\(error)\n", stderr)
    exit(1)
}
"""

_WINDOWS_WINRT_PS = r"""
param([string]$ImagePath)
Add-Type -AssemblyName System.Runtime.WindowsRuntime
$null = [Windows.Storage.StorageFile, Windows.Storage, ContentType=WindowsRuntime]
$null = [Windows.Graphics.Imaging.BitmapDecoder, Windows.Graphics.Imaging, ContentType=WindowsRuntime]
$null = [Windows.Media.Ocr.OcrEngine, Windows.Foundation, ContentType=WindowsRuntime]

function Await($WinRtTask, $ResultType) {
    $asTaskGeneric = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
        $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1'
    })[0]
    $asTask = $asTaskGeneric.MakeGenericMethod($ResultType)
    $netTask = $asTask.Invoke($null, @($WinRtTask))
    $netTask.Wait(-1) | Out-Null
    return $netTask.Result
}

$file = Await ([Windows.Storage.StorageFile]::GetFileFromPathAsync($ImagePath)) ([Windows.Storage.StorageFile])
$stream = Await ($file.OpenAsync([Windows.Storage.FileAccessMode]::Read)) ([Windows.Storage.Streams.IRandomAccessStream])
$decoder = Await ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($stream)) ([Windows.Graphics.Imaging.BitmapDecoder])
$bitmap = Await ($decoder.GetSoftwareBitmapAsync()) ([Windows.Graphics.Imaging.SoftwareBitmap])
$engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromUserProfileLanguages()
if ($null -eq $engine) { exit 2 }
$result = Await ($engine.RecognizeAsync($bitmap)) ([Windows.Media.Ocr.OcrResult])
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
foreach ($line in $result.Lines) {
    Write-Output $line.Text
}
"""


@dataclass(slots=True)
class OcrResult:
    text: str
    backend: str
    error: str = ""


def _cloud_api_key() -> str:
    key = (os.environ.get("ONEFETCH_OCR_API_KEY") or "").strip()
    if key:
        return key
    try:
        from onefetch.secret_store import get_secret

        return (get_secret("ocr_api_key") or "").strip()
    except Exception:
        return ""


def _has_macos_swift() -> bool:
    if not IS_MAC:
        return False
    if not (shutil.which("swiftc") or shutil.which("swift")):
        return False
    try:
        res = _run_subprocess(["xcode-select", "-p"], timeout=5)
        return res.returncode == 0 and bool((res.stdout or "").strip())
    except Exception:
        return False


def detect_ocr_backends() -> list[dict[str, object]]:
    backends: list[dict[str, object]] = []
    if IS_MAC and importlib.util.find_spec("Vision") is not None:
        backends.append({"id": "macos-vision", "kind": "local", "platform": "macOS native Vision (PyObjC)"})
    elif _has_macos_swift():
        backends.append({"id": "macos-vision", "kind": "local", "platform": "macOS native Vision (Swift)"})
    if importlib.util.find_spec("rapidocr_onnxruntime") is not None:
        backends.append({"id": "rapidocr", "kind": "local", "platform": "cross-platform"})
    if IS_WIN and (shutil.which("powershell") or shutil.which("pwsh")):
        backends.append({"id": "winrt", "kind": "local", "platform": "Windows native WinRT OCR"})
    if shutil.which("tesseract"):
        backends.append({"id": "tesseract", "kind": "local", "exe": shutil.which("tesseract")})
    if _cloud_api_key():
        backends.append({"id": "cloud", "kind": "cloud"})
    return backends


def ocr_install_hint() -> str:
    if IS_MAC:
        return "macOS 可直接使用系统原生 Vision OCR（需要 Xcode Command Line Tools 的 swift），或安装 rapidocr-onnxruntime。"
    if IS_WIN:
        return "Windows 支持系统原生 WinRT OCR，也推荐安装 rapidocr-onnxruntime：.venv\\Scripts\\python -m pip install rapidocr-onnxruntime"
    return "Linux 推荐安装 rapidocr-onnxruntime：.venv/bin/python -m pip install rapidocr-onnxruntime，或安装 tesseract-ocr + tesseract-ocr-chi-sim。"


def _run_subprocess(cmd: list[str], *, timeout: int = 60) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        creationflags=NO_WINDOW,
    )


def _macos_vision_binary() -> Path | None:
    """Compile and cache the tiny macOS Vision OCR helper once for instant subsequent runs."""
    cache_dir = Path.home() / ".cache" / "onefetch"
    cache_dir.mkdir(parents=True, exist_ok=True)
    bin_path = cache_dir / "macos_vision_ocr_v1"
    if bin_path.is_file() and os.access(bin_path, os.X_OK):
        return bin_path
    swiftc = shutil.which("swiftc")
    if not swiftc:
        return None
    src_path = cache_dir / "macos_vision_ocr_v1.swift"
    src_path.write_text(_MACOS_VISION_SWIFT, encoding="utf-8")
    tmp_bin = cache_dir / "macos_vision_ocr_v1.tmp"
    res = _run_subprocess([swiftc, "-O", str(src_path), "-o", str(tmp_bin)], timeout=120)
    src_path.unlink(missing_ok=True)
    if res.returncode == 0 and tmp_bin.is_file():
        tmp_bin.replace(bin_path)
        return bin_path
    tmp_bin.unlink(missing_ok=True)
    return None


def _ocr_macos_vision(image_path: Path) -> OcrResult:
    # Prefer PyObjC Vision if installed (zero compilation, instant)
    if importlib.util.find_spec("Vision") is not None and importlib.util.find_spec("Quartz") is not None:
        import Quartz  # type: ignore[import-not-found]
        import Vision  # type: ignore[import-not-found]
        from Foundation import NSURL  # type: ignore[import-not-found]

        img_url = NSURL.fileURLWithPath_(str(image_path))
        src = Quartz.CGImageSourceCreateWithURL(img_url, None)
        cg_img = Quartz.CGImageSourceCreateImageAtIndex(src, 0, None) if src else None
        if cg_img is None:
            raise RuntimeError("无法加载图片")
        req = Vision.VNRecognizeTextRequest.alloc().init()
        req.setRecognitionLevel_(Vision.VNRequestTextRecognitionLevelAccurate)
        req.setUsesLanguageCorrection_(True)
        req.setRecognitionLanguages_(["zh-Hans", "zh-Hant", "en-US"])
        handler = Vision.VNImageRequestHandler.alloc().initWithCGImage_options_(cg_img, {})
        ok, err = handler.performRequests_error_([req], None)
        if not ok:
            raise RuntimeError(f"Vision OCR 失败: {err}")
        lines = []
        for obs in req.results() or []:
            cands = obs.topCandidates_(1)
            if cands:
                lines.append(str(cands[0].string()))
        return OcrResult(text="\n".join(lines).strip(), backend="macos-vision")

    bin_path = _macos_vision_binary()
    if bin_path is not None:
        res = _run_subprocess([str(bin_path), str(image_path)], timeout=30)
        if res.returncode != 0:
            raise RuntimeError(f"Vision OCR 失败: {(res.stderr or res.stdout)[-200:]}")
        return OcrResult(text=res.stdout.strip(), backend="macos-vision")

    swift = shutil.which("swift")
    if not swift:
        raise RuntimeError("swift / swiftc 不可用")
    with tempfile.NamedTemporaryFile("w", suffix=".swift", delete=False, encoding="utf-8") as tf:
        tf.write(_MACOS_VISION_SWIFT)
        script_path = Path(tf.name)
    try:
        res = _run_subprocess([swift, str(script_path), str(image_path)], timeout=90)
        if res.returncode != 0:
            raise RuntimeError(f"Vision OCR 失败: {(res.stderr or res.stdout)[-200:]}")
        return OcrResult(text=res.stdout.strip(), backend="macos-vision")
    finally:
        script_path.unlink(missing_ok=True)


def _ocr_rapidocr(image_path: Path) -> OcrResult:
    from rapidocr_onnxruntime import RapidOCR  # type: ignore[import-not-found]

    engine = RapidOCR()
    result, _ = engine(str(image_path))
    if not result:
        return OcrResult(text="", backend="rapidocr")
    lines = [str(item[1]).strip() for item in result if len(item) >= 2 and str(item[1]).strip()]
    return OcrResult(text="\n".join(lines), backend="rapidocr")


def _ocr_winrt(image_path: Path) -> OcrResult:
    ps = shutil.which("powershell") or shutil.which("pwsh")
    if not ps:
        raise RuntimeError("powershell 不可用")
    with tempfile.NamedTemporaryFile("w", suffix=".ps1", delete=False, encoding="utf-8") as tf:
        tf.write(_WINDOWS_WINRT_PS)
        script_path = Path(tf.name)
    try:
        res = _run_subprocess([ps, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script_path), str(image_path)], timeout=45)
        if res.returncode != 0:
            raise RuntimeError(f"WinRT OCR 失败: {(res.stderr or res.stdout)[-200:]}")
        return OcrResult(text=res.stdout.strip(), backend="winrt")
    finally:
        script_path.unlink(missing_ok=True)


def _ocr_tesseract(image_path: Path) -> OcrResult:
    exe = shutil.which("tesseract")
    if not exe:
        raise RuntimeError("tesseract 未安装")
    langs = os.environ.get("ONEFETCH_OCR_LANG", "chi_sim+eng").strip() or "chi_sim+eng"
    res = _run_subprocess([exe, str(image_path), "stdout", "-l", langs], timeout=45)
    if res.returncode != 0:
        # Fallback to eng only if chi_sim traineddata is missing
        res = _run_subprocess([exe, str(image_path), "stdout"], timeout=45)
        if res.returncode != 0:
            raise RuntimeError(f"tesseract 执行失败: {(res.stderr or res.stdout)[-200:]}")
    return OcrResult(text=res.stdout.strip(), backend="tesseract")


async def _ocr_cloud(image_path: Path) -> OcrResult:
    api_key = _cloud_api_key()
    if not api_key:
        raise RuntimeError("未配置云端 OCR API Key（ONEFETCH_OCR_API_KEY）")
    base = (os.environ.get("ONEFETCH_OCR_API_BASE") or "https://api.openai.com/v1").strip().rstrip("/")
    endpoint = base if base.endswith("/chat/completions") else f"{base}/chat/completions"
    model = (os.environ.get("ONEFETCH_OCR_API_MODEL") or "gpt-4o-mini").strip()

    ext = image_path.suffix.lower().lstrip(".") or "jpeg"
    mime = "image/png" if ext == "png" else "image/webp" if ext == "webp" else "image/jpeg"
    b64 = base64.b64encode(image_path.read_bytes()).decode("ascii")
    payload = {
        "model": model,
        "temperature": 0,
        "messages": [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "提取图片中的所有文字，保持原有排版结构，不要添加任何解释。"},
                    {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64}"}},
                ],
            }
        ],
    }
    headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
    async with create_async_client(timeout=90, follow_redirects=True, headers=headers) as client:
        resp = await client.post(endpoint, json=payload)
        resp.raise_for_status()
    content = (resp.json()["choices"][0]["message"]["content"] or "").strip()
    return OcrResult(text=content, backend=f"cloud:{model}")


async def ocr_image_file(image_path: Path) -> OcrResult:
    pref = (os.environ.get("ONEFETCH_OCR_BACKEND") or "auto").strip().lower()
    if pref == "off":
        return OcrResult(text="", backend="off", error="OCR disabled")

    order = [pref] if pref != "auto" else [str(item["id"]) for item in detect_ocr_backends()]
    if not order:
        return OcrResult(text="", backend="none", error=ocr_install_hint())

    errors: list[str] = []
    for backend in order:
        try:
            if backend == "macos-vision":
                res = await asyncio.to_thread(_ocr_macos_vision, image_path)
            elif backend == "rapidocr":
                res = await asyncio.to_thread(_ocr_rapidocr, image_path)
            elif backend == "winrt":
                res = await asyncio.to_thread(_ocr_winrt, image_path)
            elif backend == "tesseract":
                res = await asyncio.to_thread(_ocr_tesseract, image_path)
            elif backend == "cloud":
                res = await _ocr_cloud(image_path)
            else:
                errors.append(f"unknown backend: {backend}")
                continue
            return res
        except Exception as exc:
            errors.append(f"{backend}: {exc}")

    return OcrResult(text="", backend="failed", error="；".join(errors))


async def ocr_image_url(url: str, *, headers: dict[str, str] | None = None) -> OcrResult:
    req_headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
        ),
        **(headers or {}),
    }
    data: bytes | None = None
    ct = "image/jpeg"
    async with create_async_client(timeout=30, follow_redirects=True, headers=req_headers) as client:
        for candidate in (url, f"https://wsrv.nl/?url={quote(url, safe='')}"):
            try:
                resp = await client.get(candidate)
                resp.raise_for_status()
                if len(resp.content) > 100:
                    data = resp.content
                    ct = resp.headers.get("content-type", "image/jpeg")
                    break
            except Exception:
                continue
    if data is None:
        return OcrResult(text="", backend="download_failed", error=f"图片下载失败: {url}")

    ext = ".png" if "png" in ct else ".webp" if "webp" in ct else ".jpg"
    with tempfile.TemporaryDirectory(prefix="onefetch_ocr_") as td:
        img_path = Path(td) / f"img{ext}"
        img_path.write_bytes(data)
        return await ocr_image_file(img_path)
