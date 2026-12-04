"""OmniVoice.cpp's documented local HTTP server and CLI."""
from contextlib import contextmanager
from base64 import b64encode
from dataclasses import dataclass, replace
from functools import lru_cache
from collections import OrderedDict
import hashlib
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import re
import secrets
import socket
import struct
import subprocess
from tempfile import TemporaryDirectory
from threading import Event
from time import monotonic

import httpx

from app.config import DATA_DIR
from app.voice.runtime import AudioError, OwnedProcess, VoiceProfile, check_cancel
from app.voice.profiles import reference_path

logger = logging.getLogger("voice.omnivoice")
LANGUAGES = {"pt": "Portuguese", "ja": "Japanese", "en": "English", "auto": "None"}
FIXED = {0: 1, 1: 1, 2: 2, 3: 2, 4: 4, 5: 4, 6: 4, 7: 1, 10: 8, 11: 8, 12: 8}
PUBLISHED_ASSETS = {
    "Q8_0": (656, "2882d887921798aea13d45236556bdf8012842ab6f8cd2690943eead6289f298"),
    "Q4_K_M": (407, "4836ba5affcb83c04d08b3e96b6e48ac839947ee3864188739807b68e0e159c6"),
    "F32": (734, "83820c6316da023076af7c1d06de5e38dcd09ae9f42203675bf8b3bd9a58e330"),
}


@lru_cache(maxsize=1)
def enable_device_log():
    path = DATA_DIR / "voice/omnivoice.log"
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        handler = RotatingFileHandler(path, maxBytes=256 * 1024, backupCount=1, encoding="utf-8")
    except OSError:
        return
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)


@lru_cache(maxsize=8)
def _gguf_architecture(path: Path, modified: int, size: int) -> str:
    with path.open("rb") as file:
        def read(count):
            data = file.read(count)
            if len(data) != count:
                raise ValueError("GGUF truncado")
            return data

        def number(fmt):
            return struct.unpack("<" + fmt, read(struct.calcsize("<" + fmt)))[0]

        def skip(count):
            position = file.tell() + count
            if position > min(size, 32 * 1024 * 1024):
                raise ValueError("Metadados GGUF fora do limite")
            file.seek(position)

        def skip_value(kind):
            if kind in FIXED:
                skip(FIXED[kind])
            elif kind == 8:
                skip(number("Q"))
            elif kind == 9:
                item, count = number("I"), number("Q")
                if item in FIXED:
                    skip(count * FIXED[item])
                elif item == 8 and count <= 500_000:
                    for _ in range(count):
                        skip(number("Q"))
                else:
                    raise ValueError("Array GGUF inválido")
            else:
                raise ValueError("Tipo GGUF inválido")

        if read(4) != b"GGUF" or number("I") not in (2, 3):
            raise ValueError("Cabeçalho GGUF incompatível")
        number("Q")
        for _ in range(min(number("Q"), 4096)):
            length = number("Q")
            if length > 65536:
                raise ValueError("Chave GGUF inválida")
            key, kind = read(length), number("I")
            if key == b"general.architecture" and kind == 8:
                length = number("Q")
                if length > 128:
                    raise ValueError("Arquitetura GGUF inválida")
                return read(length).decode("ascii")
            skip_value(kind)
        raise ValueError("Arquitetura GGUF ausente")


@dataclass(frozen=True)
class OmniOptions:
    seed: int | None = None
    duration: float | None = None
    chunk_duration: float | None = None
    chunk_threshold: float | None = None
    reference_wav: Path | None = None
    reference_text: Path | None = None
    reference_rvq: Path | None = None


class OmniVoiceProvider:
    name = "omnivoice.cpp"
    # The server protocol defines PCM as 24 kHz, mono, signed 16-bit LE.
    pcm_rate = 24000
    pcm_channels = 1
    pcm_width = 2

    def __init__(self):
        folder = Path(os.environ.get("ASSISTANT_OMNI_DIR", str(DATA_DIR / "audio/omnivoice")))
        self.server = Path(os.environ.get("ASSISTANT_OMNI_SERVER", str(folder / "bin/tts-server.exe")))
        self.cli = Path(os.environ.get("ASSISTANT_OMNI_CLI", str(folder / "bin/omnivoice-tts.exe")))
        self.quant = os.environ.get("ASSISTANT_OMNI_QUANT", "Q8_0").upper()
        self.model = Path(os.environ.get("ASSISTANT_OMNI_MODEL", str(folder / "models" / f"omnivoice-base-{self.quant}.gguf")))
        self.codec = Path(os.environ.get("ASSISTANT_OMNI_CODEC", str(folder / "models/omnivoice-tokenizer-F32.gguf")))
        self.device = os.environ.get("ASSISTANT_OMNI_DEVICE", "Auto")
        self.compute_device = None
        self.gpu_retry_at = 0.0
        self.process = None
        self.url = None
        self.active_device = None
        self.token = None
        self.initialization_seconds = None
        self.warming = False
        self.warmed = False
        self.registered = OrderedDict()
        self.active_steps = None
        self.request_steps = False
        self.cli_process = None

    @property
    def steps(self):
        try:
            steps = int(os.environ.get("ASSISTANT_OMNI_STEPS", "8"))
        except ValueError as exc:
            raise AudioError("invalid_config", "ASSISTANT_OMNI_STEPS deve ser um inteiro.") from exc
        if not 1 <= steps <= 128:
            raise AudioError("invalid_config", "Use de 1 a 128 passos OmniVoice.")
        return steps

    def status(self):
        missing = [name for name, path in (("model", self.model), ("codec", self.codec)) if not path.is_file()]
        server, cli = self.supports_streaming, self.cli_ready
        if not server and not cli:
            missing.append("runtime")
        errors = []
        try:
            self.steps
        except AudioError as exc:
            errors.append(str(exc))
        if self.quant not in {"Q8_0", "Q4_K_M"} or not re.fullmatch(r"Auto|CPU|Vulkan[0-9]+", self.device):
            errors.append("Quantização ou dispositivo OmniVoice inválido.")
        for name, path, expected in (("model", self.model, "omnivoice-lm"), ("codec", self.codec, "omnivoice-tokenizer")):
            if name in missing:
                continue
            try:
                stat = path.stat()
                if _gguf_architecture(path, stat.st_mtime_ns, stat.st_size) != expected:
                    raise ValueError(f"esperado {expected}")
            except (OSError, ValueError) as exc:
                errors.append(f"{name}: {exc}")
        size = PUBLISHED_ASSETS.get(self.quant, (0, ""))[0] + PUBLISHED_ASSETS["F32"][0]
        server_running = self.process is not None and self.process.process.poll() is None
        cli_running = self.cli_process is not None and self.cli_process.process.poll() is None
        if server_running and self.url:
            model_state = "ready"
        elif server_running:
            model_state = "loading"
        elif cli_running:
            model_state = "cli_running"
        else:
            model_state = "unloaded"
        return {
            "engine": self.name, "available": not missing and not errors,
            "missing": missing, "error": "; ".join(errors) or None,
            "quantization": self.quant, "preferred_device": self.device,
            "requested_running_device": self.active_device,
            "published_weights_mb": size,
            "running": server_running or cli_running,
            "model_state": model_state,
            "warming": self.warming and server_running,
            "model_warmed": self.warmed and server_running,
            "model_persistent": server,
            "capabilities": {"persistent_server": server, "pcm_stream": server,
                             "cli": cli, "wav_line_stream": cli, "languages": list(LANGUAGES)},
        }

    @staticmethod
    @lru_cache(maxsize=16)
    def _help_file(executable, modified):
        result = subprocess.run(
            [str(executable), "--help"], cwd=executable.parent, capture_output=True,
            encoding="utf-8", errors="replace", timeout=8, shell=False,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        return result.stdout + result.stderr

    @staticmethod
    def _flags(executable):
        try:
            help_text = OmniVoiceProvider._help_file(executable, executable.stat().st_mtime_ns)
        except (OSError, subprocess.SubprocessError):
            return set()
        return set(re.findall(r"--[a-z][a-z-]+", help_text))

    @property
    def supports_streaming(self):
        required = {"--model", "--codec", "--local-auth"}
        return any(required <= self._flags(path) for path in (self.server, self.vulkan_server))

    @property
    def vulkan_server(self):
        return self.server.with_name("tts-server-vulkan.exe")

    @property
    def target_device(self):
        return self.compute_device or ("CPU" if self.device == "Auto" else self.device)

    @property
    def cli_ready(self):
        return {"--model", "--codec", "--steps", "--lang"} <= self._flags(self.cli)

    def probe(self):
        """Inspect the installed executables without opening a model or synthesizing."""
        return {name: sorted(self._flags(path)) for name, path in
                (("server", self.server), ("vulkan_server", self.vulkan_server),
                 ("cli", self.cli)) if path.is_file()}

    def verify_published_assets(self):
        """Compare only the published GGUF build; custom assets have their own hashes."""
        result = {}
        for label, path, kind in (("model", self.model, self.quant), ("codec", self.codec, "F32")):
            expected = PUBLISHED_ASSETS.get(kind)
            if expected is None or not path.is_file():
                result[label] = None
                continue
            with path.open("rb") as file:
                result[label] = hashlib.file_digest(file, "sha256").hexdigest() == expected[1]
        return result

    def _base(self, executable, device):
        return [str(executable), "--model", str(self.model), "--codec", str(self.codec), "--device", device]

    def _client(self, timeout):
        return httpx.Client(trust_env=False, timeout=timeout,
                            headers={"Authorization": f"Bearer {self.token}"})

    def _start(self, cancel, steps=None):
        enable_device_log()
        steps = self.steps if steps is None else steps
        if steps not in (4, 8, 16, 32):
            raise AudioError("invalid_config", "Refinamento: use 4, 8, 16 ou 32.")
        target = self.target_device
        if target.startswith("Vulkan") and monotonic() < self.gpu_retry_at:
            target = "CPU"
        if self.process is not None and self.process.process.poll() is None and self.active_device == target:
            if self.request_steps or self.active_steps == steps:
                return
        self.close()
        started = monotonic()
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        url = f"http://127.0.0.1:{port}"
        required = {"--host", "--port", "--device", "--model", "--codec", "--local-auth"}
        for device in dict.fromkeys((target, "CPU")):
            check_cancel(cancel)
            executable = self.server
            if self.vulkan_server.is_file() and (device.startswith("Vulkan") or not self.server.is_file()):
                executable = self.vulkan_server
            flags = self._flags(executable)
            if not required <= flags or ("--steps" not in flags and steps != 32):
                continue
            extra = ["--steps", str(steps)] if "--steps" in flags else []
            self.request_steps = "HTTP refinement_steps:" in self._help_file(executable, executable.stat().st_mtime_ns)
            self.token = secrets.token_hex(32)
            try:
                self.process = OwnedProcess(
                    self._base(executable, device) +
                    ["--host", "127.0.0.1", "--port", str(port), "--local-auth"] + extra,
                    cwd=executable.parent, stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    env=dict(os.environ, VICTORIQUE_OMNI_TOKEN=self.token),
                )
                with self._client(0.5) as client:
                    deadline = monotonic() + (15 if device.startswith("Vulkan") else 45)
                    while self.process.process.poll() is None and monotonic() < deadline:
                        check_cancel(cancel)
                        try:
                            if client.get(url + "/health").is_success and client.get(url + "/v1/models").is_success:
                                self.url, self.active_device = url, device
                                self.active_steps = steps
                                self.initialization_seconds = monotonic() - started
                                logger.info("OmniVoice residente pronto em %s", device)
                                return
                        except httpx.RequestError:
                            pass
                        cancel.wait(0.2)
            except OSError as exc:
                logger.warning("OmniVoice não iniciou em %s: %s", device, type(exc).__name__)
            except Exception:
                self.close()
                raise
            self.close()
            if device.startswith("Vulkan"):
                self.gpu_retry_at = monotonic() + 60
                logger.warning("OmniVoice não iniciou em %s; tentando CPU.", device)
        raise AudioError("startup_failed", "O servidor OmniVoice não carregou o modelo e o codec.")

    @contextmanager
    def _stream(self, text, profile, cancel, response_format, seed, *, gpu_only=False):
        steps = profile.refinement_steps or self.steps
        def chunks():
            self._start(cancel, steps)
            if gpu_only and not (self.active_device or "").startswith("Vulkan"):
                return
            for attempt in range(2):
                received = False
                try:
                    # Let the synthesis watchdog own the first-packet deadline.
                    payload = self._speech_payload(text, profile, cancel, response_format, seed, steps)
                    with self._client(httpx.Timeout(None, connect=10)) as client:
                        with client.stream("POST", self.url + "/v1/audio/speech", json=payload) as response:
                            response.raise_for_status()
                            for chunk in response.iter_bytes():
                                received = True
                                yield chunk
                    if received:
                        self.warmed = True
                    return
                except (httpx.HTTPError, AudioError) as exc:
                    check_cancel(cancel)
                    retryable = (isinstance(exc, httpx.RequestError) or
                                 isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code >= 500 or
                                 isinstance(exc, AudioError) and exc.code == "registration_failed")
                    if gpu_only or attempt or received or not retryable or not (self.active_device or "").startswith("Vulkan"):
                        if isinstance(exc, AudioError):
                            raise
                        raise AudioError("inference_failed", "Falha no servidor OmniVoice.") from exc
                    logger.warning("OmniVoice falhou em %s antes do áudio; tentando CPU.", self.active_device)
                    self.gpu_retry_at = monotonic() + 60
                    self._start(cancel, steps)

        iterator = chunks()
        try:
            yield iterator
        finally:
            iterator.close()

    def warm(self, profile, cancel):
        if self.warmed or not (self.active_device or "").startswith("Vulkan"):
            return
        text = {"pt": "Uma breve pausa.", "ja": "ひと休み。", "en": "A brief pause."}.get(profile.language, "A brief pause.")
        self.warming = True
        try:
            with self._stream(text, profile, cancel, "pcm", 42, gpu_only=True) as chunks:
                for _ in chunks:
                    check_cancel(cancel)
        finally:
            self.warming = False

    def _speech_payload(self, text, profile, cancel, response_format, seed, steps):
        payload = {"input": text, "language": LANGUAGES[profile.language], "response_format": response_format}
        if self.request_steps:
            payload["refinement_steps"] = steps
        voice = self._voice_name(profile, cancel)
        if voice:
            payload["voice"] = voice
        elif profile.instructions:
            payload["instructions"] = profile.instructions
        if seed is None:
            seed = profile.seed
        if seed is not None:
            payload["seed"] = seed
        return payload

    def _voice_name(self, profile, cancel):
        if not (profile.reference or profile.encoded_reference):
            return profile.registered_voice
        if not profile.authorized_reference or not profile.reference_transcript:
            raise AudioError("reference_authorization", "A referência OmniVoice não está autorizada ou transcrita.")
        root = DATA_DIR/"voice"/"references"
        encoded = False
        if profile.encoded_reference:
            try:
                if profile.encoded_codec != self.codec.name:
                    raise AudioError("reference_codec", "O RVQ usa um codec diferente do configurado.")
                path = reference_path(root, profile.encoded_reference, {".rvq"})
                encoded = True
            except AudioError:
                if not profile.reference:
                    raise
                path = reference_path(root, profile.reference, {".wav"})
        else:
            path = reference_path(root, profile.reference, {".wav"})
        check_cancel(cancel)
        stat = path.stat()
        if stat.st_size > 16*1024**2:
            raise AudioError("reference_limit", "Referência acima do limite local de 16 MiB.")
        digest = hashlib.sha256((str(path)+str(stat.st_size)+str(stat.st_mtime_ns)
                                 +profile.reference_transcript+str(self.codec)).encode()).hexdigest()[:24]
        name = "profile-" + digest
        if name not in self.registered:
            if len(self.registered) >= 16:
                oldest = next(iter(self.registered))
                try:
                    with self._client(15) as client:
                        response = client.delete(self.url + "/v1/audio/voices/" + oldest)
                        if response.status_code != 404:
                            response.raise_for_status()
                except httpx.HTTPError as exc:
                    raise AudioError("registration_failed", "Não foi possível liberar a referência anterior.") from exc
                self.registered.pop(oldest)
            with path.open("rb") as source:
                data = source.read(16*1024**2+1)
            if len(data) > 16*1024**2:
                raise AudioError("reference_limit", "Referência acima do limite local.")
            check_cancel(cancel)
            if encoded:
                self.register_rvq(name, profile.reference_transcript, data, cancel)
            else:
                try:
                    with self._client(30) as client:
                        result = client.post(self.url + "/v1/audio/voices", json={
                            "name": name, "ref_text": profile.reference_transcript,
                            "wav_b64": b64encode(data).decode("ascii"),
                        })
                        result.raise_for_status()
                except httpx.HTTPError as exc:
                    raise AudioError("registration_failed", "Falha no condicionamento local.") from exc
            self.registered[name] = None
        else:
            self.registered.move_to_end(name)
        return name

    def stream_pcm(self, text, profile, cancel):
        check_cancel(cancel)
        with self._stream(text, profile, cancel, "pcm", None) as chunks:
            for chunk in chunks:
                check_cancel(cancel)
                yield chunk

    def register_rvq(self, name: str, ref_text: str, codes: bytes, cancel: Event):
        """Keep caller-supplied, pre-encoded codes in this server session."""
        if not name or not ref_text or not codes:
            raise AudioError("invalid_reference", "Nome, transcrição e códigos RVQ são necessários.")
        self._start(cancel, self.active_steps or self.steps)
        check_cancel(cancel)
        try:
            with self._client(15) as client:
                response = client.post(self.url + "/v1/audio/voices", json={
                    "name": name, "ref_text": ref_text, "rvq_b64": b64encode(codes).decode("ascii"),
                })
                response.raise_for_status()
        except httpx.HTTPError as exc:
            raise AudioError("registration_failed", "Falha ao registrar os códigos RVQ locais.") from exc

    def _run_cli(self, text, profile, cancel, options):
        with TemporaryDirectory(prefix="victorique-omni-") as temporary:
            directory = Path(temporary)
            transcript = None
            if options.reference_text:
                transcript = directory / "reference.txt"
                transcript.write_text(options.reference_text, encoding="utf-8")
            return self._cli_wav(text, profile, cancel, options, directory / "speech.wav", transcript)

    def _cli_wav(self, text, profile, cancel, options, output, transcript):
        flags = self._flags(self.cli)
        args = ["--lang", LANGUAGES[profile.language], "--steps",
                str(profile.refinement_steps or self.steps), "-o", str(output)]
        for flag, value in (
            ("--instruct", profile.instructions), ("--seed", options.seed),
            ("--duration", options.duration), ("--chunk-duration", options.chunk_duration),
            ("--chunk-threshold", options.chunk_threshold), ("--ref-wav", options.reference_wav),
            ("--ref-text", transcript), ("--ref-rvq", options.reference_rvq),
        ):
            if value is not None:
                args += [flag, str(value)]
        required = set(args[::2]) - {"-o"} | {"--model", "--codec"}
        if not required <= flags:
            raise AudioError("unsupported_runtime", "CLI OmniVoice incompatível com os parâmetros solicitados.")
        failures = []
        for device in dict.fromkeys((self.target_device, "CPU")):
            check_cancel(cancel)
            command = self._base(self.cli, device)
            env = os.environ.copy()
            if "--device" not in flags:
                command = command[:-2]
                env["GGML_VK_VISIBLE_DEVICES"] = device.removeprefix("Vulkan") if device.startswith("Vulkan") else "-1"
            output.unlink(missing_ok=True)
            try:
                worker = OwnedProcess(
                    command + args, cwd=self.cli.parent, env=env,
                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                )
            except OSError as exc:
                logger.warning("OmniVoice CLI não iniciou no dispositivo %s: %s", device, type(exc).__name__)
                failures.append(f"{device}: falha ao iniciar ({type(exc).__name__})")
                continue
            self.cli_process = worker
            try:
                payload = text.encode("utf-8")
                while True:
                    check_cancel(cancel)
                    try:
                        _, stderr = worker.process.communicate(payload, timeout=0.25)
                        if worker.process.returncode == 0 and output.is_file():
                            if output.stat().st_size > 12 * 1024**2:
                                raise AudioError("buffer_limit", "Resposta WAV acima do limite.")
                            wav = output.read_bytes()
                            if wav.startswith(b"RIFF"):
                                return wav
                        logger.warning(
                            "OmniVoice CLI terminou sem áudio válido. dispositivo=%s código=%s arquivo=%s",
                            device, worker.process.returncode, output.is_file(),
                        )
                        failures.append(f"{device}: código {worker.process.returncode}, "
                                        + ("WAV inválido" if output.is_file() else "sem arquivo WAV"))
                        break
                    except subprocess.TimeoutExpired:
                        payload = None
            finally:
                self.cli_process = None
                worker.close()
        raise AudioError("inference_failed", "A CLI OmniVoice encerrou sem gerar áudio. " + "; ".join(failures))

    def audio(self, text: str, profile: VoiceProfile, cancel: Event, options: OmniOptions = OmniOptions()) -> bytes:
        check_cancel(cancel)
        if profile.language not in LANGUAGES:
            raise AudioError("language", "Idioma OmniVoice não configurado.")
        if (options.reference_wav and options.reference_rvq) or (
            bool(options.reference_text) != bool(options.reference_wav or options.reference_rvq)
        ):
            raise AudioError("reference", "Use WAV ou RVQ com a respectiva transcrição.")
        requires_cli = any(value is not None for value in (
            options.duration, options.chunk_duration, options.chunk_threshold,
            options.reference_wav, options.reference_rvq,
        ))
        if self.supports_streaming and not requires_cli:
            with self._stream(text, profile, cancel, "wav", options.seed) as chunks:
                wav = bytearray()
                for chunk in chunks:
                    check_cancel(cancel)
                    wav.extend(chunk)
                    if len(wav) > 12*1024**2:
                        raise AudioError("buffer_limit", "Resposta WAV acima do limite local.")
            if not wav.startswith(b"RIFF"):
                raise AudioError("invalid_audio", "Resposta OmniVoice sem WAV válido.")
            return bytes(wav)
        if not self.cli_ready or profile.registered_voice:
            raise AudioError("unsupported_runtime", "A configuração solicitada requer outro runtime OmniVoice.")
        if not requires_cli and (profile.reference or profile.encoded_reference):
            root = DATA_DIR / "voice/references"
            encoded = None
            if profile.encoded_reference and profile.encoded_codec == self.codec.name:
                try:
                    encoded = reference_path(root, profile.encoded_reference, {".rvq"})
                except AudioError:
                    if not profile.reference:
                        raise
            wav = None if encoded else reference_path(root, profile.reference, {".wav"})
            if not profile.authorized_reference or not profile.reference_transcript or not (wav or encoded):
                raise AudioError("reference", "A voz precisa de uma referência autorizada e transcrita.")
            options = replace(options, reference_wav=wav, reference_rvq=encoded,
                              reference_text=profile.reference_transcript)
        if profile.seed is not None and options.seed is None:
            options = replace(options, seed=profile.seed)
        return self._run_cli(text, profile, cancel, options)

    def close(self):
        process, self.process = self.process, None
        if process is not None:
            process.close()
        self.url = self.active_device = None
        self.warmed = False
        self.active_steps = None
        self.token = None
        self.registered.clear()
