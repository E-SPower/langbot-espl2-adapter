"""ESPL v3 (E-SP-Line2) platform adapter for LangBot.

Only :class:`~espl_adapter.adapter.EsplAdapter` is public; the transport,
protocol, converter and platform-API modules are implementation detail.

LangBot loads the adapter from ``adapter.py`` via the manifest ``execution``
block, so importing this package is enough to expose the entry point.
"""

from __future__ import annotations

from .adapter import ADAPTER_NAME, ADAPTER_VERSION, EsplAdapter

__all__ = ["ADAPTER_NAME", "ADAPTER_VERSION", "EsplAdapter"]
