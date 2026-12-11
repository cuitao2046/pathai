# -*- coding: utf-8 -*-
"""日志脱敏：用户原始语音文本不落盘（评审 §9）。

语音转写可能含隐私内容（去向、身体状况等），INFO/WARNING 日志只允许出现
不可逆摘要，既能把同一次请求的多条日志关联起来，又不保存原文。
"""
from __future__ import annotations

import hashlib


def text_digest(text: object) -> str:
    """返回「短哈希 + 长度」摘要，替代日志里的用户原文。"""
    raw = "" if text is None else str(text)
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12]
    return f"sha256:{digest} len={len(raw)}"
