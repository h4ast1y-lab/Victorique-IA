"""Transcreve um arquivo com pesos locais no ambiente do Faster Whisper."""
import json
import sys

RATE = 16000
MAX_SAMPLES = 60 * RATE


def read_audio(path):
    import av
    import numpy as np

    resampler = av.AudioResampler(format="s16", layout="mono", rate=RATE)
    frames = []
    count = 0
    with open(path, "rb") as source, av.open(source) as container:
        if not container.streams.audio:
            return None
        for frame in container.decode(audio=0):
            for item in resampler.resample(frame):
                count += item.samples
                if count > MAX_SAMPLES:
                    raise OverflowError
                frames.append(item.to_ndarray().ravel())
        tail = resampler.resample(None) if frames else []
        if count + sum(item.samples for item in tail) > MAX_SAMPLES:
            raise OverflowError
        frames.extend(item.to_ndarray().ravel() for item in tail)
    if count < 1600:
        return None
    return np.concatenate(frames).astype(np.float32) / 32768.0


def transcribe(model_path, audio_path, language, device):
    import av
    from faster_whisper import WhisperModel

    try:
        audio = read_audio(audio_path)
    except OverflowError:
        return {"error": "audio_too_long", "message": "O reconhecimento aceita até 60 segundos por gravação."}
    except (OSError, ValueError, av.error.FFmpegError):
        return {"error": "invalid_audio", "message": "Não foi possível ler o arquivo de áudio."}
    if audio is None:
        return {"text": None}
    model = WhisperModel(model_path, device=device, local_files_only=True,
                         compute_type="int8" if device == "cpu" else "int8_float16",
                         cpu_threads=4)
    segments, _ = model.transcribe(audio, language=None if language == "auto" else language,
                                   vad_filter=True, beam_size=3, hotwords="Victorique")
    return {"text": " ".join(segment.text.strip() for segment in segments).strip() or None}


if __name__ == "__main__":
    print(json.dumps(transcribe(*sys.argv[1:])))
