"""头像圣诞帽（astrbot_plugin_santahat）：AstrBot 插件入口层。

职责刻意保持薄且清晰：
- 纯逻辑、配置归一化、触发解析、用量存储与并发门控 → `santahat_logic.py`
- 异步 HTTP、自定义 CA TLS、SSRF 防护与 Pillow 图像处理 → `image_client.py`
- 本文件仅负责 AstrBot 事件适配、表情回应、群名片查询、MediaResolver 读图与回复发送。

铁律：回复里绝不构造真 At 组件，提到人一律渲染为纯文字「@群名片」或「群名片」。
"""

from __future__ import annotations

import asyncio
import time
import traceback
from pathlib import Path
from typing import Any

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, MessageChain, filter
from astrbot.api.message_components import (
    At,  # 仅用于 isinstance 识别入站消息段，绝不构造
    Image,
    Plain,
    Reply,
)
from astrbot.api.star import Context, Star
from astrbot.core.utils.astrbot_path import get_astrbot_plugin_data_path
from astrbot.core.utils.media_utils import MediaResolver

from .image_client import (
    MAX_INPUT_IMAGE_BYTES,
    EditRequest,
    ImageInputError,
    SantaHatError,
    fetch_qq_avatar,
    prepare_avatar_png,
    prepare_image_png,
    run_edit_request,
    validate_api_config,
)
from .santahat_logic import (
    MODE_AVATAR,
    MODE_IMAGE,
    PLUGIN_NAME,
    ConcurrencyGate,
    EditPreset,
    RuntimeConfig,
    TriggerMatch,
    UsageStore,
    beijing_today,
    check_limit,
    dedupe_image_refs,
    extract_onebot_image_refs,
    extract_reaction_message_id,
    format_mention,
    load_runtime_config,
    match_trigger_text,
    parse_trigger,
    record_success,
    redact_secret,
)

MSG_USER_BUSY = "⏳ 你上一张圣诞帽还在生成中，请稍等一下~"
MSG_GLOBAL_BUSY = "🎅 当前排队戴圣诞帽的人有点多，请稍后再试~"
MSG_COOLDOWN = "⏳ 刚戴过圣诞帽，休息 {seconds} 秒再来吧~"
MSG_DAILY_LIMIT = "⛔ 今天戴圣诞帽的次数用完啦（每天 {limit} 次），明天再来吧~"
MSG_ERROR = "😵 戴圣诞帽时出了点小问题，请稍后再试试吧~"


class SantaHatPlugin(Star):
    """给 QQ 头像或图片自然戴上圣诞帽的独立插件。"""

    def __init__(self, context: Context, config: AstrBotConfig | None = None) -> None:
        super().__init__(context)
        self.config: Any = config if config is not None else {}
        self.store = UsageStore(
            Path(get_astrbot_plugin_data_path()) / PLUGIN_NAME,
            warn=lambda msg: logger.warning(msg),
        )
        self.gate = ConcurrencyGate()

    # ==================== 事件入口 ====================

    @filter.event_message_type(filter.EventMessageType.ALL)
    async def on_message(self, event: AstrMessageEvent):
        """监听群聊与私聊消息，精确命中触发词后执行头像/图片改图。

        Pipeline 时序要点（已核对 AstrBot v4.30.3）：
        - 不能看 `event.is_wake`：注册 `EventMessageType.ALL` 后 WakingCheckStage 会对每条消息
          把它设为 True；实际是否被唤醒须看 `event.is_at_or_wake_command`。
        - 命中触发词后立即调用 `event.should_call_llm(True)` 禁止默认 LLM 接话。
        - 不能在 `yield` 之前调用 `event.stop_event()`，否则 PipelineScheduler 会跳过
          ResultDecorateStage / RespondStage 导致消息被吞；须在 `yield` 之后再 `stop_event()`。
        - 并发槽位在 `yield` 前通过 `try ... finally` 释放，避免 `aclosing()` 提前关闭生成器时泄漏。
        """
        raw_segments, text_chunks, has_msg_img, has_reply_img, pending_reply_ids = (
            self._extract_segments(event)
        )
        if any(seg[0] == "other" for seg in raw_segments):
            return

        cfg = load_runtime_config(self.config)
        preset = cfg.default_preset()

        bot_id = str(event.get_self_id() or "").strip()
        sender_id = str(event.get_sender_id() or "").strip()
        group_id = str(event.get_group_id() or "").strip()
        is_private = (not group_id) or bool(event.is_private_chat())
        is_waked = bool(getattr(event, "is_at_or_wake_command", False))
        consumed_wake_prefix = str(event.get_extra("_consumed_wake_prefix", "") or "")
        wake_prefixes = self._get_wake_prefixes(event)
        raw_message_str = str(getattr(event, "message_str", "") or "")

        local_match = parse_trigger(
            raw_segments,
            trigger_words=preset.trigger_words,
            bot_id=bot_id,
            sender_id=sender_id,
            is_private=is_private,
            is_waked=is_waked,
            raw_message_str=raw_message_str,
            wake_prefixes=wake_prefixes,
            consumed_wake_prefix=consumed_wake_prefix,
            allow_bare_self_trigger=cfg.allow_bare_self_trigger,
            preset_id=preset.preset_id,
        )

        # 总开关关闭或群在黑名单：仅在命中触发词时静默吞掉，绝不干扰普通聊天与其他插件
        in_blacklist = bool(group_id and not is_private and group_id in cfg.group_blacklist)
        if not cfg.enable or in_blacklist:
            if local_match is not None:
                event.should_call_llm(True)
                event.stop_event()
            return

        match = local_match
        # 若消息引用了旧消息但 Reply.chain 为空（例如适配器拉取失败），仅在文本已精确匹配触发词时
        # 补查一次只读 get_msg，确保「引用图片 > 自动带上的 @原发送者 / 裸发自戴」优先级稳定生效。
        if not has_msg_img and not has_reply_img and pending_reply_ids:
            probe_chunks = text_chunks if text_chunks else ([raw_message_str] if raw_message_str else [])
            probe_word, _, _ = match_trigger_text(
                probe_chunks,
                preset.trigger_words,
                wake_prefixes=wake_prefixes,
                consumed_wake_prefix=consumed_wake_prefix,
            )
            if probe_word is not None:
                fetched_imgs = await self._fetch_reply_images(event, pending_reply_ids[0])
                if fetched_imgs:
                    patched = self._inject_reply_images(
                        raw_segments, pending_reply_ids[0], fetched_imgs
                    )
                    match = parse_trigger(
                        patched,
                        trigger_words=preset.trigger_words,
                        bot_id=bot_id,
                        sender_id=sender_id,
                        is_private=is_private,
                        is_waked=is_waked,
                        raw_message_str=raw_message_str,
                        wake_prefixes=wake_prefixes,
                        consumed_wake_prefix=consumed_wake_prefix,
                        allow_bare_self_trigger=cfg.allow_bare_self_trigger,
                        preset_id=preset.preset_id,
                    )

        if match is None:
            return

        # 确认命中触发词：立即阻止默认 LLM 接话
        event.should_call_llm(True)

        # 1) 前置配置校验（缺 API Key、非法 Base URL、无效/不存在 CA 证书立即报错，不贴表情不占槽）
        try:
            validate_api_config(
                api_base_url=cfg.api_base_url,
                api_key=cfg.api_key,
                model=cfg.model,
                prompt=preset.prompt,
                ca_cert=cfg.ca_cert,
            )
        except SantaHatError as exc:
            logger.warning(f"[头像圣诞帽] 配置校验失败: {redact_secret(exc, cfg.api_key)}")
            yield self._plain_result(event, exc.user_message)
            event.stop_event()
            return

        # 2) 单人防重入 + 全局并发限制
        user_key = sender_id or f"anon:{event.get_session_id()}"
        busy_reason = await self.gate.try_acquire(user_key, cfg.max_concurrency)
        if busy_reason == "user_busy":
            yield self._plain_result(event, MSG_USER_BUSY)
            event.stop_event()
            return
        if busy_reason == "global_busy":
            yield self._plain_result(event, MSG_GLOBAL_BUSY)
            event.stop_event()
            return

        result_to_yield = None
        try:
            result_to_yield = await self._handle_match(
                event,
                cfg=cfg,
                preset=preset,
                match=match,
                sender_id=sender_id,
                user_key=user_key,
                group_id=group_id,
                is_private=is_private,
            )
        except SantaHatError as exc:
            logger.warning(f"[头像圣诞帽] 生成失败: {redact_secret(exc, cfg.api_key)}")
            result_to_yield = self._plain_result(event, exc.user_message)
        except Exception as exc:
            safe_tb = redact_secret(traceback.format_exc(), cfg.api_key)
            logger.error(
                f"[头像圣诞帽] 未预期异常: {redact_secret(repr(exc), cfg.api_key)}\n{safe_tb}"
            )
            result_to_yield = self._plain_result(event, MSG_ERROR)
        finally:
            await self.gate.release(user_key)

        if result_to_yield is not None:
            yield result_to_yield
        event.stop_event()

    # ==================== 核心执行流程 ====================

    async def _handle_match(
        self,
        event: AstrMessageEvent,
        *,
        cfg: RuntimeConfig,
        preset: EditPreset,
        match: TriggerMatch,
        sender_id: str,
        user_key: str,
        group_id: str,
        is_private: bool,
    ):
        # 检查每日限额与单人冷却（此时不扣次数、不写冷却）
        today = beijing_today()
        now_ts = time.time()
        async with self.store.lock:
            usage = self.store.load()
        limit_reason, limit_val = check_limit(
            usage,
            user_key,
            today,
            now_ts,
            cfg.cooldown_seconds,
            cfg.daily_limit,
        )
        if limit_reason == "daily_limit":
            return self._plain_result(event, MSG_DAILY_LIMIT.format(limit=limit_val))
        if limit_reason == "cooldown":
            return self._plain_result(event, MSG_COOLDOWN.format(seconds=limit_val))

        target_name = ""
        if match.mode == MODE_AVATAR and match.target_qq:
            target_name = await self._resolve_target_name(
                event,
                target_qq=match.target_qq,
                hint_name=match.target_name,
                sender_id=sender_id,
                group_id=group_id,
                is_private=is_private,
            )

        # 默认在触发消息下贴表情回应（失败只记 warning，绝不影响后续生图）
        if cfg.reaction_emoji_enabled and cfg.reaction_emoji_id:
            await self._send_reaction_emoji(
                event,
                emoji_id=cfg.reaction_emoji_id,
                emoji_type=cfg.reaction_emoji_type,
            )

        # 可选文字等待提示（默认关闭；纯文字假 @，绝不发真 At）
        if cfg.send_waiting_tip:
            if match.mode == MODE_AVATAR:
                mention = format_mention(target_name, cfg.at_text)
                tip = preset.avatar_waiting_template.format(mention=mention)
            else:
                tip = preset.image_waiting_text
            try:
                await event.send(MessageChain([Plain(tip)]))
            except Exception as exc:
                logger.warning(f"[头像圣诞帽] 发送等待提示失败（继续生图）: {exc!r}")

        # 获取并预处理输入图（头像模式居中 pad 正方形；图片模式严格保留原宽高比）
        if match.mode == MODE_IMAGE:
            raw_input = await self._load_image_refs(
                match.image_refs, timeout_seconds=cfg.timeout_seconds
            )
            input_png = await asyncio.to_thread(prepare_image_png, raw_input)
        else:
            assert match.target_qq is not None
            raw_input = await fetch_qq_avatar(
                match.target_qq,
                timeout=min(20.0, float(cfg.timeout_seconds)),
            )
            input_png = await asyncio.to_thread(prepare_avatar_png, raw_input)

        edit_req = EditRequest(
            image_png=input_png,
            api_base_url=cfg.api_base_url,
            api_key=cfg.api_key,
            model=cfg.model,
            prompt=preset.prompt,
            mode=match.mode,
            image_size=cfg.image_size,
            image_quality=cfg.image_quality,
            ca_cert=cfg.ca_cert,
            timeout_seconds=cfg.timeout_seconds,
            max_retries=cfg.max_retries,
            output_size=cfg.output_size,
            output_format=cfg.output_format,
        )
        edit_res = await run_edit_request(
            edit_req,
            on_retry=lambda attempt, total, detail, wait: logger.warning(
                f"[头像圣诞帽] 第 {attempt}/{total} 次生图遇到瞬态错误，"
                f"{wait:.0f}s 后重试: {redact_secret(detail, cfg.api_key)[:200]}"
            ),
        )

        # 仅在成功生成有效图片后写入冷却并扣减每日次数；写盘失败不阻止把已生成的图发给用户
        try:
            async with self.store.lock:
                fresh = self.store.load()
                record_success(fresh, user_key, beijing_today(), time.time())
                self.store.save(fresh)
        except Exception as exc:
            logger.warning(f"[头像圣诞帽] 记录用量失败（不影响发图）: {exc!r}")

        logger.info(
            f"[头像圣诞帽] 生成成功 mode={match.mode} source={match.image_source or 'qq'} "
            f"size={edit_res.width}x{edit_res.height} fmt={edit_res.output_format} "
            f"bytes={len(edit_res.image_bytes)} attempts={edit_res.attempts} "
            f"elapsed={edit_res.elapsed}s"
        )

        img_comp = Image.fromBytes(edit_res.image_bytes)
        if match.mode == MODE_AVATAR:
            mention = format_mention(target_name, cfg.at_text)
            text = preset.avatar_reply_template.format(mention=mention)
            chain = [Plain(text), img_comp]
        else:
            chain = [Plain(preset.image_reply_text), img_comp]
        return self._chain_result(event, chain)

    # ==================== 消息段与辅助方法 ====================

    @staticmethod
    def _image_comp_refs(comp: Any) -> tuple[str, ...]:
        return dedupe_image_refs(getattr(comp, "url", None), getattr(comp, "file", None))

    @classmethod
    def _extract_segments(
        cls, event: AstrMessageEvent
    ) -> tuple[list[tuple[Any, ...]], list[str], bool, bool, list[str]]:
        segments: list[tuple[Any, ...]] = []
        text_chunks: list[str] = []
        has_msg_img = False
        has_reply_img = False
        pending_reply_ids: list[str] = []

        for comp in event.get_messages():
            if isinstance(comp, At):
                qq = str(getattr(comp, "qq", "") or "")
                name = str(getattr(comp, "name", "") or "")
                segments.append(("at", qq, name))
            elif isinstance(comp, Plain):
                txt = str(getattr(comp, "text", "") or "")
                text_chunks.append(txt)
                segments.append(("text", txt))
            elif isinstance(comp, Image):
                has_msg_img = True
                refs = cls._image_comp_refs(comp)
                segments.append(("image", *(refs if refs else ("",))))
            elif isinstance(comp, Reply):
                rid = str(getattr(comp, "id", "") or "").strip()
                reply_chain = getattr(comp, "chain", None) or []
                reply_imgs: list[tuple[str, ...]] = []
                for sub in reply_chain:
                    if isinstance(sub, Image):
                        sub_refs = cls._image_comp_refs(sub)
                        reply_imgs.append(sub_refs if sub_refs else ("",))
                if reply_imgs:
                    has_reply_img = True
                elif not reply_chain and rid:
                    pending_reply_ids.append(rid)
                segments.append(("reply", rid, tuple(reply_imgs)))
            else:
                segments.append(("other", type(comp).__name__))

        return segments, text_chunks, has_msg_img, has_reply_img, pending_reply_ids

    @staticmethod
    def _inject_reply_images(
        segments: list[tuple[Any, ...]],
        reply_id: str,
        images: list[tuple[str, ...]],
    ) -> list[tuple[Any, ...]]:
        patched: list[tuple[Any, ...]] = []
        done = False
        for seg in segments:
            if not done and seg[0] == "reply" and seg[1] == reply_id:
                patched.append(("reply", reply_id, tuple(images)))
                done = True
            else:
                patched.append(seg)
        return patched

    def _get_wake_prefixes(self, event: AstrMessageEvent) -> list[str]:
        try:
            umo = getattr(event, "unified_msg_origin", None)
            effective = self.context.get_config(umo=umo)
            if effective and isinstance(effective.get("wake_prefix"), (list, tuple)):
                return [str(p) for p in effective["wake_prefix"] if p is not None]
        except Exception:
            pass
        return ["/"]

    @staticmethod
    def _routing_params(event: AstrMessageEvent) -> dict[str, Any]:
        self_id = str(event.get_self_id() or "").strip()
        if self_id.isascii() and self_id.isdigit():
            return {"self_id": int(self_id)}
        return {}

    async def _fetch_reply_images(
        self, event: AstrMessageEvent, reply_id: str
    ) -> list[tuple[str, ...]]:
        """当 Reply.chain 为空时，只读调用 OneBot `get_msg` 检查被引用消息是否含图。"""
        mid = extract_reaction_message_id(None, reply_id)
        if mid is None:
            return []
        bot = getattr(event, "bot", None)
        if bot is None or not hasattr(bot, "call_action"):
            return []
        try:
            payload = await bot.call_action(
                "get_msg",
                message_id=mid,
                **self._routing_params(event),
            )
        except Exception as exc:
            logger.debug(f"[头像圣诞帽] 补查引用消息 get_msg({mid}) 失败: {exc!r}")
            return []
        return extract_onebot_image_refs(payload)

    async def _send_reaction_emoji(
        self,
        event: AstrMessageEvent,
        *,
        emoji_id: str,
        emoji_type: str | None = None,
    ) -> None:
        """在群聊触发消息下贴 QQ 表情回应；任何异常只记 warning，绝不影响后续流程。"""
        if not event.get_group_id():
            return
        bot = getattr(event, "bot", None)
        if bot is None:
            return
        has_call_action = hasattr(bot, "call_action")
        has_direct = hasattr(bot, "set_msg_emoji_like")
        if not has_call_action and not has_direct:
            return

        msg_obj = getattr(event, "message_obj", None)
        message_id = extract_reaction_message_id(
            getattr(msg_obj, "raw_message", None),
            getattr(msg_obj, "message_id", None),
        )
        if message_id is None:
            logger.debug("[头像圣诞帽] 跳过表情回应：无法提取有效 message_id")
            return

        params: dict[str, Any] = {
            "message_id": message_id,
            "emoji_id": str(emoji_id),
            "set": True,
            **self._routing_params(event),
        }
        if emoji_type:
            params["emoji_type"] = emoji_type

        try:
            if has_call_action:
                await bot.call_action("set_msg_emoji_like", **params)
            else:
                await bot.set_msg_emoji_like(**params)
        except Exception as exc:
            logger.warning(
                f"[头像圣诞帽] 表情回应失败 (message_id={message_id}, emoji_id={emoji_id}): {exc!r}"
            )

    async def _resolve_target_name(
        self,
        event: AstrMessageEvent,
        *,
        target_qq: str,
        hint_name: str,
        sender_id: str,
        group_id: str,
        is_private: bool,
    ) -> str:
        """按优先级解析纯文字显示名：At.name → 群名片/昵称 → 发送者名 → QQ 号。"""
        hint = str(hint_name or "").strip()
        if hint and hint != target_qq:
            return hint

        if target_qq == sender_id:
            sender_name = str(event.get_sender_name() or "").strip()
            if sender_name and sender_name != target_qq:
                return sender_name

        if group_id and not is_private and group_id.isascii() and group_id.isdigit():
            bot = getattr(event, "bot", None)
            if bot is not None and hasattr(bot, "call_action"):
                try:
                    info = await bot.call_action(
                        "get_group_member_info",
                        group_id=int(group_id),
                        user_id=int(target_qq),
                        no_cache=False,
                        **self._routing_params(event),
                    )
                    if isinstance(info, dict):
                        if isinstance(info.get("data"), dict):
                            info = info["data"]
                        card = str(info.get("card") or "").strip()
                        nick = str(info.get("nickname") or "").strip()
                        if card:
                            return card
                        if nick:
                            return nick
                except Exception:
                    pass

        if target_qq == sender_id:
            sender_name = str(event.get_sender_name() or "").strip()
            if sender_name:
                return sender_name
        return target_qq

    async def _load_image_refs(
        self, image_refs: tuple[str, ...], *, timeout_seconds: int
    ) -> bytes:
        """通过 AstrBot `MediaResolver.as_path()` 读取输入图片字节（自动清理临时文件，上限 15 MB）。"""
        candidates = [r for r in image_refs if r]
        if not candidates:
            raise ImageInputError(
                "图片消息段缺少有效的 url 和 file",
                user_message="😵 无法读取图片地址，请重新发送图片后再试~",
            )

        dl_timeout = min(45.0, max(10.0, float(timeout_seconds)))
        last_err = "unknown error"

        for ref in candidates:
            try:
                async with asyncio.timeout(dl_timeout):
                    async with MediaResolver(ref, media_type="image").as_path() as resolved:
                        size = await asyncio.to_thread(lambda p=resolved.path: p.stat().st_size)
                        if size <= 0:
                            last_err = "图片文件为空"
                            continue
                        if size > MAX_INPUT_IMAGE_BYTES:
                            raise ImageInputError(
                                f"输入图片体积超限 ({size} > {MAX_INPUT_IMAGE_BYTES} bytes)",
                                user_message="😵 这张图片太大啦（上限 15 MB），压缩一下再试吧~",
                            )
                        data = await asyncio.to_thread(resolved.read_bytes)
                        if len(data) > MAX_INPUT_IMAGE_BYTES:
                            raise ImageInputError(
                                f"输入图片体积超限 ({len(data)} > {MAX_INPUT_IMAGE_BYTES} bytes)",
                                user_message="😵 这张图片太大啦（上限 15 MB），压缩一下再试吧~",
                            )
                        if not data:
                            last_err = "图片字节为空"
                            continue
                        return data
            except ImageInputError:
                raise
            except TimeoutError:
                last_err = f"读取图片超时 (>{dl_timeout:.0f}s)"
                continue
            except Exception as exc:
                last_err = f"{type(exc).__name__}: {exc}"
                continue

        raise ImageInputError(
            f"读取输入图片失败: {last_err}",
            user_message="😵 读取图片失败了（可能链接已过期），重新发一张试试吧~",
        )

    @staticmethod
    def _plain_result(event: AstrMessageEvent, text: str):
        res = event.plain_result(text)
        if hasattr(res, "use_t2i"):
            res.use_t2i(False)
        return res

    @staticmethod
    def _chain_result(event: AstrMessageEvent, chain: list[Any]):
        res = event.chain_result(chain)
        if hasattr(res, "use_t2i"):
            res.use_t2i(False)
        return res
