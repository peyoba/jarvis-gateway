"""
Firmware delivery for board-side OTA.

The board (``main/ota_poll.c``) asks ``GET /firmware/latest`` 20 s after boot and then
every 6 hours. When the reported version is newer than the one it runs, it downloads
``url`` from this gateway and lets ``esp_https_ota`` verify, write the spare slot and reboot.
The gateway only reports a version and streams bytes.

The version comes from the image's own app descriptor (magic ``0xABCD5432`` at byte 32,
``version[32]`` at byte 48), so there is no separate version table to keep in sync:
rebuild the firmware and the new version is reported.
"""

from __future__ import annotations

import hashlib
import threading
from pathlib import Path
from typing import Any, BinaryIO, Dict, Optional, Tuple

BIN_URL = "/firmware/muse-gadget.bin"

APP_DESC_OFFSET = 32
APP_DESC_MAGIC = 0xABCD5432
VERSION_OFFSET = 48
VERSION_LEN = 32


class FirmwareStore:
    """读一个固件镜像的版本号和校验值；路径为空时表示不下发固件。"""

    def __init__(self, bin_path: str = ""):
        self.bin_path = Path(bin_path).expanduser() if bin_path else None
        self._lock = threading.Lock()
        self._cache: Tuple[Any, Optional[Dict[str, Any]]] = (None, None)

    def describe(self) -> Optional[Dict[str, Any]]:
        """返回 {version,size,sha256}；没配置、文件不在或不是 app 镜像时返回 None。"""
        if self.bin_path is None:
            return None
        try:
            st = self.bin_path.stat()
        except OSError:
            return None
        key = (st.st_mtime_ns, st.st_size)
        with self._lock:
            if self._cache[0] == key:
                return self._cache[1]
        try:
            with self.bin_path.open("rb") as fh:
                head = fh.read(VERSION_OFFSET + VERSION_LEN)
                digest = hashlib.sha256(head)
                for chunk in iter(lambda: fh.read(1 << 20), b""):
                    digest.update(chunk)
        except OSError:
            return None
        info = None
        if len(head) == VERSION_OFFSET + VERSION_LEN and int.from_bytes(
            head[APP_DESC_OFFSET:APP_DESC_OFFSET + 4], "little"
        ) == APP_DESC_MAGIC:
            raw = head[VERSION_OFFSET:].split(b"\x00", 1)[0]
            version = raw.decode("ascii", "replace").strip()
            if version:
                info = {"version": version, "size": st.st_size, "sha256": digest.hexdigest()}
        with self._lock:
            self._cache = (key, info)
        return info

    def latest(self) -> Optional[Dict[str, Any]]:
        """给板子看的清单；没有可用镜像时返回 None。"""
        info = self.describe()
        return dict(info, url=BIN_URL) if info else None

    def open_stream(self) -> Tuple[BinaryIO, int]:
        """打开镜像给 HTTP 层流式发送；返回 (file, size)。"""
        info = self.describe()
        if not info or self.bin_path is None:
            raise FileNotFoundError("no firmware image configured")
        return self.bin_path.open("rb"), info["size"]
