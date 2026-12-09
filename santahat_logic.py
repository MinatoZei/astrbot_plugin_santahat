"""头像圣诞帽插件的纯逻辑与持久化模块。

本模块仅使用 Python 标准库，零 AstrBot / httpx / Pillow 依赖，可直接单独 import
做单元测试。未来若要扩展更多节日/配饰改图指令，可在 `EditPreset` 之上增加预设列表，
复用同一套触发解析、限额存储、并发门控和脱敏工具。
"""

from __future__ import annotations

import asyncio
import json
import math
import os
import re
import tempfile
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlparse, urlunparse

# 中国无夏令时，固定 UTC+8 即北京时间；不依赖容器 TZ 与 tzdata
BEIJING = timezone(timedelta(hours=8))

PLUGIN_NAME = "astrbot_plugin_santahat"
MODE_AVATAR = "avatar"
MODE_IMAGE = "image"
DEFAULT_PRESET_ID = "santahat"

# 与 _conf_schema.json 逐项一致的默认值
DEFAULT_API_BASE_URL = ""
DEFAULT_MODEL = "gpt-image-2.6"
DEFAULT_IMAGE_SIZE = "1024x1024"
DEFAULT_IMAGE_QUALITY = "medium"
DEFAULT_OUTPUT_SIZE = 640
DEFAULT_OUTPUT_FORMAT = "png"
DEFAULT_TRIGGER_WORDS = "圣诞帽,加圣诞帽,戴圣诞帽,带圣诞帽"
DEFAULT_ALLOW_BARE_SELF_TRIGGER = True
DEFAULT_TIMEOUT_SECONDS = 180
DEFAULT_MAX_RETRIES = 1
DEFAULT_COOLDOWN_SECONDS = 30
DEFAULT_DAILY_LIMIT = 10
DEFAULT_MAX_CONCURRENCY = 2
DEFAULT_REACTION_EMOJI_ENABLED = True
DEFAULT_REACTION_EMOJI_ID = "124"
DEFAULT_REACTION_EMOJI_TYPE = ""
DEFAULT_SEND_WAITING_TIP = False
DEFAULT_AT_TEXT = True
DEFAULT_RETENTION_DAYS = 7

DEFAULT_PROMPT = (
    "Strict, seamless image edit of the input image (avatar, photo, anime, chibi, "
    "illustration, 3D render, pixel art, sketch, monochrome, animal/pet, meme, "
    "object, text, logo, or scenery). Preserve the original aspect ratio, subject "
    "identity, face, eyes, expression, pose, body, clothing, colors, background, "
    "lighting, and exact art style, making ONLY the targeted changes needed to fit "
    "a classic festive red-and-white Santa hat (rich red cap, soft fluffy white fur "
    "trim, round white pom-pom) naturally onto the image. Render the hat in the "
    "EXACT SAME art style, medium, line weight, shading, surface texture (no added "
    "grain on clean art), pixel grid, blur, color temperature, and directional "
    "lighting, with a soft natural shadow under the brim; keep it recognizably "
    "red-and-white even on monochrome or stylized art, harmonized with scene "
    "lighting. Handle special and unexpected cases gracefully: "
    "(1) Existing headwear and accessories: if the subject already wears a removable "
    "hat or headwear (cap, beanie, beret, bucket/sun/wizard/chef hat, raised hood, "
    "bulky headpiece, or an existing Santa hat), CLEANLY REPLACE it with a single "
    "fitting Santa hat -- NEVER stack hat on hat -- and seamlessly reconstruct any "
    "newly revealed hair, ears, or background where the old headwear was larger; "
    "however, if a full helmet, mask, or armor head IS the character's head or "
    "identity (e.g., astronaut, knight, mecha, mascot), keep it intact and fit the "
    "Santa hat neatly on top. Keep glasses, earrings, and small clips untouched; "
    "integrate headphones, headbands, bows, crowns, halos, or forehead goggles "
    "cleanly without clipping (e.g., halo floating above the hat, headphones around "
    "the ears, or replace only a directly clashing top ornament). "
    "(2) Ears, horns, and hair features: NEVER erase, duplicate, or awkwardly "
    "squash animal/character ears (cat, fox, dog, bunny, elf), horns, antlers, "
    "antennae, hair buns, twin-tails, or ahoge -- let upright ears, horns, or "
    "antennae emerge cleanly in front of, beside, or through tidy openings in the "
    "hat, let bangs and floppy ears drape naturally below the brim, or tilt/perch "
    "the hat playfully between them or on one ear/side when tall or wide features "
    "occupy the crown. "
    "(3) Pose, occlusion, and tight framing: match the exact 3D head tilt, "
    "perspective, and orientation (profile, back view, lying down, upside-down), "
    "and respect foreground occlusion (hands or objects in front of the head stay "
    "in front). If the top of the head is close to or cut off by the top border, "
    "rest the brim snugly along the upper forehead with the red cap folding and "
    "drooping naturally sideways into frame (or subtly zoom out / minimally extend "
    "the top background just enough without distorting the face). "
    "(4) Multiple subjects: for 2-4 prominent foreground people, characters, or "
    "pets, give each a proportionally sized Santa hat; in crowds, edit only the "
    "primary focal subject(s) and leave distant background figures untouched. "
    "(5) No-head images: if there is no head or character (object, vehicle, food, "
    "text, symbol, logo, headless shot, or scenery), NEVER invent a face or head "
    "-- perch a cute, style-matched Santa hat slightly tilted on the most natural "
    "top corner, edge, or primary focal landmark. "
    "Keep eyes and facial features unobstructed, leave everything outside the "
    "edited area unchanged, and add ZERO extra text, watermarks, borders, "
    "snowflakes, beards, scarves, stickers, or decorations."
)

# 合法 QQ 号：5~15 位纯数字（严格 ASCII 数字，避免全角数字/上标数字通过 isdigit）
_QQ_RE = re.compile(r"^[0-9]{5,15}$")
# 合法消息 ID：可选正负号的纯 ASCII 整数
_INT_STR_RE = re.compile(r"^[+-]?[0-9]+$")
# 零宽与方向控制字符（QQ 粘贴或 @ 附近常见）
_ZERO_WIDTH_RE = re.compile(r"[\u200b-\u200f\u202a-\u202e\u2060\ufeff]")
# 触发词分隔符：中英文逗号与换行
_TRIGGER_SPLIT_RE = re.compile(r"[,，\r\n]+")
# 群号黑名单分隔符：中英文逗号、分号与空白
_BLACKLIST_SPLIT_RE = re.compile(r"[,，;；\s]+")
# 日志/报错脱敏：Authorization / Bearer 凭证模式
_AUTH_HEADER_RE = re.compile(
    r"(?i)(authorization\s*[:=]\s*(?:bearer\s+)?)([^\s'\",;\]\}]+)"
)
_BEARER_TOKEN_RE = re.compile(r"(?i)(bearer\s+)([^\s'\",;\]\}]+)")

_SLASH_PREFIXES = ("/", "／")


# ==================== 数据模型 ====================


@dataclass(frozen=True)
class EditPreset:
    """单个改图指令预设（预留扩展点：未来可配置多套节日/配饰预设）。"""

    preset_id: str
    trigger_words: tuple[str, ...]
    prompt: str
    avatar_reply_template: str = "🎅 已给 {mention} 戴上圣诞帽啦~"
    image_reply_text: str = "🎅 戴好啦~"
    avatar_waiting_template: str = "🎅 正在给 {mention} 戴圣诞帽，请稍等一下~"
    image_waiting_text: str = "🎅 正在给图片戴圣诞帽，请稍等一下~"


@dataclass(frozen=True)
class TriggerMatch:
    """触发解析结果。"""

    mode: str  # MODE_IMAGE | MODE_AVATAR
    target_qq: str | None = None
    target_name: str = ""
    image_refs: tuple[str, ...] = ()
    image_source: str = ""  # "message" | "reply" | ""
    matched_word: str = ""
    preset_id: str = DEFAULT_PRESET_ID


@dataclass(frozen=True)
class RuntimeConfig:
    """从插件原始配置归一化后的只读快照，避免各处重复读取和夹紧。"""

    enable: bool
    api_base_url: str
    api_key: str
    model: str
    ca_cert: str
    image_size: str
    image_quality: str
    output_size: int
    output_format: str
    prompt: str
    trigger_words: tuple[str, ...]
    allow_bare_self_trigger: bool
    timeout_seconds: int
    max_retries: int
    cooldown_seconds: int
    daily_limit: int
    max_concurrency: int
    reaction_emoji_enabled: bool
    reaction_emoji_id: str
    reaction_emoji_type: str | None
    send_waiting_tip: bool
    at_text: bool
    group_blacklist: frozenset[str]

    def default_preset(self) -> EditPreset:
        """构造当前默认的圣诞帽改图预设。"""
        return EditPreset(
            preset_id=DEFAULT_PRESET_ID,
            trigger_words=self.trigger_words,
            prompt=self.prompt,
        )


# ==================== 基础工具 ====================


def beijing_today(now: datetime | None = None) -> str:
    """北京时间的自然日（YYYY-MM-DD）。now 须带时区信息，供测试注入。"""
    current = now if now is not None else datetime.now(BEIJING)
    if current.tzinfo is None:
        current = current.replace(tzinfo=BEIJING)
    return current.astimezone(BEIJING).date().isoformat()


def clamp_int(value: Any, default: int, lo: int, hi: int | None = None) -> int:
    """把配置值转为整数并夹在 [lo, hi]；bool、NaN、inf 或非法值回落 default。"""
    if isinstance(value, bool) or value is None:
        v = default
    elif isinstance(value, float) and not math.isfinite(value):
        v = default
    else:
        try:
            v = int(value)
        except (TypeError, ValueError, OverflowError):
            v = default
    v = max(lo, v)
    return v if hi is None else min(hi, v)


def parse_bool(value: Any, default: bool) -> bool:
    """安全解析布尔配置；兼容字符串 true/false/1/0/yes/no/on/off。"""
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    if isinstance(value, str):
        s = value.strip().lower()
        if s in ("true", "1", "yes", "on"):
            return True
        if s in ("false", "0", "no", "off"):
            return False
        return default
    return bool(value)


def parse_positive_int_str(value: Any) -> str | None:
    """解析正整数为规范十进制字符串；空值、bool、非整数或 <=0 返回 None。"""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return str(value) if value > 0 else None
    if isinstance(value, str):
        s = value.strip()
        if not s or not _INT_STR_RE.fullmatch(s):
            return None
        n = int(s)
        return str(n) if n > 0 else None
    return None


def clean_text(text: Any) -> str:
    """移除零宽字符、把不间断空格 \\xa0 转为普通空格，并去掉首尾空白。"""
    if text is None:
        return ""
    s = _ZERO_WIDTH_RE.sub("", str(text))
    return s.replace("\u00a0", " ").strip()


def is_valid_qq(uid: Any) -> bool:
    """校验是否为 5~15 位纯 ASCII 数字 QQ 号。"""
    if uid is None or isinstance(uid, bool):
        return False
    return bool(_QQ_RE.fullmatch(str(uid).strip()))


def avatar_urls(uid: Any) -> list[str]:
    """返回 QQ 头像候选 URL（优先 HTTPS，失败时可回落 HTTP）；非法 QQ 返回空列表。"""
    if not is_valid_qq(uid):
        return []
    qq = str(uid).strip()
    return [
        f"https://q1.qlogo.cn/g?b=qq&nk={qq}&s=640",
        f"http://q1.qlogo.cn/g?b=qq&nk={qq}&s=640",
    ]


def avatar_url(uid: Any) -> str | None:
    """返回 QQ 头像主 URL（HTTPS 640px）；非法 QQ 返回 None。"""
    urls = avatar_urls(uid)
    return urls[0] if urls else None


def normalize_edits_url(api_base_url: Any) -> str:
    """将用户配置的 Base URL 归一化为 OpenAI 兼容的 `/v1/images/edits` 地址。

    支持：
    - `http://host:port` → `http://host:port/v1/images/edits`
    - `http://host:port/v1` → `http://host:port/v1/images/edits`
    - `http://host:port/proxy/v1/` → `http://host:port/proxy/v1/images/edits`
    - `http://host:port/v1/images/edits` → 原样（去掉末尾 `/`）
    - `http://host:port/custom/images/edits` → 原样（去掉末尾 `/`）
    """
    raw = str(api_base_url or "").strip()
    if not raw:
        raise ValueError("api_base_url 不能为空")
    parsed = urlparse(raw)
    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https"):
        raise ValueError(f"api_base_url 协议不受支持（仅允许 http/https）: {parsed.scheme!r}")
    if not parsed.netloc or not parsed.hostname:
        raise ValueError("api_base_url 缺少有效主机名")

    path = parsed.path.rstrip("/")
    lower_path = path.lower()
    if lower_path.endswith("/v1/images/edits") or lower_path.endswith("/images/edits"):
        final_path = path
    elif lower_path.endswith("/v1"):
        final_path = f"{path}/images/edits"
    else:
        final_path = f"{path}/v1/images/edits"

    return urlunparse((scheme, parsed.netloc, final_path, "", "", ""))


def normalize_output_format(fmt: Any) -> str:
    """归一化输出图片格式：仅支持 `png` 与 `jpeg`（`jpg` 视为 `jpeg`），其余回落 `png`。"""
    s = str(fmt or "").strip().lower()
    if s in ("jpeg", "jpg"):
        return "jpeg"
    return "png"


def parse_trigger_words(raw: Any) -> tuple[str, ...]:
    """解析触发词配置（逗号/中文逗号分隔，去零宽字符与重复，保留顺序）。"""
    if raw is None:
        raw = DEFAULT_TRIGGER_WORDS
    items: list[str] = []
    seen: set[str] = set()
    for part in _TRIGGER_SPLIT_RE.split(str(raw)):
        word = clean_text(part)
        if not word:
            continue
        key = word.casefold()
        if key not in seen:
            seen.add(key)
            items.append(word)
    return tuple(items)


def parse_group_blacklist(raw: Any) -> frozenset[str]:
    """解析群号黑名单（逗号、中文逗号、分号或空白分隔）。"""
    if not raw:
        return frozenset()
    return frozenset(p for p in _BLACKLIST_SPLIT_RE.split(str(raw).strip()) if p)


def redact_secret(text: Any, secret: str | None = None) -> str:
    """对日志/异常文本脱敏，绝不泄露 api_key 或 Authorization/Bearer 凭证。"""
    out = str(text if text is not None else "")
    if not out:
        return ""
    out = _AUTH_HEADER_RE.sub(r"\1***", out)
    out = _BEARER_TOKEN_RE.sub(r"\1***", out)
    if secret:
        raw_secret = str(secret)
        candidates = []
        for candidate in (raw_secret, raw_secret.strip()):
            if len(candidate) >= 3 and candidate not in candidates:
                candidates.append(candidate)
            if len(candidate) >= 4:
                encoded = quote(candidate, safe="")
                if encoded != candidate and encoded not in candidates:
                    candidates.append(encoded)
        for candidate in sorted(candidates, key=len, reverse=True):
            out = out.replace(candidate, "***")
    return out


def format_mention(name: str, at_text: bool) -> str:
    """渲染纯文字名字或假 @（绝不构造真 At 消息段）。"""
    clean_name = str(name or "").strip()
    return f"@{clean_name}" if at_text else clean_name


def extract_reaction_message_id(
    raw_message: Any, fallback_message_id: Any = None
) -> int | None:
    """提取用于 OneBot `set_msg_emoji_like` 的非零整数 message_id。

    兼容 NapCat 可能产生的正/负整型 message_id；拒绝 bool、float、0 与非数字 ID。
    """
    candidates: list[Any] = []
    if isinstance(raw_message, Mapping):
        candidates.append(raw_message.get("message_id"))
    elif raw_message is not None and hasattr(raw_message, "message_id"):
        candidates.append(getattr(raw_message, "message_id", None))
    candidates.append(fallback_message_id)

    for value in candidates:
        if value is None or isinstance(value, (bool, float)):
            continue
        if isinstance(value, int):
            if value != 0:
                return value
            continue
        if isinstance(value, str):
            s = value.strip()
            if s and _INT_STR_RE.fullmatch(s):
                mid = int(s)
                if mid != 0:
                    return mid
    return None


def dedupe_image_refs(*refs: Any) -> tuple[str, ...]:
    """整理单张图片的候选引用（如 url, file），去空去重并保持顺序。"""
    out: list[str] = []
    seen: set[str] = set()
    for ref in refs:
        if ref is None:
            continue
        s = str(ref).strip()
        if s and s not in seen:
            seen.add(s)
            out.append(s)
    return tuple(out)


def extract_onebot_image_refs(msg_payload: Any) -> list[tuple[str, ...]]:
    """从 OneBot `get_msg` 返回体中提取 `image` 消息段的候选引用列表。

    同时兼容直接返回 `{"message": [...]}` 与包裹在 `{"data": {"message": [...]}}` 两种形态。
    """
    if not isinstance(msg_payload, Mapping):
        return []
    inner = msg_payload.get("data") if isinstance(msg_payload.get("data"), Mapping) else msg_payload
    segments = inner.get("message")
    if not isinstance(segments, list):
        return []
    found: list[tuple[str, ...]] = []
    for seg in segments:
        if not isinstance(seg, Mapping) or seg.get("type") != "image":
            continue
        data = seg.get("data")
        if not isinstance(data, Mapping):
            continue
        refs = dedupe_image_refs(data.get("url"), data.get("file"))
        found.append(refs if refs else ("",))
    return found


def load_runtime_config(raw: Mapping[str, Any] | None) -> RuntimeConfig:
    """将原始配置 dict / AstrBotConfig 归一化为 `RuntimeConfig`。"""
    cfg = raw if isinstance(raw, Mapping) else {}
    raw_prompt = cfg.get("prompt")
    prompt = str(raw_prompt).strip() if raw_prompt is not None else DEFAULT_PROMPT
    if not prompt:
        prompt = DEFAULT_PROMPT

    raw_base = cfg.get("api_base_url")
    api_base_url = (
        str(raw_base).strip()
        if raw_base is not None and str(raw_base).strip()
        else DEFAULT_API_BASE_URL
    )
    raw_model = cfg.get("model")
    model = (
        str(raw_model).strip()
        if raw_model is not None and str(raw_model).strip()
        else DEFAULT_MODEL
    )
    raw_emoji_id = cfg.get("reaction_emoji_id", DEFAULT_REACTION_EMOJI_ID)
    emoji_id = "" if raw_emoji_id is None else str(raw_emoji_id).strip()

    return RuntimeConfig(
        enable=parse_bool(cfg.get("enable", True), True),
        api_base_url=api_base_url,
        api_key=str(cfg.get("api_key") or "").strip(),
        model=model,
        ca_cert=str(cfg.get("ca_cert") or "").strip(),
        image_size=str(cfg.get("image_size", DEFAULT_IMAGE_SIZE) or "").strip(),
        image_quality=str(cfg.get("image_quality", DEFAULT_IMAGE_QUALITY) or "").strip(),
        output_size=clamp_int(cfg.get("output_size", DEFAULT_OUTPUT_SIZE), DEFAULT_OUTPUT_SIZE, 0, 2048),
        output_format=normalize_output_format(cfg.get("output_format", DEFAULT_OUTPUT_FORMAT)),
        prompt=prompt,
        trigger_words=parse_trigger_words(cfg.get("trigger_words", DEFAULT_TRIGGER_WORDS)),
        allow_bare_self_trigger=parse_bool(
            cfg.get("allow_bare_self_trigger", DEFAULT_ALLOW_BARE_SELF_TRIGGER),
            DEFAULT_ALLOW_BARE_SELF_TRIGGER,
        ),
        timeout_seconds=clamp_int(
            cfg.get("timeout_seconds", DEFAULT_TIMEOUT_SECONDS), DEFAULT_TIMEOUT_SECONDS, 10, 600
        ),
        max_retries=clamp_int(
            cfg.get("max_retries", DEFAULT_MAX_RETRIES), DEFAULT_MAX_RETRIES, 0, 3
        ),
        cooldown_seconds=clamp_int(
            cfg.get("cooldown_seconds", DEFAULT_COOLDOWN_SECONDS), DEFAULT_COOLDOWN_SECONDS, 0, 86400
        ),
        daily_limit=clamp_int(
            cfg.get("daily_limit", DEFAULT_DAILY_LIMIT), DEFAULT_DAILY_LIMIT, 0, 1000
        ),
        max_concurrency=clamp_int(
            cfg.get("max_concurrency", DEFAULT_MAX_CONCURRENCY), DEFAULT_MAX_CONCURRENCY, 1, 10
        ),
        reaction_emoji_enabled=parse_bool(
            cfg.get("reaction_emoji_enabled", DEFAULT_REACTION_EMOJI_ENABLED),
            DEFAULT_REACTION_EMOJI_ENABLED,
        ),
        reaction_emoji_id=emoji_id,
        reaction_emoji_type=parse_positive_int_str(
            cfg.get("reaction_emoji_type", DEFAULT_REACTION_EMOJI_TYPE)
        ),
        send_waiting_tip=parse_bool(
            cfg.get("send_waiting_tip", DEFAULT_SEND_WAITING_TIP),
            DEFAULT_SEND_WAITING_TIP,
        ),
        at_text=parse_bool(cfg.get("at_text", DEFAULT_AT_TEXT), DEFAULT_AT_TEXT),
        group_blacklist=parse_group_blacklist(cfg.get("group_blacklist", "")),
    )


# ==================== 触发与目标解析 ====================


def match_trigger_text(
    text_chunks: Iterable[str],
    trigger_words: Iterable[str],
    *,
    wake_prefixes: Iterable[str] = (),
    consumed_wake_prefix: str = "",
) -> tuple[str | None, bool, bool]:
    """精确匹配触发词，返回 `(命中的触发词或 None, 是否带斜杠前缀, 是否带唤醒前缀)`。

    规则：
    - 清理每段文本中的零宽字符与 `\\xa0`，非空段用单个空格连接（防止被 `@`/图片隔开的碎字误拼）。
    - 支持剥掉**至多一个**前导 `/` 或全角 `／`。
    - 先尝试直接精确匹配（避免 `wake_prefix` 恰好是触发词前缀时误剥）；
      不中时再按长度降序尝试剥掉一个非空 `wake_prefix`（及其后可选的单个 `/` / `／`）。
    - 严格整句精确匹配（忽略大小写），拒绝任何多余闲聊文字或提示词注入。
    """
    cleaned_chunks = [c for c in (clean_text(t) for t in text_chunks) if c]
    combined = " ".join(cleaned_chunks)
    if not combined:
        return None, False, False

    trig_map: dict[str, str] = {}
    for w in trigger_words:
        cw = clean_text(w)
        if cw:
            trig_map.setdefault(cw.casefold(), cw)
    if not trig_map:
        return None, False, False

    cwp = clean_text(consumed_wake_prefix)
    has_slash = cwp in _SLASH_PREFIXES
    has_wake = bool(cwp)

    # 1) 显式 / 或 ／ 开头：只剥一个斜杠
    if combined.startswith(_SLASH_PREFIXES):
        body = combined[1:].strip()
        hit = trig_map.get(body.casefold())
        return (hit, True, True) if hit is not None else (None, True, True)

    # 2) 直接精确匹配
    hit = trig_map.get(combined.casefold())
    if hit is not None:
        return hit, has_slash, has_wake

    # 3) 剥掉单个非空 wake_prefix（最长优先，兼容 AstrBot 不修改 Plain.text 的行为）
    prefix_set: set[str] = set()
    for wp in wake_prefixes:
        c = clean_text(wp)
        if c:
            prefix_set.add(c)
    if cwp:
        prefix_set.add(cwp)

    for wp in sorted(prefix_set, key=len, reverse=True):
        if not combined.startswith(wp):
            continue
        rest = combined[len(wp) :].strip()
        slash_after = has_slash or (wp in _SLASH_PREFIXES)
        if rest.startswith(_SLASH_PREFIXES):
            slash_after = True
            rest = rest[1:].strip()
        hit = trig_map.get(rest.casefold())
        if hit is not None:
            return hit, slash_after, True

    return None, False, False


def _normalize_image_entry(entry: Any) -> tuple[str, ...]:
    """把单张图片描述统一成候选引用元组；无有效引用时返回 `("",)` 占位。"""
    if isinstance(entry, str):
        refs = dedupe_image_refs(entry)
    elif isinstance(entry, (tuple, list)):
        refs = dedupe_image_refs(*entry)
    else:
        refs = ()
    return refs if refs else ("",)


def parse_trigger(
    segments: Iterable[tuple[Any, ...]],
    *,
    trigger_words: Iterable[str],
    bot_id: Any,
    sender_id: Any,
    is_private: bool = False,
    is_waked: bool = False,
    raw_message_str: str = "",
    wake_prefixes: Iterable[str] = (),
    consumed_wake_prefix: str = "",
    allow_bare_self_trigger: bool = DEFAULT_ALLOW_BARE_SELF_TRIGGER,
    preset_id: str = DEFAULT_PRESET_ID,
) -> TriggerMatch | None:
    """解析消息段列表，返回 `TriggerMatch` 或 `None`。

    `segments` 支持的消息段元组：
    - `("at", qq, name)` 或 `("at", qq)`
    - `("text", text)`
    - `("image", url, file)` 或 `("image", ref)`（允许空串占位表示存在图片段但地址缺失）
    - `("reply", reply_id, reply_images)`（`reply_images` 为图片引用元组列表）
    - `("other", type_name)`（如语音/视频/文件/表情等无关段 → 立即返回 `None`）

    优先级（前提：文本严格精确等于某个触发词，且不含 `other` 段）：
    1. 当前消息自带 `Image` 段 → 图片模式（编辑第一张附带图片）
    2. `Reply` 消息链含 `Image` 段 → 图片模式（编辑第一张引用图片，优先于手机 QQ 自动带的 At）
    3. 含非 bot、非 `"all"` 的纯数字 `At` 段 → 头像模式（第一个被 @ 的人）
    4. 仅有 `@bot` 的 `At` 段 → 带 `/` 给发送者自己，不带 `/` 给机器人自己
    5. 仅有 `@all`（或 `@bot @all` / 非法 At）→ 忽略不触发
    6. 无图、无 `At` → 私聊 / 明确唤醒（`/` 或 `wake_prefix`） / `allow_bare_self_trigger=True` → 给发送者自己戴
    """
    bot_qq = str(bot_id or "").strip()
    sender_qq = str(sender_id or "").strip()

    text_chunks: list[str] = []
    msg_images: list[tuple[str, ...]] = []
    reply_images: list[tuple[str, ...]] = []
    other_ats: list[tuple[str, str]] = []
    has_at_bot = False
    bot_at_name = ""
    has_at_all = False
    has_invalid_at = False

    for seg in segments:
        if not seg:
            continue
        kind = seg[0]
        if kind == "other":
            return None
        if kind == "text":
            if len(seg) >= 2 and seg[1] is not None:
                text_chunks.append(str(seg[1]))
        elif kind == "image":
            refs = dedupe_image_refs(*seg[1:])
            msg_images.append(refs if refs else ("",))
        elif kind == "reply":
            if len(seg) >= 3 and seg[2]:
                for item in seg[2]:
                    reply_images.append(_normalize_image_entry(item))
        elif kind == "at":
            qq = str(seg[1] if len(seg) >= 2 and seg[1] is not None else "").strip()
            name = str(seg[2] if len(seg) >= 3 and seg[2] is not None else "").strip()
            if qq.lower() == "all":
                has_at_all = True
            elif bot_qq and qq == bot_qq:
                has_at_bot = True
                if name and not bot_at_name:
                    bot_at_name = name
            elif is_valid_qq(qq):
                other_ats.append((qq, name))
            else:
                has_invalid_at = True
        else:
            return None

    has_any_at = bool(other_ats or has_at_bot or has_at_all or has_invalid_at)
    if not text_chunks and not has_any_at and raw_message_str:
        text_chunks.append(str(raw_message_str))

    matched_word, has_slash, has_wake = match_trigger_text(
        text_chunks,
        trigger_words,
        wake_prefixes=wake_prefixes,
        consumed_wake_prefix=consumed_wake_prefix,
    )
    if matched_word is None:
        return None

    # 1. 当前消息带图 → 图片模式
    if msg_images:
        return TriggerMatch(
            mode=MODE_IMAGE,
            image_refs=msg_images[0],
            image_source="message",
            matched_word=matched_word,
            preset_id=preset_id,
        )

    # 2. 引用消息带图 → 图片模式（优先于回复自带的 At）
    if reply_images:
        return TriggerMatch(
            mode=MODE_IMAGE,
            image_refs=reply_images[0],
            image_source="reply",
            matched_word=matched_word,
            preset_id=preset_id,
        )

    # 3. 非 bot、非 all 的纯数字 At → 头像模式
    if other_ats:
        target_qq, target_name = other_ats[0]
        return TriggerMatch(
            mode=MODE_AVATAR,
            target_qq=target_qq,
            target_name=target_name,
            matched_word=matched_word,
            preset_id=preset_id,
        )

    # 4. 仅有 @bot（且不含 @all / 非法 At）
    if has_at_bot and not has_at_all and not has_invalid_at:
        if has_slash:
            if not is_valid_qq(sender_qq):
                return None
            return TriggerMatch(
                mode=MODE_AVATAR,
                target_qq=sender_qq,
                target_name="",
                matched_word=matched_word,
                preset_id=preset_id,
            )
        if not is_valid_qq(bot_qq):
            return None
        return TriggerMatch(
            mode=MODE_AVATAR,
            target_qq=bot_qq,
            target_name=bot_at_name,
            matched_word=matched_word,
            preset_id=preset_id,
        )

    # 5. 仅有 @all 或非法 At → 忽略不触发
    if has_at_all or has_invalid_at:
        return None

    # 6. 无图、无 At → 私聊 / 明确唤醒 / 允许裸发自戴 → 发送者自己
    if is_private or is_waked or has_slash or has_wake or allow_bare_self_trigger:
        if not is_valid_qq(sender_qq):
            return None
        return TriggerMatch(
            mode=MODE_AVATAR,
            target_qq=sender_qq,
            target_name="",
            matched_word=matched_word,
            preset_id=preset_id,
        )

    return None


# ==================== 冷却、每日限额与原子存储 ====================


def empty_usage() -> dict[str, dict]:
    return {"daily": {}, "last_ts": {}}


def normalize_usage(raw: Any) -> dict[str, dict]:
    """把磁盘读出的任意 JSON 整理为合法结构；坏字段静默丢弃，绝不抛异常。"""
    data = empty_usage()
    if not isinstance(raw, dict):
        return data

    daily = raw.get("daily")
    if isinstance(daily, dict):
        for day_key, counts in daily.items():
            if not isinstance(day_key, str) or not isinstance(counts, dict):
                continue
            try:
                date.fromisoformat(day_key)
            except ValueError:
                continue
            clean_counts = {
                str(uid): cnt
                for uid, cnt in counts.items()
                if str(uid)
                and isinstance(cnt, int)
                and not isinstance(cnt, bool)
                and cnt > 0
            }
            if clean_counts:
                data["daily"][day_key] = clean_counts

    last_ts = raw.get("last_ts")
    if isinstance(last_ts, dict):
        for uid, ts in last_ts.items():
            uid_s = str(uid)
            if (
                uid_s
                and isinstance(ts, (int, float))
                and not isinstance(ts, bool)
                and math.isfinite(ts)
                and ts >= 0
            ):
                data["last_ts"][uid_s] = float(ts)

    return data


def prune_usage(
    data: dict[str, dict],
    today: str,
    retention_days: int = DEFAULT_RETENTION_DAYS,
    now_ts: float | None = None,
) -> None:
    """原地清理超过 `retention_days` 天前的旧日期记录与过期时间戳。"""
    keep_days = max(1, int(retention_days))
    try:
        today_date = date.fromisoformat(today)
    except ValueError:
        return
    cutoff = today_date - timedelta(days=keep_days)

    daily = data.setdefault("daily", {})
    stale_days = []
    for day_key in daily:
        try:
            d = date.fromisoformat(day_key)
        except ValueError:
            stale_days.append(day_key)
            continue
        if d < cutoff:
            stale_days.append(day_key)
    for day_key in stale_days:
        daily.pop(day_key, None)

    if now_ts is not None and math.isfinite(now_ts):
        max_age = max(keep_days, 1) * 86400.0
        last_ts = data.setdefault("last_ts", {})
        stale_uids = [
            uid
            for uid, ts in last_ts.items()
            if (now_ts - ts) > max_age
        ]
        for uid in stale_uids:
            last_ts.pop(uid, None)


def daily_used(data: Mapping[str, Any], uid: str, today: str) -> int:
    """查询用户在北京自然日 `today` 已成功生成的次数。"""
    daily = data.get("daily")
    if not isinstance(daily, Mapping):
        return 0
    counts = daily.get(today)
    if not isinstance(counts, Mapping):
        return 0
    val = counts.get(str(uid), 0)
    return val if isinstance(val, int) and not isinstance(val, bool) and val > 0 else 0


def check_limit(
    data: Mapping[str, Any],
    uid: str,
    today: str,
    now_ts: float,
    cooldown_seconds: int,
    daily_limit: int,
) -> tuple[str | None, int]:
    """检查每日限额与冷却；通过返回 `(None, 0)`，否则返回 `(原因, 数值)`。

    - 优先判每日限额：`("daily_limit", daily_limit)`
    - 其次判冷却：`("cooldown", 剩余向上取整秒数)`；若系统时钟回拨（`elapsed < 0`）不永久锁死用户。
    """
    uid_s = str(uid)
    if daily_limit > 0 and daily_used(data, uid_s, today) >= daily_limit:
        return "daily_limit", daily_limit

    if cooldown_seconds > 0:
        last_map = data.get("last_ts")
        if isinstance(last_map, Mapping):
            last = last_map.get(uid_s)
            if isinstance(last, (int, float)) and not isinstance(last, bool) and math.isfinite(last):
                elapsed = now_ts - float(last)
                if 0.0 <= elapsed < cooldown_seconds:
                    remaining = math.ceil(cooldown_seconds - elapsed)
                    if remaining > 0:
                        return "cooldown", remaining

    return None, 0


def record_success(
    data: dict[str, dict],
    uid: str,
    today: str,
    now_ts: float,
    retention_days: int = DEFAULT_RETENTION_DAYS,
) -> int:
    """仅在成功生成后调用：写入冷却时间戳、累加当日成功次数并清理旧日期记录。"""
    uid_s = str(uid)
    daily = data.setdefault("daily", {})
    counts = daily.setdefault(today, {})
    counts[uid_s] = counts.get(uid_s, 0) + 1
    data.setdefault("last_ts", {})[uid_s] = float(now_ts)
    prune_usage(data, today, retention_days=retention_days, now_ts=now_ts)
    return counts[uid_s]


class UsageStore:
    """`usage.json` 原子持久化存储（参考 `laopo_logic.GroupStore`）。

    - 文件不存在：返回空结构。
    - JSON/编码损坏：记录警告并将坏文件改名为 `usage.json.bad` 留底，按空结构继续。
    - 权限/磁盘 IO 错误：照常抛出，避免用空数据覆盖好文件。
    - 写入：同目录临时文件 + `fsync` + `os.replace` 原子替换。
    """

    def __init__(
        self,
        data_dir: str | os.PathLike[str],
        warn: Callable[[str], object] | None = None,
        filename: str = "usage.json",
    ) -> None:
        self.dir = Path(data_dir)
        self.path = self.dir / filename
        self.lock = asyncio.Lock()
        self._warn = warn or (lambda _msg: None)

    def load(self) -> dict[str, dict]:
        try:
            raw = json.loads(self.path.read_bytes())
        except FileNotFoundError:
            return empty_usage()
        except ValueError as e:
            self._warn(f"[头像圣诞帽] 用量文件 {self.path.name} 已损坏，按空数据处理: {e!r}")
            try:
                self.path.replace(self.path.with_name(self.path.name + ".bad"))
            except OSError:
                pass
            return empty_usage()
        return normalize_usage(raw)

    def save(self, data: Mapping[str, Any]) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(
            dir=self.dir, prefix=self.path.name + ".", suffix=".tmp"
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=1, sort_keys=True)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, self.path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise


# ==================== 并发与防重入门控 ====================


class ConcurrencyGate:
    """受 `asyncio.Lock` 保护的单人防重入 + 全局并发计数门控。"""

    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self.in_flight_users: set[str] = set()
        self.active_count: int = 0

    async def try_acquire(self, uid: str, max_concurrency: int) -> str | None:
        """尝试占槽：成功返回 None；否则返回 `"user_busy"` 或 `"global_busy"`。"""
        uid_s = str(uid)
        limit = max(1, int(max_concurrency))
        async with self._lock:
            if uid_s in self.in_flight_users:
                return "user_busy"
            if self.active_count >= limit:
                return "global_busy"
            self.in_flight_users.add(uid_s)
            self.active_count += 1
            return None

    async def release(self, uid: str) -> None:
        """幂等释放用户槽位。"""
        uid_s = str(uid)
        async with self._lock:
            if uid_s in self.in_flight_users:
                self.in_flight_users.remove(uid_s)
                self.active_count = max(0, self.active_count - 1)
