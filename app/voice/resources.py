"""Conservative resource admission for local inference and recording."""
from contextlib import asynccontextmanager, contextmanager
import asyncio
import ctypes
from ctypes import wintypes
import os
import subprocess
from threading import Condition, Event, RLock, Thread
from time import monotonic

from app.voice.runtime import AudioError, check_cancel


class Memory(ctypes.Structure):
    _fields_ = [("length", wintypes.DWORD), ("load", wintypes.DWORD)] + [
        (name, ctypes.c_ulonglong) for name in ("total", "available", "page_total", "page_free", "virtual_total", "virtual_free", "extended")
    ]


class ResourceScheduler:
    def __init__(self, sample=None):
        self.condition = Condition(RLock())
        self.active = set()
        self.recording = False
        self.playback = False
        self._sample = sample or self.sample
        self.last = {}
        self.peaks = {}
        self._cpu_previous = None
        self._gpu_lock = RLock()
        self._gpu_at = 0
        self._gpu = {}
        self.reclaimers = {}
        self.shutdown = Event()
        Thread(target=self._monitor, daemon=True, name="voice-resource-monitor").start()

    def _observe(self, *, fresh_gpu=False):
        with self._gpu_lock:
            if fresh_gpu:
                self._gpu_at = float("-inf")
            sample = self._sample()
        with self.condition:
            self.last = sample
            for key in ("ram_used", "vram_used"):
                if key in sample:
                    self.peaks[key] = max(sample[key], self.peaks.get(key, 0))
        return sample

    def _monitor(self):
        while not self.shutdown.wait(2):
            with self.condition:
                busy = bool(self.active)
            if busy:
                self._observe()

    def register_reclaimer(self, kind, callback):
        self.reclaimers[kind] = callback

    def reclaim(self, kind):
        sample = self._observe()
        low_ram = sample.get("ram_available", 2**40) < 1024**3
        low_vram = sample.get("vram_total", 2**40)-sample.get("vram_used", 0) < 768*1024**2
        if low_ram or low_vram:
            for name, callback in list(self.reclaimers.items()):
                if name != kind and name not in self.active and not (name == "tts" and "tts_overlap" in self.active):
                    callback()

    @staticmethod
    def _omni_vram_required(provider):
        margin = 768 * 1024**2
        if (provider.active_device or "").startswith("Vulkan"):
            # A resident GPU process has already paid for its weights.
            return margin
        return margin + provider.model.stat().st_size + provider.codec.stat().st_size

    def omni_gpu_pressure(self, provider, *, fresh_gpu=False):
        sample = self._observe(fresh_gpu=fresh_gpu)
        try:
            return ("vram_total" in sample and
                    sample["vram_total"] - sample.get("vram_used", 0) < self._omni_vram_required(provider))
        except OSError:
            return False

    def reserve_tts_model(self, provider, *, keep_llm=False, fresh_gpu=False):
        """Use the CPU for speech when the shared GPU has too little headroom."""
        sample = self._observe(fresh_gpu=fresh_gpu)
        device = getattr(provider, "device", "")
        free = sample.get("vram_total", 2**40) - sample.get("vram_used", 0)
        if hasattr(provider, "codec"):
            if device == "CPU":
                return device
            if "vram_total" not in sample:
                return "CPU" if device == "Auto" or keep_llm else device
            try:
                margin = self._omni_vram_required(provider)
            except OSError:
                return "CPU"
            return "CPU" if free < margin else ("Vulkan0" if device == "Auto" else device)
        if device in {"cuda", "auto"} and (keep_llm or free < 1024**3):
            return "cpu"

    def sample(self):
        result = {}
        try:
            memory = Memory()
            memory.length = ctypes.sizeof(memory)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(memory)):
                result.update(ram_total=memory.total, ram_available=memory.available, ram_used=memory.total-memory.available)
            idle, kernel, user = wintypes.FILETIME(), wintypes.FILETIME(), wintypes.FILETIME()
            if ctypes.windll.kernel32.GetSystemTimes(ctypes.byref(idle), ctypes.byref(kernel), ctypes.byref(user)):
                convert = lambda f: (f.dwHighDateTime << 32) | f.dwLowDateTime
                current = tuple(map(convert, (idle, kernel, user)))
                previous = self._cpu_previous
                self._cpu_previous = current
                if previous:
                    di, dk, du = (a-b for a,b in zip(current, previous))
                    if dk + du > 0:
                        result["cpu_percent"] = round(100 * (1 - di/(dk+du)), 1)
        except (AttributeError, OSError):
            pass
        if monotonic() - self._gpu_at > 4:
            try:
                probe = subprocess.run(["nvidia-smi", "--query-gpu=memory.total,memory.used,utilization.gpu",
                                        "--format=csv,noheader,nounits"], capture_output=True, text=True,
                                       timeout=2, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
                if probe.returncode == 0:
                    total, used, util = map(int, probe.stdout.splitlines()[0].split(","))
                    self._gpu = dict(vram_total=total*1024**2, vram_used=used*1024**2, gpu_percent=util)
                else:
                    self._gpu = {}
            except (OSError, ValueError, IndexError, subprocess.SubprocessError):
                self._gpu = {}
            self._gpu_at = monotonic()
        result.update(self._gpu)
        return result

    def _admit(self, kind):
        if not self.active:
            return True
        return (kind == "tts_overlap" and self.active == {"llm"} and
                self.last.get("ram_available", 0) >= 2 * 1024**3)

    def try_acquire(self, kind):
        if kind == "tts_overlap" and not self.last:
            self._observe()
        with self.condition:
            if not self._admit(kind):
                return False
            self.active.add(kind)
            return True

    def release(self, kind):
        try:
            self._observe()
        finally:
            with self.condition:
                self.active.discard(kind)
                self.condition.notify_all()

    @contextmanager
    def inference(self, kind, cancel: Event):
        while True:
            check_cancel(cancel)
            if self.try_acquire(kind):
                break
            cancel.wait(.1)
        try:
            self.reclaim(kind)
            yield
        finally:
            self.release(kind)

    @asynccontextmanager
    async def inference_async(self, kind):
        while not self.try_acquire(kind):
            await asyncio.sleep(.1)
        try:
            await asyncio.to_thread(self.reclaim, kind)
            yield
        finally:
            await asyncio.to_thread(self.release, kind)

    @contextmanager
    def capture(self):
        with self.condition:
            if self.recording or self.playback:
                raise AudioError("audio_busy", "Finalize a gravação ou reprodução atual.")
            self.recording = True
        try:
            yield
        finally:
            with self.condition:
                self.recording = False
                self.condition.notify_all()

    @contextmanager
    def output(self, cancel):
        with self.condition:
            while self.recording or self.playback:
                check_cancel(cancel)
                self.condition.wait(.1)
            check_cancel(cancel)
            self.playback = True
        try:
            yield
        finally:
            with self.condition:
                self.playback = False
                self.condition.notify_all()

    def status(self):
        with self.condition:
            active = sorted(self.active)
            recording, playing = self.recording, self.playback
        return {"active": active, "recording": recording, "playback": playing,
                "policy": "voice_with_chat", "resources": self._sample(), "observed_peaks": dict(self.peaks)}


scheduler = ResourceScheduler()
