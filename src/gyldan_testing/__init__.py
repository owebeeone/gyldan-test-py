"""The pure Python reference database. No native or test-framework imports."""

from .storage import MemoryStorage

__all__ = ["MemoryStorage"]
