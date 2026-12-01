"""Groq-backed transcription, highlight suggestions, and clip rendering."""
import json
import re
import subprocess
from pathlib import Path

import requests

GROQ = "https://api.groq.com/openai/v1"
TRANSCRIBE_MODEL_DEFAULT = "whisper-large-v3-turbo"
CHAT_MODEL_DEFAULT = "openai/gpt-oss-20b"
MAX_AUDIO_CHUNK_SECONDS = 600
GROQ_STRICT_JSON_MODELS = {"openai/gpt-oss-20b", "openai/gpt-oss-120b"}


def _run(command, *, timeout=3600):
    result = subprocess.run(command, capture_output=True, text=True, timeout=timeout)
    if result.returncode:
        detail = (result.stderr or result.stdout or "command failed").strip()
        raise RuntimeError(detail[-1600:])
    return result


def probe_duration(path):
    result = _run([
        "ffprobe", "-v", "error", "-show_entries", "format=duration",
        "-of", "default=noprint_wrappers=1:nokey=1", str(path),
    ], timeout=60)
    try:
        duration = float(result.stdout.strip())
    except ValueError as exc:
        raise RuntimeError("Could not read the video's duration") from exc
    if duration <= 0:
        raise RuntimeError("The uploaded file has no playable duration")
    return duration


def _groq_error(response):
    try:
        payload = response.json()
        error = payload.get("error", {})
        if isinstance(error, dict):
            message = error.get("message") or error.get("code")
        else:
            message = str(error)
        if message:
            return str(message)[:500]
    except (ValueError, AttributeError):
        pass
    return (response.text or f"HTTP {response.status_code}")[:500]


def _is_json_validation_error(response):
    try:
        error = response.json().get("error", {})
        message = str(error.get("message", "")) if isinstance(error, dict) else str(error)
        code = str(error.get("code", "")) if isinstance(error, dict) else ""
        return response.status_code == 400 and (
            "json" in code.lower() or "failed to validate json" in message.lower()
        )
    except (ValueError, AttributeError):
        return False


def _parse_json_object(content):
    """Parse a JSON object even if the model wrapped it in prose or code fences."""
    if not isinstance(content, str):
        raise ValueError("AI response was not text")
    text = content.strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=re.I).strip()
    decoder = json.JSONDecoder()
    first_object = None
    for index, character in enumerate(text):
        if character != "{":
            continue
        try:
            value, _ = decoder.raw_decode(text[index:])
        except ValueError:
            continue
        if isinstance(value, dict):
            if isinstance(value.get("clips"), list):
                return value
            if first_object is None:
                first_object = value
    if first_object is not None:
        return first_object
    raise ValueError("No valid JSON object found in AI response")


def test_chat_model(api_key, model):
    response = requests.post(
        f"{GROQ}/chat/completions",
        headers={"Authorization": f"Bearer {api_key}"},
        json={
            "model": model,
            "messages": [{"role": "user", "content": "Reply with the single word OK."}],
            "max_completion_tokens": 32,
        },
        timeout=45,
    )
    if not response.ok:
        raise RuntimeError(_groq_error(response))
    try:
        return response.json()["choices"][0]["message"]["content"]
    except (ValueError, KeyError, IndexError, TypeError) as exc:
        raise RuntimeError("Groq returned an unexpected chat response") from exc


def _transcribe_chunk(path, api_key, model):
    with path.open("rb") as audio:
        response = requests.post(
            f"{GROQ}/audio/transcriptions",
            headers={"Authorization": f"Bearer {api_key}"},
            data=[
                ("model", model),
                ("response_format", "verbose_json"),
                ("timestamp_granularities[]", "segment"),
            ],
            files={"file": (path.name, audio, "audio/mpeg")},
            timeout=(30, 600),
        )
    if not response.ok:
        raise RuntimeError(f"Groq transcription failed: {_groq_error(response)}")
    try:
        return response.json()
    except ValueError as exc:
        raise RuntimeError("Groq returned invalid transcription JSON") from exc


def transcribe_video(video_path, work_dir, api_key, model):
    work_dir = Path(work_dir)
    work_dir.mkdir(parents=True, exist_ok=True)
    pattern = work_dir / "audio_%04d.mp3"
    _run([
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-threads", "1",
        "-filter_threads", "1", "-i", str(video_path),
        "-vn", "-ac", "1", "-ar", "16000", "-c:a", "libmp3lame", "-b:a", "64k",
        "-f", "segment", "-segment_time", str(MAX_AUDIO_CHUNK_SECONDS),
        "-reset_timestamps", "1", str(pattern),
    ])
    chunks = sorted(work_dir.glob("audio_*.mp3"))
    if not chunks:
        raise RuntimeError("No audio track was found in the uploaded video")

    transcript = []
    offset = 0.0
    for chunk in chunks:
        result = _transcribe_chunk(chunk, api_key, model)
        segments = result.get("segments") or []
        if not segments:
            raise RuntimeError("The transcription response contained no timestamped segments")
        for segment in segments:
            try:
                start = offset + float(segment["start"])
                end = offset + float(segment["end"])
                text = str(segment.get("text", "")).strip()
            except (KeyError, TypeError, ValueError):
                continue
            if text and end > start:
                transcript.append({"start": round(start, 2), "end": round(end, 2), "text": text})
        offset += probe_duration(chunk)
    return transcript


def audio_peak_times(video_path):
    """Return sparse loudness peaks as weak cues, not clip decisions."""
    result = _run([
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-threads", "1",
        "-filter_threads", "1", "-i", str(video_path), "-vn",
        "-af", "aresample=8000,asetnsamples=n=8000,astats=metadata=1:reset=1,ametadata=print:file=-",
        "-f", "null", "-",
    ])
    frames = []
    pattern = re.compile(
        r"frame:\d+\s+pts:\S+\s+pts_time:([0-9.]+)(.*?)(?=frame:\d+|\Z)", re.S
    )
    for match in pattern.finditer(result.stdout):
        rms = re.search(r"lavfi\.astats\.Overall\.RMS_level=(-?[0-9.]+)", match.group(2))
        if rms:
            try:
                frames.append((float(match.group(1)), float(rms.group(1))))
            except ValueError:
                continue
    if len(frames) < 3:
        return []

    ordered = sorted(value for _, value in frames)
    median = ordered[len(ordered) // 2]
    threshold = median + 6.0
    peaks = []
    for index in range(1, len(frames) - 1):
        t, value = frames[index]
        if value >= threshold and value >= frames[index - 1][1] and value >= frames[index + 1][1]:
            peaks.append((value, t))
    selected = []
    for value, t in sorted(peaks, reverse=True):
        if all(abs(t - existing) >= 8 for existing in selected):
            selected.append(t)
        if len(selected) == 20:
            break
    return sorted(round(t, 1) for t in selected)


def scene_change_times(video_path):
    """Sample scene cuts with FFmpeg; these are supplemental visual cues."""
    result = _run([
        "ffmpeg", "-hide_banner", "-loglevel", "info", "-threads", "1",
        "-filter_threads", "1", "-i", str(video_path),
        "-vf", "fps=2,scale=320:-1,select='gt(scene,0.35)',showinfo",
        "-an", "-f", "null", "-",
    ])
    times = []
    for match in re.finditer(r"pts_time:([0-9.]+)", result.stderr):
        try:
            times.append(float(match.group(1)))
        except ValueError:
            continue
    if len(times) > 40:
        stride = len(times) / 40
        times = [times[int(index * stride)] for index in range(40)]
    return sorted({round(t, 1) for t in times})


def _transcript_batches(transcript, max_chars=26000):
    batches, current, chars = [], [], 0
    for segment in transcript:
        line = f"[{segment['start']:.2f}-{segment['end']:.2f}] {segment['text']}"
        if current and chars + len(line) > max_chars:
            batches.append(current)
            current, chars = [], 0
        current.append((segment, line))
        chars += len(line)
    if current:
        batches.append(current)
    return batches


def _chat_json(api_key, model, transcript_text, cues_text, duration):
    system = (
        "You are a careful short-form video editor. Suggest only moments supported by the transcript "
        "or the supplied audio/scene cues. Cues are weak evidence; do not select a moment based on "
        "loudness or a scene change alone. Prefer a self-contained funny line, exciting reaction, "
        "surprise, or complete story beat. Return valid JSON only, with a top-level clips array."
    )
    user = (
        f"Video duration: {duration:.2f} seconds. Propose up to 3 distinct clips from this transcript batch. "
        "Use absolute video timestamps from the bracketed lines. Each clip should be 12-60 seconds, "
        "include enough context to make sense, and fit within the video. Return exactly this shape: "
        '{"clips":[{"start":12.3,"end":42.1,"title":"Short title","reason":"Why this moment works",'
        '"score":8}]} where score is an integer 1-10. Do not invent events or timestamps. '
        f"\nSupplementary cues (not sufficient by themselves): {cues_text or 'none'}"
        f"\nTimestamped transcript:\n{transcript_text}"
    )
    messages = [{"role": "system", "content": system}, {"role": "user", "content": user}]
    formats = ["json_schema", "json_object", "text"] if model in GROQ_STRICT_JSON_MODELS else ["json_object", "text"]
    schema = {
        "type": "object",
        "properties": {
            "clips": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "start": {"type": "number"},
                        "end": {"type": "number"},
                        "title": {"type": "string"},
                        "reason": {"type": "string"},
                        "score": {"type": "integer"},
                    },
                    "required": ["start", "end", "title", "reason", "score"],
                    "additionalProperties": False,
                },
            },
        },
        "required": ["clips"],
        "additionalProperties": False,
    }

    for output_format in formats:
        payload = {
            "model": model,
            "messages": messages,
            "temperature": 0.2,
            "max_completion_tokens": 1800,
        }
        if output_format == "json_schema":
            payload["response_format"] = {
                "type": "json_schema",
                "json_schema": {"name": "clip_suggestions", "strict": True, "schema": schema},
            }
        elif output_format == "json_object":
            payload["response_format"] = {"type": "json_object"}
        else:
            payload["messages"] = [
                {"role": "system", "content": system + " Output one plain JSON object only; do not use markdown."},
                {"role": "user", "content": user},
            ]
        response = requests.post(
            f"{GROQ}/chat/completions",
            headers={"Authorization": f"Bearer {api_key}"},
            json=payload,
            timeout=(30, 180),
        )
        if not response.ok:
            can_retry = output_format != "text" and _is_json_validation_error(response)
            if output_format == "json_schema" and response.status_code == 400:
                error_text = _groq_error(response).lower()
                can_retry = can_retry or "schema" in error_text or "response_format" in error_text
            if can_retry:
                continue
            raise RuntimeError(f"Groq highlight analysis failed: {_groq_error(response)}")
        try:
            content = response.json()["choices"][0]["message"]["content"]
            result = _parse_json_object(content)
            if not isinstance(result.get("clips"), list):
                # Accept common alternate array names from non-schema models.
                for key in ("suggestions", "highlights", "clip_suggestions"):
                    if isinstance(result.get(key), list):
                        result = {"clips": result[key]}
                        break
            if not isinstance(result.get("clips"), list):
                raise ValueError("JSON response is missing its clips array")
            return result
        except (ValueError, KeyError, IndexError, TypeError) as exc:
            if output_format != "text":
                continue
            raise RuntimeError(
                "Groq returned a response that could not be parsed into clip suggestions. "
                "Try another chat model or run the analysis again."
            ) from exc
    raise RuntimeError("Groq could not return clip suggestions in a supported JSON format")


def suggest_candidates(transcript, duration, api_key, model, audio_peaks=None, scene_changes=None):
    candidates = []
    for batch in _transcript_batches(transcript):
        first = batch[0][0]["start"]
        last = batch[-1][0]["end"]
        cues = []
        cues.extend(f"audio loudness peak near {t:.1f}s" for t in (audio_peaks or []) if first <= t <= last)
        cues.extend(f"visual scene change near {t:.1f}s" for t in (scene_changes or []) if first <= t <= last)
        payload = _chat_json(api_key, model, "\n".join(line for _, line in batch), "; ".join(cues), duration)
        for item in payload.get("clips", []) if isinstance(payload, dict) else []:
            try:
                start, end = float(item["start"]), float(item["end"])
            except (KeyError, TypeError, ValueError):
                continue
            if start < 0 or end <= start or end > duration or end - start < 5 or end - start > 180:
                continue
            try:
                score = int(item.get("score", 5))
            except (TypeError, ValueError):
                score = 5
            candidates.append({
                "start": round(start, 2), "end": round(end, 2),
                "title": str(item.get("title") or "Suggested clip")[:100],
                "reason": str(item.get("reason") or "AI-selected highlight")[:500],
                "score": max(1, min(10, score)),
            })

    candidates.sort(key=lambda item: item["score"], reverse=True)
    distinct = []
    for candidate in candidates:
        midpoint = (candidate["start"] + candidate["end"]) / 2
        if all(abs(midpoint - (item["start"] + item["end"]) / 2) > 10 for item in distinct):
            distinct.append(candidate)
        if len(distinct) >= 8:
            break
    return sorted(distinct, key=lambda item: item["start"])


def analyze_video(video_path, work_dir, api_key, transcription_model, chat_model):
    transcript = transcribe_video(video_path, work_dir, api_key, transcription_model)
    peaks, scenes = [], []
    # Auxiliary cue extraction should not prevent transcript-based suggestions.
    try:
        peaks = audio_peak_times(video_path)
    except (RuntimeError, subprocess.SubprocessError):
        pass
    try:
        scenes = scene_change_times(video_path)
    except (RuntimeError, subprocess.SubprocessError):
        pass
    duration = probe_duration(video_path)
    candidates = suggest_candidates(transcript, duration, api_key, chat_model, peaks, scenes)
    return {"transcript": transcript, "candidates": candidates}


def render_vertical_clip(source, destination, start, end):
    duration = end - start
    vf = (
        "[0:v]split=2[bgsrc][fgsrc];"
        "[bgsrc]scale=360:640:force_original_aspect_ratio=increase,crop=360:640,"
        "boxblur=12:2,scale=1080:1920[bg];"
        "[fgsrc]scale=1080:-2[fg];[bg][fg]overlay=(W-w)/2:(H-h)/2:shortest=1[vout]"
    )
    _run([
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-threads", "1",
        "-filter_threads", "1", "-filter_complex_threads", "1", "-ss", f"{start:.3f}",
        "-i", str(source), "-t", f"{duration:.3f}", "-filter_complex", vf,
        "-map", "[vout]", "-map", "0:a?", "-c:v", "libx264", "-preset", "ultrafast",
        "-threads:v", "1", "-crf", "24", "-pix_fmt", "yuv420p", "-c:a", "aac",
        "-b:a", "96k", "-movflags", "+faststart",
        str(destination),
    ])
    return Path(destination)
