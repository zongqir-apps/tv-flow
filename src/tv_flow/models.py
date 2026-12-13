import json
import os
import re
import shutil
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import urljoin


def extract_first_media_url(playlist_text: str, base_url: str) -> Optional[str]:
    for raw in playlist_text.splitlines():
        line = raw.strip()
        if line and not line.startswith("#"):
            return urljoin(base_url, line)
    return None


def is_bare_ipv4_url(url: str) -> bool:
    return bool(re.match(r"^https?://\d+\.\d+\.\d+\.\d+(:\d+)?/", url))


def parse_json_lenient(raw_text: str) -> Optional[Dict[str, Any]]:
    """解析可能含单行 // 注释的 TVBox JSON 配置。"""
    cleaned = re.sub(r"^\s*//.*$", "", raw_text, flags=re.MULTILINE)
    try:
        data = json.loads(cleaned)
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def atomic_write_bytes(dest: Path, data: bytes) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(dest.parent), prefix=f".{dest.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp_name, 0o644)
        os.replace(tmp_name, dest)
    except Exception:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise


def atomic_write_text(dest: Path, text: str) -> None:
    atomic_write_bytes(dest, text.encode("utf-8"))


def atomic_copy(src: Path, dest: Path) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(dest.parent), prefix=f".{dest.name}.", suffix=".tmp")
    os.close(fd)
    try:
        shutil.copy2(src, tmp_name)
        os.chmod(tmp_name, 0o644)
        os.replace(tmp_name, dest)
    except Exception:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise


class StreamItem:
    def __init__(self, raw_extinf: str, url: str, channel_name: str, group_title: str = "", tvg_logo: str = ""):
        self.raw_extinf = raw_extinf
        self.url = url
        self.channel_name = channel_name
        self.group_title = group_title
        self.tvg_logo = tvg_logo
        self.latency_ms: float = 999999.0
        self.is_alive: bool = False

    def clean_name(self) -> str:
        name = self.channel_name.strip()
        # 先匹配 4K / 8K，避免被 CCTV-(\d+) 误吞成 CCTV-4 / CCTV-8
        if re.search(r"CCTV[-_ ]?4K", name, re.IGNORECASE):
            return "CCTV-4K"
        if re.search(r"CCTV[-_ ]?8K", name, re.IGNORECASE):
            return "CCTV-8K"

        cctv_match = re.search(r"CCTV[-_ ]?([0-9]+)(\+?)", name, re.IGNORECASE)
        if cctv_match:
            num = cctv_match.group(1)
            plus = cctv_match.group(2)
            return f"CCTV-{num}{plus}"

        ws_match = re.search(r"([\u4e00-\u9fa5]+卫视)", name)
        if ws_match:
            return ws_match.group(1)

        cleaned = re.sub(r"\[.*?\]|\(.*?\)|高清|超清|标清|1080P|4K|50fps|HD|「.*?」", "", name).strip()
        return cleaned


def parse_m3u(content: str) -> List[StreamItem]:
    items: List[StreamItem] = []
    extinf = ""
    for raw in content.splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith("#EXTINF:"):
            extinf = line
        elif line.startswith("http") and extinf:
            url = line.strip()
            url_clean = url.lower().split("?")[0]
            if any(url_clean.endswith(ext) for ext in (".mp4", ".flv", ".mkv", ".avi")):
                extinf = ""
                continue
            if any(bad in url.lower() for bad in ("kwimgs.com", "bdstatic.com", "douyinvod.com")):
                extinf = ""
                continue

            name_match = re.search(r",([^,]+)$", extinf)
            name = name_match.group(1).strip() if name_match else ""

            group_match = re.search(r'group-title="([^"]+)"', extinf)
            group = group_match.group(1).strip() if group_match else ""

            logo_match = re.search(r'tvg-logo="([^"]+)"', extinf)
            logo = logo_match.group(1).strip() if logo_match else ""

            items.append(StreamItem(extinf, url, name, group, logo))
            extinf = ""
    return items


def count_m3u_channels(path: Path) -> int:
    if not path.exists():
        return 0
    try:
        return sum(1 for line in path.read_text(encoding="utf-8", errors="ignore").splitlines() if line.startswith("#EXTINF:"))
    except Exception:
        return 0
