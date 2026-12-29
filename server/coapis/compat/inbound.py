"""转发桩：块尺子的唯一实现仍在 compat/msg.py。

本文件一度想独立承担"2.x 入站归一"，但 ``compat/msg.py`` 里的
``normalize_content`` / ``_normalize_block`` 才是全库唯一入口（构造期与
赋值期都走它）。留两份实现必然分叉，所以这里只保留惰性转发，避免误引用。
"""
from . import msg as _msg


def __getattr__(name: str):  # PEP 562 惰性转发
    return getattr(_msg, name)
