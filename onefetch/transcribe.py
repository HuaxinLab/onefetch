"""Cross-platform audio extraction and speech-to-text (ASR) for OneFetch.

Priority order (local-first, cloud fallback):
1. mlx-whisper (macOS Apple Silicon native Metal GPU)
2. faster-whisper (Windows / Linux / macOS — CUDA or CPU int8)
3. whisper.cpp CLI (`whisper-cli`, also discovers ShiYing's installed binary on Windows)
4. openai-whisper CLI (`whisper`)
5. OpenAI-compatible cloud ASR API (SiliconFlow SenseVoiceSmall / Groq / OpenAI)

Controlled via environment variables:
- ONEFETCH_ASR_BACKEND: auto (default) | mlx-whisper | faster-whisper | whisper-cpp | whisper | cloud | off
- ONEFETCH_ASR_MODEL: model name/path override
- ONEFETCH_ASR_LANGUAGE: language code (default: zh; empty for auto)
- ONEFETCH_ASR_API_BASE: cloud OpenAI-compatible base URL (default: https://api.siliconflow.cn/v1)
- ONEFETCH_ASR_API_KEY: cloud API key (also falls back to secret store key `asr_api_key`)
- ONEFETCH_ASR_API_MODEL: cloud model (default: FunAudioLLM/SenseVoiceSmall)
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import platform
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

from onefetch.adapters.base import get_proxy_server
from onefetch.http import create_async_client

IS_WIN = sys.platform == "win32"
IS_MAC = sys.platform == "darwin"
IS_ARM64 = platform.machine().lower() in {"arm64", "aarch64"}
NO_WINDOW = 0x08000000 if IS_WIN else 0


@dataclass(slots=True)
class TranscribeResult:
    text: str
    backend: str
    language: str = ""
    error: str = ""


def _find_whisper_cpp() -> tuple[str | None, Path | None]:
    """Find whisper.cpp binary and optional ggml model file across macOS/Windows/Linux."""
    exe_candidates: list[Path] = []
    for name in ("whisper-cli", "whisper-cpp"):
        found = shutil.which(name)
        if found:
            exe_candidates.append(Path(found))

    if IS_WIN:
        local_app = os.environ.get("LOCALAPPDATA", "")
        if local_app:
            for name in ("whisper-cli.exe", "main.exe"):
                p = Path(local_app) / "ShiYing" / "bin" / "whisper" / name
                if p.exists():
                    exe_candidates.append(p)

    exe_path = str(exe_candidates[0]) if exe_candidates else None

    model_env = os.environ.get("ONEFETCH_WHISPER_MODEL", "").strip()
    model_path: Path | None = None
    if model_env and Path(model_env).is_file():
        model_path = Path(model_env)
    else:
        search_dirs: list[Path] = [
            Path.home() / ".cache" / "whisper",
            Path.home() / ".local" / "share" / "whisper.cpp",
        ]
        if IS_WIN and os.environ.get("LOCALAPPDATA"):
            search_dirs.insert(0, Path(os.environ["LOCALAPPDATA"]) / "ShiYing" / "models")
        preferred = (
            "ggml-large-v3-turbo-q5_0.bin",
            "ggml-large-v3-turbo.bin",
            "ggml-medium.bin",
            "ggml-small.bin",
            "ggml-base.bin",
        )
        for d in search_dirs:
            if not d.is_dir():
                continue
            for fname in preferred:
                cand = d / fname
                if cand.is_file():
                    model_path = cand
                    break
            if model_path:
                break
            any_bin = sorted(d.glob("ggml-*.bin"))
            if any_bin:
                model_path = any_bin[0]
                break

    return exe_path, model_path


def _cloud_api_key() -> str:
    key = (os.environ.get("ONEFETCH_ASR_API_KEY") or "").strip()
    if key:
        return key
    try:
        from onefetch.secret_store import get_secret

        return (get_secret("asr_api_key") or "").strip()
    except Exception:
        return ""


def detect_asr_backends() -> list[dict[str, object]]:
    """Return available ASR backends in priority order."""
    backends: list[dict[str, object]] = []
    if IS_MAC and IS_ARM64 and importlib.util.find_spec("mlx_whisper") is not None:
        backends.append({"id": "mlx-whisper", "kind": "local", "platform": "macOS Apple Silicon"})
    if importlib.util.find_spec("faster_whisper") is not None:
        backends.append({"id": "faster-whisper", "kind": "local", "platform": "cross-platform"})
    exe, model = _find_whisper_cpp()
    if exe and model:
        backends.append({"id": "whisper-cpp", "kind": "local", "exe": exe, "model": str(model)})
    if shutil.which("whisper"):
        backends.append({"id": "whisper", "kind": "local", "exe": shutil.which("whisper")})
    if _cloud_api_key():
        backends.append(
            {
                "id": "cloud",
                "kind": "cloud",
                "base": os.environ.get("ONEFETCH_ASR_API_BASE", "https://api.siliconflow.cn/v1"),
            }
        )
    return backends


def asr_install_hint() -> str:
    if IS_MAC and IS_ARM64:
        return (
            "未检测到本地语音识别后端。macOS Apple Silicon 推荐安装 mlx-whisper："
            ".venv/bin/python -m pip install mlx-whisper；"
            "或配置云端免费 ASR（设置 ONEFETCH_ASR_API_KEY，兼容硅基流动 SenseVoiceSmall / Groq / OpenAI）。"
        )
    if IS_WIN:
        return (
            "未检测到本地语音识别后端。Windows 推荐安装 faster-whisper："
            ".venv\\Scripts\\python -m pip install faster-whisper"
            "（或安装 whisper-cli 并设置 ONEFETCH_WHISPER_MODEL）；"
            "也可配置云端 ASR（设置 ONEFETCH_ASR_API_KEY）。"
        )
    return (
        "未检测到本地语音识别后端。推荐安装 faster-whisper："
        ".venv/bin/python -m pip install faster-whisper；"
        "或配置云端 ASR（设置 ONEFETCH_ASR_API_KEY）。"
    )


def _run_subprocess(cmd: list[str], *, cwd: str | None = None, timeout: int = 300) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        cmd,
        cwd=cwd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        creationflags=NO_WINDOW,
    )


def _to_wav_16k(src: Path, dst: Path) -> Path:
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise RuntimeError("缺少 ffmpeg，无法转换音频格式（请安装 ffmpeg 并加入 PATH）")
    res = _run_subprocess(
        [
            ffmpeg,
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-i",
            str(src),
            "-vn",
            "-ac",
            "1",
            "-ar",
            "16000",
            "-c:a",
            "pcm_s16le",
            str(dst),
        ],
        timeout=180,
    )
    if res.returncode != 0 or not dst.is_file():
        raise RuntimeError(f"ffmpeg 音频提取失败: {(res.stderr or '')[-200:]}")
    return dst


def _transcribe_mlx_whisper(audio_path: Path, language: str) -> TranscribeResult:
    import mlx_whisper  # type: ignore[import-not-found]

    model = os.environ.get("ONEFETCH_ASR_MODEL", "").strip() or "mlx-community/whisper-large-v3-turbo"
    kwargs: dict[str, object] = {"path_or_hf_repo": model}
    if language:
        kwargs["language"] = language
    out = mlx_whisper.transcribe(str(audio_path), **kwargs)
    text = (out.get("text") or "").strip() if isinstance(out, dict) else ""
    lang = str(out.get("language") or language) if isinstance(out, dict) else language
    return TranscribeResult(text=text, backend="mlx-whisper", language=lang)


def _transcribe_faster_whisper(audio_path: Path, language: str) -> TranscribeResult:
    from faster_whisper import WhisperModel  # type: ignore[import-not-found]

    model_name = os.environ.get("ONEFETCH_ASR_MODEL", "").strip() or "small"
    device = os.environ.get("ONEFETCH_ASR_DEVICE", "auto").strip() or "auto"
    compute_type = os.environ.get("ONEFETCH_ASR_COMPUTE_TYPE", "").strip()
    if not compute_type:
        compute_type = "int8" if device == "cpu" else "default"

    try:
        model = WhisperModel(model_name, device=device, compute_type=compute_type)
    except Exception:
        model = WhisperModel(model_name, device="cpu", compute_type="int8")

    segments, info = model.transcribe(
        str(audio_path),
        language=language or None,
        vad_filter=True,
    )
    lines = [(seg.text or "").strip() for seg in segments if (seg.text or "").strip()]
    return TranscribeResult(
        text="\n".join(lines),
        backend="faster-whisper",
        language=getattr(info, "language", "") or language,
    )


def _transcribe_whisper_cpp(audio_path: Path, language: str) -> TranscribeResult:
    exe, model = _find_whisper_cpp()
    if not exe or not model:
        raise RuntimeError("whisper-cli 或 ggml 模型文件未找到")

    with tempfile.TemporaryDirectory(prefix="onefetch_wcpp_") as td:
        work = Path(td)
        wav = _to_wav_16k(audio_path, work / "audio.wav")
        out_prefix = work / "out"
        cmd = [
            exe,
            "-m",
            str(model),
            "-f",
            str(wav),
            "-oj",
            "-of",
            str(out_prefix),
            "-l",
            language or "auto",
            "-sns",
        ]
        res = _run_subprocess(cmd, timeout=600)
        out_json = work / "out.json"
        if res.returncode != 0 or not out_json.is_file():
            raise RuntimeError(f"whisper-cli 执行失败: {(res.stderr or res.stdout)[-200:]}")
        data = json.loads(out_json.read_bytes().decode("utf-8", "replace"), strict=False)
        lines = [
            (item.get("text") or "").strip()
            for item in data.get("transcription", [])
            if (item.get("text") or "").strip()
        ]
        lang = ((data.get("result") or {}).get("language") or language or "").strip()
        return TranscribeResult(text="\n".join(lines), backend="whisper-cpp", language=lang)


def _transcribe_openai_whisper_cli(audio_path: Path, language: str) -> TranscribeResult:
    exe = shutil.which("whisper")
    if not exe:
        raise RuntimeError("whisper CLI 未安装")
    model = os.environ.get("ONEFETCH_ASR_MODEL", "").strip() or "small"
    with tempfile.TemporaryDirectory(prefix="onefetch_wh_") as td:
        cmd = [exe, str(audio_path), "--model", model, "--output_format", "txt", "--output_dir", td]
        if language:
            cmd += ["--language", language]
        res = _run_subprocess(cmd, timeout=600)
        if res.returncode != 0:
            raise RuntimeError(f"whisper CLI 执行失败: {(res.stderr or res.stdout)[-200:]}")
        txts = list(Path(td).glob("*.txt"))
        if not txts:
            raise RuntimeError("whisper CLI 未生成文本文件")
        return TranscribeResult(text=txts[0].read_text("utf-8", errors="replace").strip(), backend="whisper", language=language)


async def _transcribe_cloud(audio_path: Path, language: str) -> TranscribeResult:
    api_key = _cloud_api_key()
    if not api_key:
        raise RuntimeError("未配置云端 ASR API Key（ONEFETCH_ASR_API_KEY 或 secret asr_api_key）")

    base = (os.environ.get("ONEFETCH_ASR_API_BASE") or "https://api.siliconflow.cn/v1").strip().rstrip("/")
    endpoint = base if base.endswith("/audio/transcriptions") else f"{base}/audio/transcriptions"
    model = (os.environ.get("ONEFETCH_ASR_API_MODEL") or "FunAudioLLM/SenseVoiceSmall").strip()

    upload_path = audio_path
    tmp_dir_ctx = None
    # Compress large files (> 20MB) to mono 64k mp3 for cloud upload
    if audio_path.stat().st_size > 20 * 1024 * 1024 and shutil.which("ffmpeg"):
        tmp_dir_ctx = tempfile.TemporaryDirectory(prefix="onefetch_asr_up_")
        mp3_path = Path(tmp_dir_ctx.name) / "audio.mp3"
        res = _run_subprocess(
            [
                shutil.which("ffmpeg") or "ffmpeg",
                "-hide_banner",
                "-loglevel",
                "error",
                "-y",
                "-i",
                str(audio_path),
                "-vn",
                "-ac",
                "1",
                "-ar",
                "16000",
                "-b:a",
                "64k",
                str(mp3_path),
            ],
            timeout=180,
        )
        if res.returncode == 0 and mp3_path.is_file():
            upload_path = mp3_path

    try:
        headers = {"Authorization": f"Bearer {api_key}"}
        data = {"model": model}
        if language:
            data["language"] = language
        async with create_async_client(timeout=180, follow_redirects=True, headers=headers) as client:
            with open(upload_path, "rb") as fh:
                files = {"file": (upload_path.name, fh, "application/octet-stream")}
                resp = await client.post(endpoint, data=data, files=files)
                resp.raise_for_status()
        try:
            payload = resp.json()
            text = (payload.get("text") or "").strip() if isinstance(payload, dict) else resp.text.strip()
        except Exception:
            text = resp.text.strip()
        return TranscribeResult(text=text, backend=f"cloud:{model}", language=language)
    finally:
        if tmp_dir_ctx is not None:
            tmp_dir_ctx.cleanup()


async def transcribe_audio(audio_path: Path, *, language: str | None = None) -> TranscribeResult:
    """Transcribe a local audio/video file using local-first, cloud-fallback strategy."""
    pref = (os.environ.get("ONEFETCH_ASR_BACKEND") or "auto").strip().lower()
    if pref == "off":
        return TranscribeResult(text="", backend="off", error="ASR disabled via ONEFETCH_ASR_BACKEND=off")

    lang = os.environ.get("ONEFETCH_ASR_LANGUAGE", "zh").strip() if language is None else language
    available = detect_asr_backends()
    if pref != "auto":
        order = [pref]
    else:
        order = [str(item["id"]) for item in available]

    if not order:
        return TranscribeResult(text="", backend="none", error=asr_install_hint())

    errors: list[str] = []
    for backend in order:
        try:
            if backend == "mlx-whisper":
                res = await asyncio.to_thread(_transcribe_mlx_whisper, audio_path, lang)
            elif backend == "faster-whisper":
                res = await asyncio.to_thread(_transcribe_faster_whisper, audio_path, lang)
            elif backend == "whisper-cpp":
                res = await asyncio.to_thread(_transcribe_whisper_cpp, audio_path, lang)
            elif backend == "whisper":
                res = await asyncio.to_thread(_transcribe_openai_whisper_cli, audio_path, lang)
            elif backend == "cloud":
                res = await _transcribe_cloud(audio_path, lang)
            else:
                errors.append(f"unknown backend: {backend}")
                continue
            if res.text:
                return res
            errors.append(f"{backend}: empty transcript")
        except Exception as exc:
            errors.append(f"{backend}: {exc}")

    return TranscribeResult(text="", backend="failed", error="；".join(errors))


async def download_audio_with_ytdlp(url: str, out_dir: Path, *, cookie_file: str = "") -> Path:
    """Use yt-dlp to download best audio stream without requiring login."""
    ytdlp = shutil.which("yt-dlp")
    if not ytdlp:
        raise RuntimeError("未安装 yt-dlp，无法免登录提取音轨（macOS: brew install yt-dlp / pip install yt-dlp）")

    out_tmpl = str(out_dir / "audio.%(ext)s")
    cmd = [ytdlp, "--no-playlist", "--no-color", "-f", "ba/b", "-o", out_tmpl]
    proxy = get_proxy_server()
    if proxy:
        cmd += ["--proxy", proxy]
    if cookie_file and Path(cookie_file).is_file():
        cmd += ["--cookies", cookie_file]
    cmd += ["--", url]

    res = await asyncio.to_thread(_run_subprocess, cmd, timeout=240)
    if res.returncode != 0:
        raise RuntimeError(f"yt-dlp 音频下载失败: {(res.stderr or res.stdout)[-240:]}")
    files = sorted(p for p in out_dir.glob("audio.*") if p.is_file() and not p.name.endswith(".part"))
    if not files:
        raise RuntimeError("yt-dlp 未输出音频文件")
    return files[0]


async def download_media_direct(url: str, dest: Path, *, headers: dict[str, str] | None = None) -> Path:
    """Download a direct video/audio URL via httpx streaming."""
    req_headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
        ),
        **(headers or {}),
    }
    async with create_async_client(timeout=120, follow_redirects=True, headers=req_headers) as client:
        async with client.stream("GET", url) as resp:
            resp.raise_for_status()
            with open(dest, "wb") as fh:
                async for chunk in resp.aiter_bytes(256 * 1024):
                    fh.write(chunk)
    if not dest.is_file() or dest.stat().st_size < 4096:
        raise RuntimeError("下载的媒体文件无效或过小")
    return dest


async def transcribe_url(
    url: str,
    *,
    use_ytdlp: bool = False,
    headers: dict[str, str] | None = None,
    language: str | None = None,
) -> TranscribeResult:
    """Download audio from URL (via yt-dlp or direct stream) and transcribe it."""
    pref = (os.environ.get("ONEFETCH_ASR_BACKEND") or "auto").strip().lower()
    if pref == "off":
        return TranscribeResult(text="", backend="off", error="ASR disabled")
    if pref == "auto" and not detect_asr_backends():
        return TranscribeResult(text="", backend="none", error=asr_install_hint())

    with tempfile.TemporaryDirectory(prefix="onefetch_asr_") as td:
        work = Path(td)
        try:
            if use_ytdlp:
                media_path = await download_audio_with_ytdlp(url, work)
            else:
                media_path = await download_media_direct(url, work / "media.mp4", headers=headers)
        except Exception as exc:
            return TranscribeResult(text="", backend="download_failed", error=str(exc))

        audio_for_asr = media_path
        # Extract compact wav if input is a full video container and ffmpeg is available
        if media_path.suffix.lower() in {".mp4", ".mkv", ".webm", ".flv", ".mov"} and shutil.which("ffmpeg"):
            try:
                audio_for_asr = await asyncio.to_thread(_to_wav_16k, media_path, work / "audio.wav")
            except Exception:
                audio_for_asr = media_path

        return await transcribe_audio(audio_for_asr, language=language)
