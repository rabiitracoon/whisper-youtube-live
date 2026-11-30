from __future__ import annotations

import os
import platform
import site
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from threading import Event, Lock, local
from typing import Callable, Iterable

from .audio_edit import map_edited_time_to_original
from .paths import PROJECT_ROOT
from .qwen_asr_engine import (
    context_from_terms,
    is_qwen_model,
    transcribe_qwen,
    transcribe_qwen_long,
)
from .youtube import VideoInfo, format_duration


ProgressCallback = Callable[[float, str], None]
LogCallback = Callable[[str], None]
MLX_MODEL_ALIASES = {
    "large-v3-turbo": "mlx-community/whisper-large-v3-turbo",
    "large-v3": "mlx-community/whisper-large-v3-mlx",
    "large-v2": "mlx-community/whisper-large-v2-mlx",
    "medium": "mlx-community/whisper-medium-mlx",
}
LOCAL_MLX_MODELS = {
    "large-v3": PROJECT_ROOT / "models" / "whisper-large-v3-mlx",
    "large-v2": PROJECT_ROOT / "models" / "whisper-large-v2-mlx",
    "medium": PROJECT_ROOT / "models" / "whisper-medium-mlx",
}
_DLL_HANDLES: list[object] = []
_CUDA_MODEL_CACHE: dict[tuple[str, str], object] = {}
_CUDA_MODEL_LOCK = Lock()


class TranscriptionCancelled(RuntimeError):
    pass


@dataclass(frozen=True, slots=True)
class TranscriptSegment:
    start: float
    end: float
    text: str
    avg_logprob: float | None = None
    no_speech_probability: float | None = None
    compression_ratio: float | None = None


@dataclass(frozen=True, slots=True)
class TranscriptResult:
    text_path: Path
    markdown_path: Path
    srt_path: Path
    language: str
    language_probability: float
    segments: tuple[TranscriptSegment, ...]
    clip_start: float
    clip_end: float
    clip_ranges: tuple[tuple[float, float], ...]


def runtime_backend() -> str:
    if platform.system() == "Windows":
        return "cuda"
    if platform.system() == "Darwin" and platform.machine() == "arm64":
        return "mlx"
    return "unsupported"


def verify_accelerator() -> str:
    backend = runtime_backend()
    if backend == "cuda":
        return verify_cuda()
    if backend == "mlx":
        return verify_mlx()
    raise RuntimeError(
        "지원하는 전사 환경이 아닙니다. Windows에서는 NVIDIA CUDA GPU가, "
        "macOS에서는 Apple Silicon이 필요합니다."
    )


def resolve_mlx_model(model_name: str) -> str:
    local_path = LOCAL_MLX_MODELS.get(model_name)
    if local_path and (local_path / "config.json").is_file() and (
        (local_path / "weights.npz").is_file()
        or (local_path / "weights.safetensors").is_file()
    ):
        return str(local_path)
    return MLX_MODEL_ALIASES.get(model_name, model_name)


def verify_mlx() -> str:
    if runtime_backend() != "mlx":
        raise RuntimeError("MLX 전사는 Apple Silicon(arm64) Mac에서만 사용할 수 있습니다.")
    try:
        import mlx.core as mx

        mx.eval(mx.zeros((1,)))
    except (ImportError, RuntimeError) as exc:
        raise RuntimeError(
            "MLX가 Apple Metal GPU를 사용할 수 없습니다. install.command를 다시 실행하고 "
            "일반 macOS 터미널에서 앱을 실행해주세요."
        ) from exc
    return "Apple Silicon · MLX Metal"


def _add_dll_directory(path: Path) -> None:
    if not path.exists():
        return
    path_text = str(path.resolve())
    current = os.environ.get("PATH", "")
    if path_text.lower() not in current.lower().split(os.pathsep):
        os.environ["PATH"] = path_text + os.pathsep + current
    if hasattr(os, "add_dll_directory"):
        try:
            _DLL_HANDLES.append(os.add_dll_directory(path_text))
        except OSError:
            pass


def prepare_cuda_runtime() -> None:
    roots = {Path(item) for item in site.getsitepackages() if item}
    roots.add(Path(sys.prefix) / "Lib" / "site-packages")
    for root in roots:
        _add_dll_directory(root / "torch" / "lib")
        nvidia_root = root / "nvidia"
        if nvidia_root.exists():
            for bin_dir in nvidia_root.glob("*/bin"):
                _add_dll_directory(bin_dir)
    for env_name in ("CUDA_PATH", "CUDA_PATH_V12_8", "CUDA_PATH_V12_6"):
        value = os.environ.get(env_name)
        if value:
            _add_dll_directory(Path(value) / "bin")
    try:
        import torch

        if not torch.cuda.is_available():
            raise RuntimeError("PyTorch가 NVIDIA GPU를 인식하지 못했습니다.")
        torch.empty(1, device="cuda")
    except ImportError as exc:
        raise RuntimeError(
            "GPU용 PyTorch가 설치되지 않았습니다. install.bat을 다시 실행해주세요."
        ) from exc


def verify_cuda() -> str:
    if platform.system() != "Windows":
        raise RuntimeError("CUDA 전사는 NVIDIA GPU가 있는 Windows에서만 지원합니다.")
    prepare_cuda_runtime()
    import ctranslate2
    import torch

    if ctranslate2.get_cuda_device_count() < 1:
        raise RuntimeError("CTranslate2가 사용할 수 있는 NVIDIA CUDA 장치를 찾지 못했습니다.")
    return str(torch.cuda.get_device_name(0))


def _get_cuda_model(
    model_name: str,
    compute_type: str,
    log: LogCallback | None,
    cancel_event: Event | None = None,
):
    key = (model_name, compute_type)
    if key in _CUDA_MODEL_CACHE:
        if log:
            log(f"메모리에 로드된 Whisper {model_name} 모델을 재사용합니다.")
        return _CUDA_MODEL_CACHE[key]
    with _CUDA_MODEL_LOCK:
        if key in _CUDA_MODEL_CACHE:
            return _CUDA_MODEL_CACHE[key]
        return _load_cuda_model(key, model_name, compute_type, log, cancel_event)


def _load_cuda_model(
    key: tuple[str, str],
    model_name: str,
    compute_type: str,
    log: LogCallback | None,
    cancel_event: Event | None,
):
    prepare_cuda_runtime()
    from faster_whisper import WhisperModel

    # Fetch the files first so the download shows progress and avoids the hf_xet
    # backend, which looks frozen at 0 bytes. Imported here: model_download
    # imports this module.
    from .model_download import prefetch_model

    last_report = [0.0]

    def report_download(progress) -> None:
        now = time.monotonic()
        if log and now - last_report[0] >= 3.0:
            last_report[0] = now
            log(progress.message)

    prefetch_model(model_name, report_download, cancel_event, log)
    if log:
        log(f"Whisper {model_name} 모델을 GPU에 불러옵니다.")
    model = WhisperModel(model_name, device="cuda", compute_type=compute_type, num_workers=1)
    _CUDA_MODEL_CACHE[key] = model
    return model


def _audio_duration(path: Path) -> float:
    try:
        import av

        with av.open(str(path)) as container:
            if container.duration is not None:
                return float(container.duration / av.time_base)
            stream = next((item for item in container.streams if item.type == "audio"), None)
            if stream is not None and stream.duration is not None:
                return float(stream.duration * stream.time_base)
    except (ImportError, OSError, StopIteration, ValueError):
        pass
    return 0.0


def transcribe_audio(
    audio_path: Path,
    output_dir: Path,
    video: VideoInfo,
    model_name: str = "large-v3",
    language: str = "auto",
    compute_type: str = "float16",
    beam_size: int = 5,
    vad_filter: bool = True,
    clip_start: float = 0.0,
    clip_end: float | None = None,
    clip_ranges: tuple[tuple[float, float], ...] | None = None,
    original_ranges: tuple[tuple[float, float], ...] | None = None,
    prompt_terms: tuple[str, ...] = (),
    progress: ProgressCallback | None = None,
    log: LogCallback | None = None,
    cancel_event: Event | None = None,
) -> TranscriptResult:
    backend = runtime_backend()
    if backend == "unsupported":
        verify_accelerator()
    if cancel_event and cancel_event.is_set():
        raise TranscriptionCancelled("사용자가 전사를 취소했습니다.")

    requested_end = float(clip_end) if clip_end is not None else None
    effective_end = requested_end or float(video.duration or 0)
    if effective_end > 0 and effective_end <= clip_start:
        raise ValueError("전사 종료 시간은 시작 시간보다 뒤여야 합니다.")
    timestamp_map = tuple(original_ranges or ())
    normalized_ranges = tuple(clip_ranges or ())
    for start, end in normalized_ranges:
        if start < 0 or end <= start:
            raise ValueError("파형 편집에서 전달된 전사 구간이 올바르지 않습니다.")
    has_explicit_clip = (
        not timestamp_map
        and (bool(normalized_ranges) or clip_start > 0 or clip_end is not None)
    )
    clip_timestamps: str | list[float] = "0"
    if normalized_ranges:
        clip_timestamps = [value for pair in normalized_ranges for value in pair]
        clip_start = normalized_ranges[0][0]
        effective_end = normalized_ranges[-1][1]
    elif has_explicit_clip:
        clip_timestamps = [clip_start] if clip_end is None else [clip_start, clip_end]

    if timestamp_map:
        range_text = "저장된 연속 편집본 전체"
    else:
        end_text = format_duration(effective_end) if effective_end > 0 else "영상 끝"
        range_text = f"{format_duration(clip_start)}~{end_text}"
    if not timestamp_map and len(normalized_ranges) > 1:
        range_text = f"{len(normalized_ranges)}개 강의 구간"
    initial_prompt = _build_initial_prompt(prompt_terms)

    # Only the CUDA backend yields segments while it transcribes; the others
    # report progress themselves and return the finished list.
    segments_stream = False
    if is_qwen_model(model_name):
        raw_segments, full_duration, detected_language, probability = _transcribe_qwen(
            audio_path, model_name, language, prompt_terms, clip_timestamps,
            range_text, progress, log, cancel_event,
        )
    elif backend == "mlx":
        raw_segments, full_duration, detected_language, probability = _transcribe_mlx(
            audio_path, video, model_name, language, compute_type, clip_timestamps,
            initial_prompt, range_text, timestamp_map, vad_filter, log,
            progress, cancel_event,
        )
    else:
        segments_stream = True
        raw_segments, full_duration, detected_language, probability = _transcribe_cuda(
            audio_path, video, model_name, language, compute_type, beam_size,
            clip_timestamps, initial_prompt, range_text, timestamp_map, vad_filter,
            has_explicit_clip, log, cancel_event,
        )
    if log and prompt_terms:
        log(f"전문용어 {len(prompt_terms)}개를 Whisper 문맥에 자동 적용합니다.")

    if timestamp_map:
        clip_start = timestamp_map[0][0]
        effective_end = timestamp_map[-1][1]
        normalized_ranges = ((0.0, full_duration),)
    effective_end = min(effective_end or full_duration, full_duration)
    if timestamp_map:
        result_ranges = timestamp_map
    elif not normalized_ranges:
        normalized_ranges = ((clip_start, effective_end),)
        result_ranges = normalized_ranges
    else:
        normalized_ranges = tuple(
            (start, min(end, full_duration))
            for start, end in normalized_ranges
            if start < full_duration and min(end, full_duration) > start
        )
        result_ranges = normalized_ranges
    selected_duration = max(1.0, sum(end - start for start, end in normalized_ranges))

    segments: list[TranscriptSegment] = []
    for raw in raw_segments:
        if cancel_event and cancel_event.is_set():
            raise TranscriptionCancelled("사용자가 전사를 취소했습니다.")
        text = str(_raw_value(raw, "text", "")).strip()
        raw_start = float(_raw_value(raw, "start", 0))
        raw_end = float(_raw_value(raw, "end", raw_start))
        if text:
            segment_start = raw_start
            segment_end = raw_end
            if timestamp_map:
                segment_start = map_edited_time_to_original(raw_start, timestamp_map, is_end=False)
                segment_end = map_edited_time_to_original(raw_end, timestamp_map)
            segments.append(
                TranscriptSegment(
                    start=segment_start,
                    end=segment_end,
                    text=text,
                    avg_logprob=_optional_float(raw, "avg_logprob"),
                    no_speech_probability=_optional_float(raw, "no_speech_prob"),
                    compression_ratio=_optional_float(raw, "compression_ratio"),
                )
            )
        if progress and segments_stream:
            completed = sum(
                max(0.0, min(raw_end, end) - start) for start, end in normalized_ranges
            )
            progress(min(1.0, completed / selected_duration), f"전사 중 · {format_duration(raw_end)}")

    if not segments:
        raise RuntimeError("음성을 감지하지 못해 전사 결과가 비어 있습니다.")
    output_dir.mkdir(parents=True, exist_ok=True)
    text_path = output_dir / "transcript.txt"
    markdown_path = output_dir / "transcript.md"
    srt_path = output_dir / "transcript.srt"
    text_path.write_text("\n".join(item.text for item in segments) + "\n", encoding="utf-8")
    markdown_path.write_text(_to_markdown(video, segments), encoding="utf-8")
    srt_path.write_text(_to_srt(segments), encoding="utf-8")
    if progress:
        progress(1.0, "전사 파일 저장 완료")
    return TranscriptResult(
        text_path=text_path, markdown_path=markdown_path, srt_path=srt_path,
        language=detected_language, language_probability=probability,
        segments=tuple(segments), clip_start=clip_start,
        clip_end=result_ranges[-1][1], clip_ranges=result_ranges,
    )


# mlx_whisper reports progress only through a tqdm bar over mel frames. The bar
# is swapped for _MlxProgressBar so a long transcription can report progress and
# notice cancellation; threads without a reporter keep the real tqdm.
_MLX_FRAMES_PER_SECOND = 100  # 16 kHz audio, hop length 160
_mlx_reporter = local()
_mlx_tqdm_lock = Lock()
_mlx_tqdm_installed = False


class _MlxProgressBar:
    def __init__(self, *args, **kwargs):
        self._reporter = getattr(_mlx_reporter, "callback", None)
        self._real = None
        if self._reporter is None:
            import tqdm as real_tqdm

            self._real = real_tqdm.tqdm(*args, **kwargs)
        self._total = max(1, int(kwargs.get("total") or 1))
        self._done = 0

    def __enter__(self):
        if self._real is not None:
            self._real.__enter__()
        return self

    def __exit__(self, *exc):
        if self._real is not None:
            return self._real.__exit__(*exc)
        return False

    def update(self, count=1):
        if self._real is not None:
            return self._real.update(count)
        self._done = min(self._total, self._done + max(0, int(count)))
        self._reporter(self._done / self._total, self._done / _MLX_FRAMES_PER_SECOND)
        return None


class _MlxTqdmModule:
    tqdm = _MlxProgressBar


def _install_mlx_progress() -> None:
    global _mlx_tqdm_installed
    with _mlx_tqdm_lock:
        if _mlx_tqdm_installed:
            return
        import mlx_whisper  # noqa: F401  (loads mlx_whisper.transcribe)

        # If mlx_whisper is laid out differently, skip progress, not transcription.
        module = sys.modules.get("mlx_whisper.transcribe")
        if module is None or not hasattr(module, "tqdm"):
            return
        module.tqdm = _MlxTqdmModule
        _mlx_tqdm_installed = True


def _transcribe_mlx(
    audio_path: Path, video: VideoInfo, model_name: str, language: str,
    compute_type: str, clip_timestamps: str | list[float],
    initial_prompt: str | None, range_text: str,
    timestamp_map: tuple[tuple[float, float], ...], vad_filter: bool,
    log: LogCallback | None, progress: ProgressCallback | None = None,
    cancel_event: Event | None = None,
) -> tuple[Iterable[object], float, str, float]:
    import mlx_whisper

    _install_mlx_progress()

    def report(fraction: float, seconds: float) -> None:
        if cancel_event and cancel_event.is_set():
            raise TranscriptionCancelled("사용자가 전사를 취소했습니다.")
        if progress:
            # Keep the last slice for converting and saving the segments.
            progress(min(0.99, fraction * 0.99), f"전사 중 · {format_duration(seconds)}")

    model_repo = resolve_mlx_model(model_name)
    if log:
        log(f"정확도 우선 FP16 설정으로 MLX Metal 전사를 시작합니다. 구간: {range_text}")
        log(f"MLX 모델: {model_repo} (첫 실행에는 모델 다운로드가 필요합니다.)")
        if timestamp_map:
            log("반복 억제를 적용하며, 결과 시간은 원본 영상 위치로 다시 연결합니다.")
        if vad_filter:
            log("쉬는 시간 편집 단계의 Silero VAD 결과를 사용하고 Whisper 반복 억제를 적용합니다.")
    _mlx_reporter.callback = report
    try:
        # verbose=False turns the tqdm bar on, which _MlxProgressBar turns into
        # progress reports for this thread.
        result = mlx_whisper.transcribe(
            str(audio_path), path_or_hf_repo=model_repo, task="transcribe",
            language=None if language == "auto" else language, temperature=0.0,
            condition_on_previous_text=False, initial_prompt=initial_prompt,
            clip_timestamps=clip_timestamps, word_timestamps=False,
            fp16=compute_type != "float32", verbose=False,
        )
    finally:
        _mlx_reporter.callback = None
    raw_segments = result.get("segments", [])
    duration = _audio_duration(audio_path) or max(
        (float(item.get("end", 0)) for item in raw_segments),
        default=float(video.duration or 1),
    )
    return raw_segments, duration, str(result.get("language", language)), 1.0


def _transcribe_qwen(
    audio_path: Path, model_name: str, language: str, prompt_terms: tuple[str, ...],
    clip_timestamps: str | list[float], range_text: str,
    progress: ProgressCallback | None, log: LogCallback | None,
    cancel_event: Event | None,
) -> tuple[list[dict], float, str, float]:
    from faster_whisper.audio import decode_audio

    if log:
        log(f"Qwen3-ASR({model_name})로 전사를 시작합니다. 구간: {range_text}")
        log("첫 실행에는 음성 인식 모델과 타임스탬프 정렬 모델 다운로드가 필요합니다.")
    samples = decode_audio(str(audio_path), sampling_rate=16_000)
    duration = len(samples) / 16_000
    if isinstance(clip_timestamps, str):
        ranges = [(0.0, duration)]
    else:
        values = list(clip_timestamps)
        if len(values) % 2:
            values.append(duration)
        ranges = [
            (start, min(end, duration))
            for start, end in zip(values[0::2], values[1::2])
            if start < duration and min(end, duration) > start
        ]
    total = max(1.0, sum(end - start for start, end in ranges))
    context = context_from_terms(prompt_terms)
    segments: list[dict] = []
    languages: list[str] = []
    done = 0.0
    for start, end in ranges:
        piece = samples[int(start * 16_000): int(end * 16_000)]

        def report(position: float, _length: float, base: float = done) -> None:
            if progress:
                progress(min(1.0, (base + position) / total), f"전사 중 · {format_duration(start + position)}")

        piece_segments, detected = transcribe_qwen_long(
            piece, model_name, language, context, progress=report, log=log,
            cancel_event=cancel_event, is_cancelled_error=TranscriptionCancelled,
        )
        languages.append(detected)
        segments.extend(
            {"start": start + seg_start, "end": start + seg_end, "text": text}
            for seg_start, seg_end, text in piece_segments
        )
        done += end - start
    detected_language = languages[0] if languages else language
    return segments, duration, detected_language, 0.0


def _transcribe_cuda(
    audio_path: Path, video: VideoInfo, model_name: str, language: str,
    compute_type: str, beam_size: int, clip_timestamps: str | list[float],
    initial_prompt: str | None, range_text: str,
    timestamp_map: tuple[tuple[float, float], ...], vad_filter: bool,
    has_explicit_clip: bool, log: LogCallback | None,
    cancel_event: Event | None = None,
) -> tuple[Iterable[object], float, str, float]:
    model = _get_cuda_model(model_name, compute_type, log, cancel_event)
    effective_vad = vad_filter and not has_explicit_clip
    if log:
        log(f"정확도 우선 설정(beam={beam_size}, FP16)으로 CUDA 전사를 시작합니다. 구간: {range_text}")
        if timestamp_map:
            log("VAD와 반복 억제를 적용하며, 결과 시간은 원본 영상 위치로 다시 연결합니다.")
        if vad_filter and has_explicit_clip:
            log("선택 구간 전사에서는 Whisper 구간 지정이 VAD보다 우선 적용됩니다.")
    raw_segments, info = model.transcribe(
        str(audio_path), task="transcribe",
        language=None if language == "auto" else language,
        beam_size=beam_size, best_of=max(beam_size, 5), temperature=0.0,
        condition_on_previous_text=False, initial_prompt=initial_prompt,
        vad_filter=effective_vad,
        vad_parameters={"min_silence_duration_ms": 500} if effective_vad else None,
        clip_timestamps=clip_timestamps, word_timestamps=False,
    )
    return (
        raw_segments, float(getattr(info, "duration", 0) or video.duration or 1),
        str(getattr(info, "language", language)),
        float(getattr(info, "language_probability", 0.0) or 0.0),
    )


def transcribe_samples(
    samples: object,
    model_name: str,
    language: str = "auto",
    initial_prompt: str | None = None,
    compute_type: str = "float16",
    beam_size: int = 1,
    log: LogCallback | None = None,
    cancel_event: Event | None = None,
) -> list[TranscriptSegment]:
    """Transcribe an in-memory 16 kHz mono float32 buffer (used by live captions)."""
    backend = runtime_backend()
    if backend == "unsupported":
        verify_accelerator()
    if is_qwen_model(model_name):
        # Live chunks are short, so one segment per chunk is enough and the
        # forced aligner is skipped to keep latency low.
        segments, _language = transcribe_qwen(
            samples, model_name, language, context=initial_prompt or "",
            timestamps=False, log=log,
        )
        return [TranscriptSegment(start=s, end=e, text=text) for s, e, text in segments]
    if backend == "mlx":
        import mlx_whisper

        result = mlx_whisper.transcribe(
            samples, path_or_hf_repo=resolve_mlx_model(model_name), task="transcribe",
            language=None if language == "auto" else language, temperature=0.0,
            condition_on_previous_text=False, initial_prompt=initial_prompt,
            word_timestamps=False, fp16=compute_type != "float32", verbose=None,
        )
        raw_segments: Iterable[object] = result.get("segments", [])
    else:
        model = _get_cuda_model(model_name, compute_type, log, cancel_event)
        raw_segments, _info = model.transcribe(
            samples, task="transcribe",
            language=None if language == "auto" else language,
            beam_size=beam_size, temperature=0.0,
            condition_on_previous_text=False, initial_prompt=initial_prompt,
            vad_filter=False, word_timestamps=False,
        )
    segments: list[TranscriptSegment] = []
    for raw in raw_segments:
        text = str(_raw_value(raw, "text", "")).strip()
        if not text:
            continue
        start = float(_raw_value(raw, "start", 0))
        segments.append(
            TranscriptSegment(
                start=start,
                end=float(_raw_value(raw, "end", start)),
                text=text,
                avg_logprob=_optional_float(raw, "avg_logprob"),
                no_speech_probability=_optional_float(raw, "no_speech_prob"),
                compression_ratio=_optional_float(raw, "compression_ratio"),
            )
        )
    return segments


def _build_initial_prompt(prompt_terms: tuple[str, ...], limit: int = 600) -> str | None:
    selected: list[str] = []
    seen: set[str] = set()
    current_length = 0
    for raw_term in prompt_terms:
        term = " ".join(str(raw_term).split()).strip(" ,")
        key = term.casefold()
        if not term or key in seen:
            continue
        added = len(term) + (2 if selected else 0)
        if current_length + added > limit:
            break
        seen.add(key)
        selected.append(term)
        current_length += added
    if not selected:
        return None
    return "이 강의의 주요 전문용어: " + ", ".join(selected)


def _raw_value(value: object, attribute: str, default: object = None) -> object:
    if isinstance(value, dict):
        return value.get(attribute, default)
    return getattr(value, attribute, default)


def _optional_float(value: object, attribute: str) -> float | None:
    raw = _raw_value(value, attribute)
    return float(raw) if raw is not None else None


def _to_markdown(video: VideoInfo, segments: list[TranscriptSegment]) -> str:
    lines = [
        f"# {video.title} — 전사문", "", f"- 채널: {video.channel}",
        f"- 원본: {video.webpage_url}", f"- 길이: {format_duration(video.duration)}",
        "", "## 타임스탬프 전사", "",
    ]
    for item in segments:
        seconds = int(item.start)
        if video.video_id.startswith("local_"):
            lines.append(f"- [{format_duration(item.start)}] {item.text}")
            continue
        link = f"https://www.youtube.com/watch?v={video.video_id}&t={seconds}s"
        lines.append(f"- [{format_duration(item.start)}]({link}) {item.text}")
    return "\n".join(lines) + "\n"


def _to_srt(segments: list[TranscriptSegment]) -> str:
    return "\n".join(
        f"{index}\n{_srt_time(item.start)} --> {_srt_time(item.end)}\n{item.text}\n"
        for index, item in enumerate(segments, start=1)
    )


def _srt_time(seconds: float) -> str:
    milliseconds = max(0, round(seconds * 1000))
    hours, remainder = divmod(milliseconds, 3_600_000)
    minutes, remainder = divmod(remainder, 60_000)
    secs, millis = divmod(remainder, 1000)
    return f"{hours:02d}:{minutes:02d}:{secs:02d},{millis:03d}"
