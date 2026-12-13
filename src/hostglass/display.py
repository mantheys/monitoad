"""Write frames straight to a Linux framebuffer. No X, Wayland or browser."""

from __future__ import annotations

import fcntl
import glob
import struct
from pathlib import Path

from PIL import Image

_FBIOGET_VSCREENINFO = 0x4600


class Framebuffer:
    def __init__(self, path: str, take_console: bool) -> None:
        self.f = open(path, "r+b", buffering=0)  # noqa: SIM115 (kept open for the process lifetime)
        v = struct.unpack("40I", fcntl.ioctl(self.f, _FBIOGET_VSCREENINFO, bytes(160)))
        self.width, self.height, self.yoffset, bpp, red = v[0], v[1], v[5], v[6], v[8]
        if bpp != 32:
            raise OSError(f"{path} is {bpp} bits per pixel; only 32 is supported")
        self.raw = "BGRX" if red == 16 else "RGBX"
        stride = Path(f"/sys/class/graphics/{Path(path).name}/stride")
        self.stride = int(stride.read_text()) if stride.exists() else self.width * 4
        self._unbound: list[Path] = []
        if take_console:
            self._take_console()

    def _take_console(self) -> None:
        """Detach the text console so kernel messages do not draw over the dashboard."""
        for name in glob.glob("/sys/class/vtconsole/vtcon*/name"):
            bind = Path(name).with_name("bind")
            if "frame buffer" in Path(name).read_text() and bind.read_text().strip() == "1":
                bind.write_text("0")
                self._unbound.append(bind)

    def show(self, image: Image.Image) -> None:
        self.f.seek(self.yoffset * self.stride)
        data = image.tobytes("raw", self.raw, self.stride)
        self.f.write(data)

    def close(self) -> None:
        for bind in self._unbound:
            bind.write_text("1")
        self.f.close()
