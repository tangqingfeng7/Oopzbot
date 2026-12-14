import base64
import io
from typing import Protocol, cast

import qrcode  # type: ignore[reportMissingModuleSource]


class _PngImage(Protocol):
    """qrcode Pillow 后端实际提供、但第三方类型声明未完整描述的保存契约。"""

    def save(self, stream: io.BytesIO, format: str = "PNG", **kwargs: object) -> None:
        ...


def _make_qr_data_uri(content: str) -> str:
    """把登录 URL 渲染为前端可直接展示的二维码 PNG。"""
    image = cast(_PngImage, qrcode.make(content))
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    encoded = base64.b64encode(buffer.getvalue()).decode("ascii")
    return f"data:image/png;base64,{encoded}"
