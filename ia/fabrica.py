"""Selección del cliente de IA según `proveedor_ia` de config.py."""

from __future__ import annotations

from automata_v2.config import ConfigSistema
from automata_v2.ia.base import ClienteIA


def crear_cliente_ia(cfg: ConfigSistema) -> ClienteIA:
    if cfg.proveedor_ia == "local":
        from automata_v2.ia.cliente_local import ClienteIALocal

        return ClienteIALocal(cfg)
    from automata_v2.ia.cliente_anthropic import ClienteAnthropicHaiku

    return ClienteAnthropicHaiku(cfg)
