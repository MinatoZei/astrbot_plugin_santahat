"""头像圣诞帽（astrbot_plugin_santahat）AstrBot 插件包。

入口插件类 `SantaHatPlugin` 定义在 `main.py`；
纯逻辑与持久化在 `santahat_logic.py`（仅标准库，零 AstrBot 依赖）；
异步 HTTP 与图像处理在 `image_client.py`（仅 httpx + Pillow，零 AstrBot 依赖）。
"""
