"""头像圣诞帽插件的异步 HTTP 与图像处理客户端。

本模块零 AstrBot 依赖，仅使用镜像内已预装的 `httpx`（>=0.28.1）与 `Pillow`（>=11.2.1）
以及 Python 标准库。所有 HTTP 请求强制 `trust_env=False`，不读取代理环境变量；
自定义 CA 证书严格校验，绝不静默降级为跳过 TLS 校验。
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import ipaddress
import socket
import ssl
import statistics
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlparse

import httpx
from PIL import Image as PILImage
from PIL import ImageOps

if __package__:
    from .santahat_logic import (
        MODE_AVATAR,
        MODE_IMAGE,
        avatar_urls,
        clamp_int,
        is_valid_qq,
        normalize_edits_url,
        normalize_output_format,
        redact_secret,
    )
else:  # 允许测试直接将插件目录加入 sys.path 后 import image_client
    from santahat_logic import (
        MODE_AVATAR,
        MODE_IMAGE,
        avatar_urls,
        clamp_int,
        is_valid_qq,
        normalize_edits_url,
        normalize_output_format,
        redact_secret,
    )

MAX_INPUT_IMAGE_BYTES = 15 * 1024 * 1024  # 15 MB（QQ 头像与输入图片下载/读取上限）
MAX_OUTPUT_DOWNLOAD_BYTES = 30 * 1024 * 1024  # 30 MB（data[0].url 回落下载上限）
MIN_VALID_IMAGE_BYTES = 10_000  # 低于 10 KB 视为截断或损坏图，可按 max_retries 重试
MAX_INPUT_IMAGE_SIDE = 2048  # 输入图长边上限（控体积，不改变图片模式宽高比）
IMAGE_MODE_MAX_OUTPUT_SIDE = 1600  # 图片模式输出长边上限（等比缩小，绝不裁正方形）
MAX_RESULT_REDIRECTS = 3
DEFAULT_AVATAR_TIMEOUT = 20.0
_STREAM_CHUNK_SIZE = 65536

TRANSIENT_HTTP_STATUSES = frozenset({429, 502, 503, 504})
TRANSIENT_ERROR_MARKERS = (
    "invalid sse data json",
    "rate limit",
    "resource exhausted",
    "overloaded",
    "internal error",
    "bad gateway",
    "service unavailable",
    "gateway timeout",
    "temporarily unavailable",
)
_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
_SSL_ERROR_HINTS = (
    "certificate verify failed",
    "self-signed certificate",
    "self signed certificate",
    "ssl:",
    "tlsv1",
    "unable to get local issuer certificate",
)

# 兼容 Pillow 旧/新版本的重采样枚举
_RESAMPLE_LANCZOS = getattr(PILImage, "Resampling", PILImage).LANCZOS
_DECOMPRESSION_BOMB_ERROR = getattr(PILImage, "DecompressionBombError", ValueError)


# ==================== 异常与结果模型 ====================


class SantaHatError(Exception):
    """插件可预期业务异常；`user_message` 面向群聊用户，`str(self)` 面向脱敏日志。"""

    def __init__(
        self,
        detail: str,
        *,
        user_message: str,
        retryable: bool = False,
        is_timeout: bool = False,
    ) -> None:
        super().__init__(detail)
        self.user_message = user_message
        self.retryable = retryable
        self.is_timeout = is_timeout


class ConfigError(SantaHatError):
    """插件配置缺失或不合法（缺少 API Key、Base URL 无效、CA 证书无效等）。"""


class AvatarFetchError(SantaHatError):
    """拉取或解码 QQ 头像失败。"""


class ImageInputError(SantaHatError):
    """图片模式下读取或解码输入图片失败。"""


class ImageApiError(SantaHatError):
    """调用 `/v1/images/edits` 或解析/下载返回图片失败。"""


@dataclass(frozen=True)
class EditRequest:
    """一次 `/v1/images/edits` 调用的完整参数快照（方便未来多预设复用）。"""

    image_png: bytes
    api_base_url: str
    api_key: str
    model: str
    prompt: str
    mode: str = MODE_AVATAR
    image_size: str = "1024x1024"
    image_quality: str = "medium"
    ca_cert: str = ""
    timeout_seconds: int = 180
    max_retries: int = 1
    output_size: int = 640
    output_format: str = "png"
    max_image_mode_side: int = IMAGE_MODE_MAX_OUTPUT_SIDE


@dataclass(frozen=True)
class EditResult:
    """改图成功结果。"""

    image_bytes: bytes
    output_format: str
    width: int
    height: int
    attempts: int
    elapsed: float


# ==================== TLS 证书校验 ====================


def _normalize_inline_pem(text: str) -> str:
    """规范化直接粘贴的 PEM 正文，兼容 WebUI 单行 `\\n` / `\\r\\n` 转义。"""
    normalized = text.replace("\\r\\n", "\n").replace("\\n", "\n")
    normalized = normalized.replace("\r\n", "\n").replace("\r", "\n")
    return normalized.strip()


def build_ssl_verify(ca_cert: str | None) -> bool | ssl.SSLContext:
    """构造 `httpx` 的 TLS 校验参数。

    - 留空：返回 `True`（走系统/certifi 默认 CA；对 `http://` 自动不生效）。
    - 内联 PEM（含 `-----BEGIN `）：解析为严格校验的 `ssl.SSLContext`（兼容单行 `\\n` 转义）。
    - 文件路径：要求文件存在且为合法 PEM 证书文件，加载为严格校验的 `ssl.SSLContext`。
    - 任何无效输入均抛出 `ConfigError`，**绝不返回 `False` 或关闭证书/主机名校验**。
    """
    raw = str(ca_cert or "").strip()
    if not raw:
        return True

    user_msg = "⚠️ 圣诞帽插件的 CA 证书配置无效，请联系管理员检查 ca_cert 设置~"

    if "-----BEGIN " in raw:
        pem_text = _normalize_inline_pem(raw)
        if "-----BEGIN CERTIFICATE-----" not in pem_text and "-----BEGIN TRUSTED CERTIFICATE-----" not in pem_text and "-----BEGIN X509 CERTIFICATE-----" not in pem_text:
            raise ConfigError(
                "ca_cert 包含不支持的 PEM 块（需要 CERTIFICATE）",
                user_message=user_msg,
            )
        if "-----END " not in pem_text:
            raise ConfigError(
                "ca_cert PEM 正文缺少 END 标记",
                user_message=user_msg,
            )
        try:
            ctx = ssl.create_default_context(cadata=pem_text)
        except (ssl.SSLError, ValueError, OSError) as exc:
            raise ConfigError(
                f"ca_cert PEM 正文解析失败: {exc}",
                user_message=user_msg,
            ) from exc
        if ctx.cert_store_stats().get("x509", 0) <= 0:
            raise ConfigError(
                "ca_cert PEM 正文未加载到任何有效 X.509 证书",
                user_message=user_msg,
            )
        ctx.check_hostname = True
        ctx.verify_mode = ssl.CERT_REQUIRED
        return ctx

    if "\x00" in raw:
        raise ConfigError("ca_cert 文件路径包含非法空字符", user_message=user_msg)

    path = Path(raw)
    try:
        exists = path.exists()
        is_file = path.is_file() if exists else False
    except OSError as exc:
        raise ConfigError(
            f"ca_cert 文件路径无法访问 ({raw}): {exc}",
            user_message=user_msg,
        ) from exc

    if not exists:
        raise ConfigError(
            f"ca_cert 文件不存在: {raw}",
            user_message=user_msg,
        )
    if not is_file:
        raise ConfigError(
            f"ca_cert 路径不是普通文件: {raw}",
            user_message=user_msg,
        )

    try:
        ctx = ssl.create_default_context(cafile=str(path))
    except (ssl.SSLError, ValueError, OSError) as exc:
        raise ConfigError(
            f"ca_cert 文件加载失败 ({raw}): {exc}",
            user_message=user_msg,
        ) from exc
    if ctx.cert_store_stats().get("x509", 0) <= 0:
        raise ConfigError(
            f"ca_cert 文件未包含任何有效 X.509 证书: {raw}",
            user_message=user_msg,
        )
    ctx.check_hostname = True
    ctx.verify_mode = ssl.CERT_REQUIRED
    return ctx


def _is_ssl_error(exc: BaseException) -> bool:
    """判断异常链中是否包含 TLS/SSL 证书校验错误（此类错误绝不重试）。"""
    seen: set[int] = set()
    cur: BaseException | None = exc
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        if isinstance(cur, ssl.SSLError):
            return True
        msg = str(cur).lower()
        if any(hint in msg for hint in _SSL_ERROR_HINTS):
            return True
        cur = cur.__cause__ or cur.__context__
    return False


# ==================== SSRF 防护 ====================


def is_public_ip(ip_str: str) -> bool:
    """判断 IP 是否为可安全访问的公网地址（拒绝私网/回环/链路本地/保留/映射地址）。"""
    try:
        ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address = ipaddress.ip_address(ip_str)
    except ValueError:
        return False

    if isinstance(ip_obj, ipaddress.IPv6Address):
        if ip_obj.ipv4_mapped is not None:
            ip_obj = ip_obj.ipv4_mapped
        else:
            if ip_obj.sixtofour is not None and not is_public_ip(str(ip_obj.sixtofour)):
                return False
            if ip_obj.teredo is not None:
                server_ip, client_ip = ip_obj.teredo
                if not is_public_ip(str(server_ip)) or not is_public_ip(str(client_ip)):
                    return False

    return not (
        ip_obj.is_private
        or ip_obj.is_loopback
        or ip_obj.is_link_local
        or ip_obj.is_multicast
        or ip_obj.is_reserved
        or ip_obj.is_unspecified
        or not ip_obj.is_global
    )


def _normalize_host(host: str | None) -> str:
    return (host or "").strip().strip("[]").lower().rstrip(".")


def _same_host(url: str, allowed_host: str | None) -> bool:
    if not allowed_host:
        return False
    return _normalize_host(urlparse(url).hostname) == _normalize_host(allowed_host)


async def _default_dns_resolver(host: str, port: int) -> list[str]:
    loop = asyncio.get_running_loop()
    infos = await loop.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    ips: list[str] = []
    for info in infos:
        sockaddr = info[4]
        if sockaddr and sockaddr[0]:
            ips.append(str(sockaddr[0]).split("%", 1)[0])
    return ips


async def validate_download_url(
    url: str,
    *,
    allowed_host: str | None = None,
    dns_resolver: Callable[[str, int], Awaitable[list[str]]] | None = None,
) -> None:
    """校验返回结果里的 `data[0].url` 是否安全（防 SSRF）。

    仅允许 `http`/`https`；若 host 与 `api_base_url` 的 host 相同则放行，
    否则要求解析出的所有 IP 全部为公网地址。
    """
    parsed = urlparse(str(url or "").strip())
    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https"):
        raise ImageApiError(
            f"结果图片 URL 协议非法: {parsed.scheme!r}",
            user_message="😵 接口返回了无效的图片地址，请稍后再试~",
            retryable=False,
        )
    host = _normalize_host(parsed.hostname)
    if not host:
        raise ImageApiError(
            "结果图片 URL 缺少主机名",
            user_message="😵 接口返回了无效的图片地址，请稍后再试~",
            retryable=False,
        )

    if allowed_host and host == _normalize_host(allowed_host):
        return

    # 1) IP 字面量直接判断
    raw_host = host.split("%", 1)[0]
    try:
        ipaddress.ip_address(raw_host)
    except ValueError:
        pass
    else:
        if not is_public_ip(raw_host):
            raise ImageApiError(
                f"拒绝下载非公网结果图片 IP: {raw_host}",
                user_message="😵 接口返回的图片地址不安全，已拦截下载~",
                retryable=False,
            )
        return

    # 2) 域名解析并检查全部 IP
    port = parsed.port or (443 if scheme == "https" else 80)
    resolver = dns_resolver or _default_dns_resolver
    try:
        ips = await resolver(host, port)
    except (OSError, socket.gaierror) as exc:
        raise ImageApiError(
            f"结果图片域名解析失败 ({host}): {exc}",
            user_message="😵 无法下载生成的图片，请稍后再试~",
            retryable=False,
        ) from exc

    if not ips:
        raise ImageApiError(
            f"结果图片域名未解析到任何 IP: {host}",
            user_message="😵 无法下载生成的图片，请稍后再试~",
            retryable=False,
        )
    for ip_str in ips:
        if not is_public_ip(ip_str):
            raise ImageApiError(
                f"拒绝下载解析到非公网 IP 的结果图片: {host} -> {ip_str}",
                user_message="😵 接口返回的图片地址不安全，已拦截下载~",
                retryable=False,
            )


# ==================== 流式下载辅助 ====================


async def _read_limited_bytes(
    resp: httpx.Response,
    max_bytes: int,
    *,
    too_large_exc: Callable[[int], SantaHatError],
) -> bytes:
    content_length = resp.headers.get("content-length")
    if content_length is not None:
        try:
            declared = int(content_length.strip())
        except ValueError:
            declared = -1
        if declared > max_bytes:
            raise too_large_exc(declared)

    buf = bytearray()
    async for chunk in resp.aiter_bytes(chunk_size=_STREAM_CHUNK_SIZE):
        if not chunk:
            continue
        buf.extend(chunk)
        if len(buf) > max_bytes:
            raise too_large_exc(len(buf))
    return bytes(buf)


def _client_kwargs(
    *,
    timeout: httpx.Timeout | float,
    verify: bool | ssl.SSLContext = True,
    transport: httpx.AsyncBaseTransport | None = None,
    follow_redirects: bool = False,
    max_redirects: int = MAX_RESULT_REDIRECTS,
) -> dict[str, Any]:
    kwargs: dict[str, Any] = {
        "timeout": timeout,
        "trust_env": False,
        "follow_redirects": follow_redirects,
        "max_redirects": max_redirects,
    }
    if transport is not None:
        kwargs["transport"] = transport
    else:
        kwargs["verify"] = verify
    return kwargs


# ==================== QQ 头像下载 ====================


async def fetch_qq_avatar(
    qq: str,
    *,
    timeout: float = DEFAULT_AVATAR_TIMEOUT,
    max_bytes: int = MAX_INPUT_IMAGE_BYTES,
    transport: httpx.AsyncBaseTransport | None = None,
) -> bytes:
    """拉取 QQ 640px 头像（优先 HTTPS，失败回落 HTTP），上限默认 15 MB。"""
    if not is_valid_qq(qq):
        raise AvatarFetchError(
            f"非法 QQ 号: {qq!r}",
            user_message="😵 目标 QQ 号无效，无法获取头像~",
        )

    urls = avatar_urls(qq)
    last_err = "unknown error"
    http_timeout = httpx.Timeout(
        connect=min(10.0, float(timeout)),
        read=float(timeout),
        write=min(10.0, float(timeout)),
        pool=min(10.0, float(timeout)),
    )

    for url in urls:
        try:
            async with httpx.AsyncClient(
                **_client_kwargs(
                    timeout=http_timeout,
                    verify=True,
                    transport=transport,
                    follow_redirects=True,
                    max_redirects=MAX_RESULT_REDIRECTS,
                )
            ) as client:
                async with client.stream("GET", url) as resp:
                    if resp.status_code != 200:
                        last_err = f"HTTP {resp.status_code} ({url})"
                        continue
                    data = await _read_limited_bytes(
                        resp,
                        max_bytes,
                        too_large_exc=lambda n: AvatarFetchError(
                            f"头像体积超限 ({n} > {max_bytes} bytes)",
                            user_message="😵 对方头像文件太大啦（超过 15 MB），无法处理~",
                        ),
                    )
                    if not data:
                        last_err = f"空响应 ({url})"
                        continue
                    return data
        except AvatarFetchError:
            raise
        except httpx.HTTPError as exc:
            last_err = f"{type(exc).__name__}: {exc}"
            continue

    raise AvatarFetchError(
        f"获取 QQ({qq}) 头像失败: {last_err}",
        user_message="😵 获取对方 QQ 头像失败了，请稍后再试试吧~",
    )


# ==================== Pillow 图像预处理与后处理 ====================


def _to_first_frame_rgb(
    raw_bytes: bytes,
    *,
    bg_color: tuple[int, int, int] = (255, 255, 255),
) -> PILImage.Image:
    """解码图片为 RGB（动图取首帧、修正 EXIF 方向、透明通道合成到纯色底）。"""
    with PILImage.open(BytesIO(raw_bytes)) as opened:
        if getattr(opened, "is_animated", False) or getattr(opened, "n_frames", 1) > 1:
            opened.seek(0)
        opened.load()
        im = ImageOps.exif_transpose(opened)
        if im.width <= 0 or im.height <= 0:
            raise ValueError(f"无效图片尺寸: {im.size}")

        has_alpha = (
            im.mode in ("RGBA", "LA", "PA")
            or ("transparency" in im.info and im.mode in ("P", "L", "RGB"))
        )
        if has_alpha:
            rgba = im.convert("RGBA")
            bg = PILImage.new("RGBA", rgba.size, (*bg_color, 255))
            return PILImage.alpha_composite(bg, rgba).convert("RGB")
        return im.convert("RGB")


def _border_median_color(im: PILImage.Image) -> tuple[int, int, int]:
    """采样四条边缘像素的中位色，用于非正方形头像补齐背景。"""
    w, h = im.size
    step_x = max(1, w // 200)
    step_y = max(1, h // 200)
    rs: list[int] = []
    gs: list[int] = []
    bs: list[int] = []

    def _add(px: Any) -> None:
        rs.append(int(px[0]))
        gs.append(int(px[1]))
        bs.append(int(px[2]))

    for x in range(0, w, step_x):
        _add(im.getpixel((x, 0)))
        if h > 1:
            _add(im.getpixel((x, h - 1)))
    for y in range(1, h - 1, step_y):
        _add(im.getpixel((0, y)))
        if w > 1:
            _add(im.getpixel((w - 1, y)))

    if not rs:
        return (255, 255, 255)
    return (
        int(statistics.median(rs)),
        int(statistics.median(gs)),
        int(statistics.median(bs)),
    )


def _resize_long_side(im: PILImage.Image, max_side: int) -> PILImage.Image:
    """长边超过 `max_side` 时等比缩小（绝不裁切）。"""
    w, h = im.size
    longest = max(w, h)
    if max_side <= 0 or longest <= max_side:
        return im
    scale = max_side / longest
    new_w = max(1, round(w * scale))
    new_h = max(1, round(h * scale))
    return im.resize((new_w, new_h), _RESAMPLE_LANCZOS)


def prepare_avatar_png(
    raw_bytes: bytes,
    *,
    max_side: int = MAX_INPUT_IMAGE_SIDE,
) -> bytes:
    """头像模式输入预处理：取首帧、白底合成透明、非正方形按边缘中位色居中 pad 成正方形、转 PNG。"""
    if not raw_bytes:
        raise AvatarFetchError(
            "头像内容为空",
            user_message="😵 获取到的 QQ 头像为空，请稍后再试~",
        )
    try:
        im = _to_first_frame_rgb(raw_bytes, bg_color=(255, 255, 255))
    except _DECOMPRESSION_BOMB_ERROR as exc:
        raise AvatarFetchError(
            f"头像分辨率过高被拒绝: {exc}",
            user_message="😵 对方头像分辨率过高，无法处理~",
        ) from exc
    except (OSError, ValueError, SyntaxError, EOFError) as exc:
        raise AvatarFetchError(
            f"头像解码失败: {exc}",
            user_message="😵 获取到的 QQ 头像不是有效图片，请稍后再试~",
        ) from exc

    w, h = im.size
    if w != h:
        side = max(w, h)
        pad_color = _border_median_color(im)
        canvas = PILImage.new("RGB", (side, side), pad_color)
        canvas.paste(im, ((side - w) // 2, (side - h) // 2))
        im = canvas

    im = _resize_long_side(im, max_side)
    buf = BytesIO()
    im.save(buf, format="PNG")
    return buf.getvalue()


def prepare_image_png(
    raw_bytes: bytes,
    *,
    max_side: int = MAX_INPUT_IMAGE_SIDE,
) -> bytes:
    """图片模式输入预处理：保持原始宽高比（不 pad 不裁切），取首帧、白底合成透明、超长边等比缩小、转 PNG。"""
    if not raw_bytes:
        raise ImageInputError(
            "输入图片为空",
            user_message="😵 没有读到有效的图片内容，换一张试试吧~",
        )
    try:
        im = _to_first_frame_rgb(raw_bytes, bg_color=(255, 255, 255))
    except _DECOMPRESSION_BOMB_ERROR as exc:
        raise ImageInputError(
            f"输入图片分辨率过高被拒绝: {exc}",
            user_message="😵 这张图片分辨率太高啦，缩小一点再发吧~",
        ) from exc
    except (OSError, ValueError, SyntaxError, EOFError) as exc:
        raise ImageInputError(
            f"输入图片解码失败: {exc}",
            user_message="😵 这张图片无法解码，换一张试试吧~",
        ) from exc

    im = _resize_long_side(im, max_side)
    buf = BytesIO()
    im.save(buf, format="PNG")
    return buf.getvalue()


def postprocess_output_image(
    raw_bytes: bytes,
    *,
    mode: str = MODE_AVATAR,
    output_size: int = 640,
    output_format: str = "png",
    max_image_mode_side: int = IMAGE_MODE_MAX_OUTPUT_SIDE,
) -> tuple[bytes, str, int, int]:
    """校验并后处理模型生成的图片，返回 `(bytes, format, width, height)`。

    - 头像模式：`output_size > 0` 时居中裁成正方形并 LANCZOS 缩放到 `output_size x output_size`。
    - 图片模式：**绝不裁成正方形**，保持模型生成比例；仅在长边超过 `max_image_mode_side` 时等比缩小。
    """
    try:
        im = _to_first_frame_rgb(raw_bytes, bg_color=(255, 255, 255))
    except _DECOMPRESSION_BOMB_ERROR as exc:
        raise ImageApiError(
            f"返回图片分辨率过高被拒绝: {exc}",
            user_message="😵 生成的图片尺寸异常，请稍后再试~",
            retryable=False,
        ) from exc
    except (OSError, ValueError, SyntaxError, EOFError) as exc:
        raise ImageApiError(
            f"返回图片解码失败: {exc}",
            user_message="😵 生成的图片损坏了，请稍后再试~",
            retryable=True,
        ) from exc

    if mode == MODE_AVATAR:
        target = clamp_int(output_size, 0, 0, 2048)
        if target > 0:
            w, h = im.size
            if w != h:
                side = min(w, h)
                left = (w - side) // 2
                top = (h - side) // 2
                im = im.crop((left, top, left + side, top + side))
            if im.size != (target, target):
                im = im.resize((target, target), _RESAMPLE_LANCZOS)
    elif mode == MODE_IMAGE and max_image_mode_side > 0:
        im = _resize_long_side(im, max_image_mode_side)

    fmt = normalize_output_format(output_format)
    buf = BytesIO()
    if fmt == "jpeg":
        im.save(buf, format="JPEG", quality=92, optimize=True)
    else:
        im.save(buf, format="PNG")
    out_w, out_h = im.size
    return buf.getvalue(), fmt, out_w, out_h


# ==================== 瞬态错误判定与结果 URL 下载 ====================


def is_transient_error_text(text: str) -> bool:
    """根据报错正文判断是否属于可重试的瞬态错误；显式超时关键词永不重试。"""
    lower = str(text or "").lower()
    if "timeout" in lower or "timed out" in lower:
        return False
    return any(marker in lower for marker in TRANSIENT_ERROR_MARKERS)


async def _download_result_url(
    url: str,
    *,
    allowed_host: str | None,
    api_ssl_verify: bool | ssl.SSLContext,
    timeout_seconds: int,
    api_key: str,
    transport: httpx.AsyncBaseTransport | None = None,
    dns_resolver: Callable[[str, int], Awaitable[list[str]]] | None = None,
) -> bytes:
    """下载 `data[0].url` 返回的图片：每跳重定向都做 SSRF 校验，上限 30 MB。"""
    current_url = str(url).strip()
    dl_timeout = min(60.0, max(5.0, float(timeout_seconds)))
    http_timeout = httpx.Timeout(
        connect=min(15.0, dl_timeout),
        read=dl_timeout,
        write=min(15.0, dl_timeout),
        pool=min(15.0, dl_timeout),
    )

    for _hop in range(MAX_RESULT_REDIRECTS + 1):
        await validate_download_url(
            current_url,
            allowed_host=allowed_host,
            dns_resolver=dns_resolver,
        )
        verify: bool | ssl.SSLContext = (
            api_ssl_verify if _same_host(current_url, allowed_host) else True
        )
        try:
            async with httpx.AsyncClient(
                **_client_kwargs(
                    timeout=http_timeout,
                    verify=verify,
                    transport=transport,
                    follow_redirects=False,
                )
            ) as client:
                async with client.stream("GET", current_url) as resp:
                    if resp.status_code in _REDIRECT_STATUSES:
                        location = resp.headers.get("location", "").strip()
                        if not location:
                            raise ImageApiError(
                                f"结果图片重定向缺少 Location 头 (HTTP {resp.status_code})",
                                user_message="😵 下载生成的图片失败，请稍后再试~",
                                retryable=False,
                            )
                        current_url = urljoin(current_url, location)
                        continue
                    if resp.status_code != 200:
                        raise ImageApiError(
                            f"下载结果图片失败: HTTP {resp.status_code}",
                            user_message="😵 下载生成的图片失败，请稍后再试~",
                            retryable=resp.status_code in TRANSIENT_HTTP_STATUSES,
                        )
                    return await _read_limited_bytes(
                        resp,
                        MAX_OUTPUT_DOWNLOAD_BYTES,
                        too_large_exc=lambda n: ImageApiError(
                            f"结果图片体积超限 ({n} > {MAX_OUTPUT_DOWNLOAD_BYTES} bytes)",
                            user_message="😵 生成的图片太大啦（超过 30 MB），无法发送~",
                            retryable=False,
                        ),
                    )
        except ImageApiError:
            raise
        except httpx.TimeoutException as exc:
            raise ImageApiError(
                f"下载结果图片超时: {redact_secret(exc, api_key)}",
                user_message="⏳ 下载生成的图片超时了，请稍后再试~",
                retryable=False,
                is_timeout=True,
            ) from exc
        except httpx.HTTPError as exc:
            ssl_fail = _is_ssl_error(exc)
            raise ImageApiError(
                f"下载结果图片网络错误: {redact_secret(exc, api_key)}",
                user_message="😵 下载生成的图片失败，请稍后再试~",
                retryable=not ssl_fail,
            ) from exc

    raise ImageApiError(
        f"结果图片重定向次数过多（>{MAX_RESULT_REDIRECTS}）",
        user_message="😵 下载生成的图片失败，请稍后再试~",
        retryable=False,
    )


# ==================== OpenAI 兼容 /v1/images/edits 调用 ====================


async def _single_edit_attempt(
    req: EditRequest,
    *,
    edits_url: str,
    allowed_host: str | None,
    verify: bool | ssl.SSLContext,
    http_timeout: httpx.Timeout,
    transport: httpx.AsyncBaseTransport | None = None,
    dns_resolver: Callable[[str, int], Awaitable[list[str]]] | None = None,
) -> tuple[bytes, str, int, int]:
    """执行单次 `/v1/images/edits` multipart 请求并解码/后处理返回图。"""
    headers = {"Authorization": f"Bearer {req.api_key}"}
    form_data: dict[str, str] = {
        "model": req.model,
        "prompt": req.prompt,
    }
    # 头像模式才按配置传 size；图片模式省略 size，让模型跟随原图宽高比
    if req.mode == MODE_AVATAR and req.image_size.strip():
        form_data["size"] = req.image_size.strip()
    if req.image_quality.strip():
        form_data["quality"] = req.image_quality.strip()

    files = [("image", ("input.png", req.image_png, "image/png"))]

    try:
        async with httpx.AsyncClient(
            **_client_kwargs(
                timeout=http_timeout,
                verify=verify,
                transport=transport,
                follow_redirects=False,
            )
        ) as client:
            resp = await client.post(
                edits_url,
                headers=headers,
                data=form_data,
                files=files,
            )
    except httpx.TimeoutException as exc:
        # 读超时（及各类超时）绝不重试，避免服务端已完成生成导致重复计费
        raise ImageApiError(
            f"生图接口超时 ({type(exc).__name__}): {redact_secret(exc, req.api_key)}",
            user_message="⏳ 生图超时了，请稍后再试一下~",
            retryable=False,
            is_timeout=True,
        ) from exc
    except httpx.HTTPError as exc:
        safe_err = redact_secret(exc, req.api_key)
        if _is_ssl_error(exc):
            raise ImageApiError(
                f"TLS 证书校验失败: {safe_err}",
                user_message="⚠️ 生图接口 TLS 证书校验失败，请联系管理员检查 ca_cert 配置~",
                retryable=False,
            ) from exc
        retryable = isinstance(
            exc, (httpx.RemoteProtocolError, httpx.ReadError, httpx.ConnectError)
        ) and ("timeout" not in safe_err.lower() and "timed out" not in safe_err.lower())
        raise ImageApiError(
            f"请求生图接口失败 ({type(exc).__name__}): {safe_err}",
            user_message="😵 连接生图服务失败了，请稍后再试~",
            retryable=retryable,
        ) from exc

    status = resp.status_code
    if status != 200:
        preview = redact_secret(resp.text[:500], req.api_key)
        if status in TRANSIENT_HTTP_STATUSES:
            raise ImageApiError(
                f"HTTP {status}: {preview}",
                user_message="😵 生图服务有点忙，请稍后再试试吧~",
                retryable=True,
            )
        if status in (401, 403):
            raise ImageApiError(
                f"HTTP {status} 鉴权失败: {preview}",
                user_message="⚠️ 生图接口鉴权失败，请联系管理员检查 API Key 配置~",
                retryable=False,
            )
        if 400 <= status < 500:
            raise ImageApiError(
                f"HTTP {status}: {preview}",
                user_message="😵 生图请求被接口拒绝了，换张图或稍后再试试吧~",
                retryable=False,
            )
        raise ImageApiError(
            f"HTTP {status}: {preview}",
            user_message="😵 生图服务暂时出了点问题，请稍后再试~",
            retryable=is_transient_error_text(preview),
        )

    try:
        raw = resp.json()
    except ValueError as exc:
        preview = redact_secret(resp.text[:500], req.api_key)
        raise ImageApiError(
            f"接口返回非 JSON 响应: {exc}; body={preview}",
            user_message="😵 生图服务返回格式异常，请稍后再试~",
            retryable=True,
        ) from exc

    if not isinstance(raw, dict):
        raise ImageApiError(
            f"接口返回 JSON 非对象类型: {type(raw).__name__}",
            user_message="😵 生图服务返回格式异常，请稍后再试~",
            retryable=True,
        )

    if raw.get("error") and not raw.get("data"):
        err_preview = redact_secret(str(raw["error"])[:500], req.api_key)
        raise ImageApiError(
            f"接口返回错误对象: {err_preview}",
            user_message="😵 生图失败了，请稍后再试~",
            retryable=is_transient_error_text(err_preview),
        )

    data_list = raw.get("data")
    if not isinstance(data_list, list) or not data_list or not isinstance(data_list[0], dict):
        preview = redact_secret(str(raw)[:400], req.api_key)
        raise ImageApiError(
            f"响应中缺少图片数据: {preview}",
            user_message="😵 没有收到生成的图片，请稍后再试~",
            retryable=True,
        )

    item = data_list[0]
    b64_val = item.get("b64_json")
    url_val = item.get("url")
    if isinstance(b64_val, str) and b64_val.strip():
        try:
            img_bytes = base64.b64decode("".join(b64_val.split()), validate=True)
        except (binascii.Error, ValueError) as exc:
            raise ImageApiError(
                f"b64_json 解码失败: {exc}",
                user_message="😵 生成的图片数据损坏了，请稍后再试~",
                retryable=True,
            ) from exc
    elif isinstance(url_val, str) and url_val.strip():
        img_bytes = await _download_result_url(
            url_val.strip(),
            allowed_host=allowed_host,
            api_ssl_verify=verify,
            timeout_seconds=req.timeout_seconds,
            api_key=req.api_key,
            transport=transport,
            dns_resolver=dns_resolver,
        )
    else:
        raise ImageApiError(
            "响应 data[0] 既无 b64_json 也无 url",
            user_message="😵 没有收到生成的图片，请稍后再试~",
            retryable=True,
        )

    if len(img_bytes) < MIN_VALID_IMAGE_BYTES:
        raise ImageApiError(
            f"返回图片过小 ({len(img_bytes)} < {MIN_VALID_IMAGE_BYTES} bytes)，疑似截断或空图",
            user_message="😵 生成的图片不完整，请稍后再试~",
            retryable=True,
        )

    return await asyncio.to_thread(
        postprocess_output_image,
        img_bytes,
        mode=req.mode,
        output_size=req.output_size,
        output_format=req.output_format,
        max_image_mode_side=req.max_image_mode_side,
    )


def validate_api_config(
    *,
    api_base_url: str,
    api_key: str,
    model: str,
    prompt: str,
    ca_cert: str = "",
) -> tuple[str, bool | ssl.SSLContext]:
    """前置校验 API 配置并返回 `(归一化 edits_url, ssl verify)`；失败抛 `ConfigError`。"""
    if not str(api_base_url or "").strip():
        raise ConfigError(
            "api_base_url 未配置",
            user_message="⚠️ 头像圣诞帽插件尚未配置接口地址，请联系管理员在后台填写~",
        )
    if not str(api_key or "").strip():
        raise ConfigError(
            "api_key 未配置",
            user_message="⚠️ 头像圣诞帽插件尚未配置 API Key，请联系管理员在后台填写~",
        )
    if not str(model or "").strip():
        raise ConfigError(
            "model 未配置",
            user_message="⚠️ 头像圣诞帽插件未配置模型名，请联系管理员检查配置~",
        )
    if not str(prompt or "").strip():
        raise ConfigError(
            "prompt 未配置",
            user_message="⚠️ 头像圣诞帽插件未配置提示词，请联系管理员检查配置~",
        )
    try:
        edits_url = normalize_edits_url(api_base_url)
    except ValueError as exc:
        raise ConfigError(
            f"api_base_url 无效: {exc}",
            user_message="⚠️ 头像圣诞帽插件的接口地址配置无效，请联系管理员检查~",
        ) from exc

    verify = build_ssl_verify(ca_cert)
    return edits_url, verify


async def run_edit_request(
    req: EditRequest,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
    sleep_fn: Callable[[float], Awaitable[Any]] | None = None,
    dns_resolver: Callable[[str, int], Awaitable[list[str]]] | None = None,
    on_retry: Callable[[int, int, str, float], Any] | None = None,
) -> EditResult:
    """执行 `EditRequest`，对瞬态错误做指数退避重试（超时绝不重试）。"""
    clean_req = EditRequest(
        image_png=req.image_png,
        api_base_url=str(req.api_base_url or "").strip(),
        api_key=str(req.api_key or "").strip(),
        model=str(req.model or "").strip(),
        prompt=str(req.prompt or "").strip(),
        mode=req.mode if req.mode in (MODE_AVATAR, MODE_IMAGE) else MODE_AVATAR,
        image_size=str(req.image_size or "").strip(),
        image_quality=str(req.image_quality or "").strip(),
        ca_cert=str(req.ca_cert or "").strip(),
        timeout_seconds=clamp_int(req.timeout_seconds, 180, 10, 600),
        max_retries=clamp_int(req.max_retries, 1, 0, 3),
        output_size=clamp_int(req.output_size, 640, 0, 2048),
        output_format=normalize_output_format(req.output_format),
        max_image_mode_side=max(0, int(req.max_image_mode_side)),
    )
    edits_url, verify = validate_api_config(
        api_base_url=clean_req.api_base_url,
        api_key=clean_req.api_key,
        model=clean_req.model,
        prompt=clean_req.prompt,
        ca_cert=clean_req.ca_cert,
    )
    allowed_host = urlparse(edits_url).hostname
    read_timeout = float(clean_req.timeout_seconds)
    http_timeout = httpx.Timeout(
        connect=min(15.0, read_timeout),
        read=read_timeout,
        write=min(30.0, read_timeout),
        pool=min(15.0, read_timeout),
    )

    total_attempts = 1 + clean_req.max_retries
    sleeper = sleep_fn or asyncio.sleep
    t0 = time.monotonic()
    last_exc: SantaHatError | None = None

    for attempt in range(1, total_attempts + 1):
        try:
            out_bytes, out_fmt, width, height = await _single_edit_attempt(
                clean_req,
                edits_url=edits_url,
                allowed_host=allowed_host,
                verify=verify,
                http_timeout=http_timeout,
                transport=transport,
                dns_resolver=dns_resolver,
            )
            return EditResult(
                image_bytes=out_bytes,
                output_format=out_fmt,
                width=width,
                height=height,
                attempts=attempt,
                elapsed=round(time.monotonic() - t0, 2),
            )
        except SantaHatError as exc:
            last_exc = exc
            if attempt < total_attempts and exc.retryable and not exc.is_timeout:
                wait = float(2**attempt)
                if on_retry is not None:
                    on_retry(attempt, total_attempts, str(exc), wait)
                await sleeper(wait)
                continue
            raise

    assert last_exc is not None
    raise last_exc


async def edit_image(
    image_png: bytes,
    *,
    api_base_url: str,
    api_key: str,
    model: str,
    prompt: str,
    mode: str = MODE_AVATAR,
    image_size: str = "1024x1024",
    image_quality: str = "medium",
    ca_cert: str = "",
    timeout_seconds: int = 180,
    max_retries: int = 1,
    output_size: int = 640,
    output_format: str = "png",
    max_image_mode_side: int = IMAGE_MODE_MAX_OUTPUT_SIDE,
    transport: httpx.AsyncBaseTransport | None = None,
    sleep_fn: Callable[[float], Awaitable[Any]] | None = None,
    dns_resolver: Callable[[str, int], Awaitable[list[str]]] | None = None,
    on_retry: Callable[[int, int, str, float], Any] | None = None,
) -> EditResult:
    """`run_edit_request` 的便捷关键字参数入口。"""
    req = EditRequest(
        image_png=image_png,
        api_base_url=api_base_url,
        api_key=api_key,
        model=model,
        prompt=prompt,
        mode=mode,
        image_size=image_size,
        image_quality=image_quality,
        ca_cert=ca_cert,
        timeout_seconds=timeout_seconds,
        max_retries=max_retries,
        output_size=output_size,
        output_format=output_format,
        max_image_mode_side=max_image_mode_side,
    )
    return await run_edit_request(
        req,
        transport=transport,
        sleep_fn=sleep_fn,
        dns_resolver=dns_resolver,
        on_retry=on_retry,
    )
