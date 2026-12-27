"""The child process that makes captions: `python -m sanjuro_captions.transcribe ...`.

Run by the worker at low priority, so a crash or a memory spike can't take the server with it, and stopping is a
signal. It reads the video's audio in chunks with ffmpeg (16 kHz mono), runs faster-whisper on each, and appends
each cue to a WebVTT file as it's made, printing how far it got (`progress <seconds>`) after each chunk, and how
far it has heard (`heard <seconds>`) as each segment is decoded, for showing progress. Started
again with `--start` at the last progress, it carries on where it stopped.

`--detect` instead prints the language spoken in the first 30 seconds (`language <code> <probability>`).
"""

import argparse
import os
import shutil
import subprocess
import sys

SAMPLE_RATE = 16000
# Audio is read this many seconds at a time: memory stays small however long the video is, and a stop loses at
# most this much work.
CHUNK_S = 5 * 60
# A cue ending this close to a chunk's end may be cut off: it's made again at the start of the next chunk.
EDGE_S = 2.0
# A pause this long between words ends a cue. Whisper's segments can span a silence (the voice activity filter
# joins the speech on either side of it), so a segment's own times may start a cue long before anyone speaks.
PAUSE_S = 1.0
# A lone word at either end of a segment, this far from the rest, was aligned on the wrong side of a silence (often
# to a noise in the credits): it joins the rest of its segment instead of making a cue of its own.
STRAY_GAP_S = 5.0
# Words end a cue as soon as they're said: a cue stays up at least this long, or until the next one starts.
MIN_CUE_S = 1.5


def read_audio(source, start, length):
    """`length` seconds of `source`'s audio from `start`, as float32 samples."""
    import numpy as np  # with faster-whisper (requirements.txt)

    ffmpeg = shutil.which("ffmpeg") or "ffmpeg"
    command = [
        ffmpeg, "-v", "error", "-nostdin", "-ss", f"{start:.3f}", "-t", f"{length:.3f}", "-i", str(source),
        "-vn", "-ac", "1", "-ar", str(SAMPLE_RATE), "-f", "s16le", "-",
    ]  # fmt: skip
    raw = subprocess.run(command, capture_output=True, check=True).stdout
    return np.frombuffer(raw, np.int16).astype(np.float32) / 32768.0


def stamp(seconds):
    hours, rest = divmod(max(seconds, 0.0), 3600)
    minutes, secs = divmod(rest, 60)
    return f"{int(hours):02d}:{int(minutes):02d}:{secs:06.3f}"


def keep_before(path, seconds):
    """Drop cues starting at or after `seconds`: ones written after the last progress, before a stop."""
    with open(path, encoding="utf-8") as f:
        blocks = f.read().split("\n\n")
    kept = [blocks[0]]
    for block in blocks[1:]:
        start = block.split(" --> ", 1)[0].strip()
        if not start:
            continue
        h, m, s = start.split(":")
        if int(h) * 3600 + int(m) * 60 + float(s) < seconds - 0.001:
            kept.append(block)
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n\n".join(kept) + "\n\n")


def cues_from(segment):
    """`segment`'s cues as (start, end, text): its words, split where speech pauses, timed by the words."""
    words = [(w.word, w.start, w.end) for w in (segment.words or []) if w.word.strip()]
    if not words:
        text = segment.text.strip()
        return [(segment.start, segment.end, text)] if text else []
    # Each piece is [text, start, end, word count].
    pieces = []
    for text, start, end in words:
        if pieces and start - pieces[-1][2] < PAUSE_S:
            pieces[-1][0] += text
            pieces[-1][2] = end
            pieces[-1][3] += 1
        else:
            pieces.append([text, start, end, 1])
    if len(pieces) > 1 and pieces[0][3] == 1 and pieces[1][1] - pieces[0][2] >= STRAY_GAP_S:
        stray = pieces.pop(0)
        pieces[0][0] = stray[0] + pieces[0][0]
    if len(pieces) > 1 and pieces[-1][3] == 1 and pieces[-1][1] - pieces[-2][2] >= STRAY_GAP_S:
        pieces[-2][0] += pieces.pop()[0]
    return [(start, end, text.strip()) for text, start, end, _n in pieces if text.strip()]


def lingering(cues):
    """`cues` with each kept up for at least MIN_CUE_S, unless the next one starts sooner."""
    out = []
    for i, (start, end, text) in enumerate(cues):
        end = max(end, start + MIN_CUE_S)
        if i + 1 < len(cues):
            end = max(min(end, cues[i + 1][0]), cues[i][1])
        out.append((start, end, text))
    return out


def model_for(name, models_dir, threads):
    from faster_whisper import WhisperModel

    return WhisperModel(name, device="cpu", compute_type="int8", cpu_threads=threads, download_root=str(models_dir))


def detect(args):
    model = model_for(args.model, args.models_dir, args.threads)
    audio = read_audio(args.source, args.start, 30)
    _segments, info = model.transcribe(audio, beam_size=1, vad_filter=True)
    print(f"language {info.language} {info.language_probability:.2f}", flush=True)


def transcribe(args):
    model = model_for(args.model, args.models_dir, args.threads)
    out = args.out
    if not os.path.exists(out) or args.start <= 0:
        with open(out, "w", encoding="utf-8") as f:
            f.write("WEBVTT\n\n")
    else:
        keep_before(out, args.start)
    position = max(args.start, 0.0)
    while position < args.duration:
        length = min(CHUNK_S, args.duration - position)
        audio = read_audio(args.source, position, length)
        if audio.size == 0:
            break
        segments, _info = model.transcribe(
            audio,
            language=args.language,
            task=args.task,
            beam_size=1,
            vad_filter=True,
            # Without this, a model that loses its way repeats itself (or ".") to the end.
            condition_on_previous_text=False,
            # Segment times are only roughly where the speech is; words are aligned to the audio.
            word_timestamps=True,
        )
        chunk_end = audio.size / SAMPLE_RATE
        cues = []
        # Segments come as they're decoded: say how far it has heard, for the queue page (not for resuming).
        for seg in segments:
            cues.extend(cues_from(seg))
            print(f"heard {position + seg.end:.3f}", flush=True)
        final = position + chunk_end >= args.duration - 0.5
        advance = chunk_end
        # The last cue may have been cut off by the chunk's end: make it again at the start of the next chunk.
        if not final and len(cues) > 1 and chunk_end - cues[-1][1] < EDGE_S and cues[-1][0] > chunk_end / 2:
            advance = cues.pop()[0]
        with open(out, "a", encoding="utf-8") as f:
            for start, end, text in lingering(cues):
                f.write(f"{stamp(position + start)} --> {stamp(position + end)}\n{text}\n\n")
        position += advance
        print(f"progress {position:.3f}", flush=True)
    print("done", flush=True)


def main(argv=None):
    parser = argparse.ArgumentParser(prog="sanjuro_captions.transcribe")
    parser.add_argument("source")
    parser.add_argument("--model", required=True)
    parser.add_argument("--models-dir", required=True)
    parser.add_argument("--threads", type=int, default=os.cpu_count() or 4)
    parser.add_argument("--start", type=float, default=0.0)
    parser.add_argument("--detect", action="store_true")
    parser.add_argument("--out")
    parser.add_argument("--language")
    parser.add_argument("--task", choices=("transcribe", "translate"), default="transcribe")
    parser.add_argument("--duration", type=float, default=0.0)
    args = parser.parse_args(argv)
    if args.detect:
        detect(args)
    else:
        transcribe(args)


if __name__ == "__main__":
    sys.exit(main())
