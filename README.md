# 头像圣诞帽（astrbot_plugin_santahat）

AstrBot 独立插件：给 QQ 头像或群聊/私聊图片自然 P 上一顶红白圣诞帽。

- 平台：AstrBot v4.30.3 + NapCat / aiocqhttp（OneBot v11），支持群聊与私聊。
- 依赖：**零额外 pip 依赖**，直接复用 AstrBot 镜像内预装的 `httpx` 与 `Pillow`。
- 接口：调用 OpenAI 兼容的 `/v1/images/edits` 接口（默认模型 `gpt-image-2.6`），支持自定义 Base URL、API Key、模型名及可选自定义 CA 证书。
- 群聊友好：
  - 收到指令后默认在触发消息下**贴一个 QQ 表情回应**（`set_msg_emoji_like`，默认 `124`=OK），不再发「正在生成」刷屏；
  - 回复中**绝不构造真 At 组件**，提到人一律为纯文字「@群名片」（假 @），不会提醒任何人。

## 安装

在 AstrBot WebUI → 插件管理 → 安装插件 中直接填入本仓库地址：

```text
https://github.com/MinatoZei/astrbot_plugin_santahat
```

安装后在插件配置页填写 `api_base_url`、`api_key`（以及按需填写 `model` 和可选 `ca_cert`）即可直接使用。

## 用法

默认触发词：`圣诞帽`、`加圣诞帽`、`戴圣诞帽`、`带圣诞帽`（可在配置修改）。

**精确匹配原则**：整条消息的文本（去掉首尾空白、零宽字符、可选单个 `/` 或唤醒词后）必须**精确等于**触发词。正常聊天夹带关键词（如「我想买个圣诞帽」「这个圣诞帽好看吗」）或附加多余文字（如「圣诞帽 戴两个」）**不会触发**，既防误触发也防提示词注入。

### 触发方式与优先级

当一条消息同时满足多种条件时，按以下顺序生效：

1. **当前消息带图** → **图片模式**（给附带的第一张图戴圣诞帽）
   - 例：`[图片] 圣诞帽`、`加圣诞帽 [图片]`、`@机器人 [图片] 戴圣诞帽`
2. **引用 / 回复带图消息** → **图片模式**（给被引用的第一张图戴圣诞帽）
   - 例：回复某张图片发 `圣诞帽`（即使手机 QQ 回复时自动带了 `@原发送者`，也会优先 P 被引用的图）
3. **群聊 `@对方`** → **头像模式**（给第一个被 `@` 的群友头像戴圣诞帽）
   - 例：`@张三 圣诞帽`、`@张三 加圣诞帽`、`圣诞帽 @张三`、`/圣诞帽 @张三`、`@张三 /戴圣诞帽`、`@机器人 @张三 圣诞帽`
4. **群聊仅 `@机器人`** → **头像模式**
   - 不带 `/`（`@机器人 圣诞帽`）：给**机器人自己**的头像戴圣诞帽
   - 带 `/`（`@机器人 /圣诞帽`）：视为唤醒指令，给**发送者自己**的头像戴圣诞帽
5. **仅 `@全体成员`** → 忽略不触发
6. **无图、无 `@`** → **头像模式（给发送者自己戴）**
   - 群聊直接发 `圣诞帽`（默认 `allow_bare_self_trigger=true` 生效）
   - 群聊带 `/` 或唤醒词（如 `/圣诞帽`）
   - 私聊直接发 `圣诞帽` 或 `/圣诞帽`
   - 若关闭 `allow_bare_self_trigger`，则群聊裸发 `圣诞帽` 不触发，须带 `/` 或唤醒词

混有语音、视频、文件、QQ 表情等无关消息段时不会触发。

### 头像模式 vs 图片模式

| 维度 | 头像模式 | 图片模式 |
|---|---|---|
| 输入来源 | 拉取目标 QQ 640px 头像（上限 15 MB） | 通过 `MediaResolver` 读取附带/引用图片（上限 15 MB） |
| 输入预处理 | 动图取首帧、修正 EXIF 方向、透明合成白底；非正方形按边缘中位色居中 pad 成正方形；长边限 2048px | 动图取首帧、修正 EXIF 方向、透明合成白底；**保持原始宽高比，不 pad 不裁切**；长边限 2048px |
| 接口 `size` | 按 `image_size` 发送（默认 `1024x1024`，留空不传） | **省略 `size` 字段**，让模型跟随原图比例 |
| 输出后处理 | `output_size > 0` 时居中裁正方形并 LANCZOS 缩放到 `output_size × output_size`（默认 640） | **保持生成比例不裁正方形**；仅当长边 > 1600px 时等比缩小 |
| 回复文案 | `🎅 已给 @群名片 戴上圣诞帽啦~` + 图片（纯文字假 @） | `🎅 戴好啦~` + 图片 |

## 配置项

全部配置项仅使用 `bool` / `int` / `string` 三种基础类型，在 AstrBot WebUI → 插件 → 头像圣诞帽 → 配置中修改（或编辑 `data/config/astrbot_plugin_santahat_config.json`，含密钥时建议权限 `600`）：

| 配置项 | 类型 | 默认值 | 说明 |
|---|---|---|---|
| `enable` | bool | `true` | 插件总开关；关闭后命中触发词的消息会被静默吞掉，不交给默认 LLM |
| `api_base_url` | string | `""` | OpenAI 兼容 Base URL，如 `https://api.openai.com/v1` 或自建中转地址（带/不带 `/v1` 或完整 `/v1/images/edits` 均可） |
| `api_key` | string | `""` | Bearer Token API Key（源码不硬编码，线上单独填写） |
| `model` | string | `gpt-image-2.6` | 改图模型名 |
| `ca_cert` | string | `""` | 可选自定义 CA 证书：留空走系统 CA/HTTP；支持容器内 PEM 路径或直接粘贴 PEM 正文（兼容单行 `\n` 转义）。填错会明确报错，绝不跳过 TLS 校验 |
| `image_size` | string | `1024x1024` | 头像模式请求 `size`（留空不传；图片模式自动省略） |
| `image_quality` | string | `medium` | 请求 `quality`（`low`/`medium`/`high`/`auto`，留空不传） |
| `output_size` | int | `640` | 头像模式输出正方形边长（0–2048，0 为原生尺寸） |
| `output_format` | string | `png` | 输出格式：`png` 或 `jpeg`（非法值回落 `png`） |
| `prompt` | string | 内置通用提示词 | 改图提示词，内置多种边界情况处理（原帽替换防叠帽、全盔保留、耳朵/角/配饰自然避让、姿态与紧构图、多主体及无头物体/风景） |
| `trigger_words` | string | `圣诞帽,加圣诞帽,戴圣诞帽,带圣诞帽` | 触发词列表（逗号/中文逗号分隔，精确匹配） |
| `allow_bare_self_trigger` | bool | `true` | 群聊直接发触发词（无 `/` 无 `@`）是否给发送者自己戴 |
| `timeout_seconds` | int | `180` | 接口读超时秒数（10–600）；**超时绝不重试**以防重复计费 |
| `max_retries` | int | `1` | 瞬态错误（429/502/503/504、`invalid sse data json`、空图/截断图）额外重试次数（0–3） |
| `cooldown_seconds` | int | `30` | 单人冷却秒数（0–86400，0 不限；仅成功后记录） |
| `daily_limit` | int | `10` | 每人每天成功次数上限（北京时间自然日，0–1000，0 不限；失败不扣） |
| `max_concurrency` | int | `2` | 全局同时生图最大并发数（1–10）；同人同时最多 1 个请求 |
| `reaction_emoji_enabled` | bool | `true` | 收到指令开始处理时在对方消息下贴 QQ 表情回应 |
| `reaction_emoji_id` | string | `124` | 回应表情 ID（默认 `124`=OK；常用 `76`=赞、`66`=爱心、`320`=庆祝、`147`=棒棒糖；留空不贴） |
| `reaction_emoji_type` | string | `""` | 可选 `emoji_type`（正整数如 `1`/`2`，留空不传由 NapCat 自动推断） |
| `send_waiting_tip` | bool | `false` | 是否在开始生图前发送文字等待提示（默认关闭） |
| `at_text` | bool | `true` | 头像模式回复名字前是否加纯文字 `@`（两种设置都不会真 @ 人） |
| `group_blacklist` | string | `""` | 禁用的群号列表（逗号/中文逗号/分号/空格分隔） |

## 数据与安全

- 用量文件：`data/plugin_data/astrbot_plugin_santahat/usage.json`（临时文件 + `fsync` + `os.replace` 原子写入，损坏自动改名 `usage.json.bad` 隔离，自动清理 7 天前旧日期记录）。
- 密钥脱敏：所有日志、异常与回退提示均经过 `redact_secret` 脱敏，绝不输出 `api_key` 或 `Authorization` / `Bearer` 凭证。
- SSRF 防护：若接口返回 `data[0].url` 而非 `b64_json`，仅放行与 `api_base_url` 同 host 或解析后全部为公网 IP 的 `http`/`https` 地址，并逐跳校验重定向。
- 无磁盘残留：输出图片通过 `Image.fromBytes` 发送，输入图片通过 `MediaResolver.as_path()` 上下文管理器自动清理临时文件。
- 不走代理：所有 `httpx.AsyncClient` 显式设置 `trust_env=False`。

## 目录结构

- `main.py`：AstrBot 插件入口 `SantaHatPlugin(Star)`
- `santahat_logic.py`：纯逻辑、配置归一化、触发解析、`UsageStore`、`ConcurrencyGate`（仅标准库）
- `image_client.py`：异步 HTTP、自定义 CA 校验、SSRF 防护、Pillow 预处理与后处理（零 AstrBot 依赖）
- `metadata.yaml`、`_conf_schema.json`、`__init__.py`、`README.md`、`LICENSE`
