"""Pruebas del cliente local OpenAI-compatible con transporte simulado."""

from pathlib import Path

import httpx
import pytest

from automata_v2.ia.cliente_local import ClienteIALocal
from automata_v2.ia.fabrica import crear_cliente_ia
from automata_v2.config import cargar_config
from automata_v2.nucleo.reintentos import RespuestaInvalidaEstructuraIA, RespuestaInvalidaIA


def _cfg(tmp_path: Path, **overrides):
    base = {
        "ruta_base_work": tmp_path / "work",
        "ruta_origen": tmp_path / "origen",
        "proveedor_ia": "local",
        "url_base_local": "http://local.test/v1",
        "max_reintentos": 1,
        "espera_base": 0,
    }
    base.update(overrides)
    return cargar_config(**base)


def _png(tmp_path: Path) -> Path:
    ruta = tmp_path / "doc.png"
    ruta.write_bytes(
        b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
        b"\x08\x06\x00\x00\x00\x1f\x15\xc4\x89\x00\x00\x00\nIDATx\x9cc\x00\x01"
        b"\x00\x00\x05\x00\x01\r\n-\xb4\x00\x00\x00\x00IEND\xaeB`\x82"
    )
    return ruta


def _handler(vision: bool = True, contenido: str = '{"valor": 7}', status: int = 200):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/models"):
            return httpx.Response(200, json={
                "data": [{
                    "id": "qwen4-35b-a3b-ud-q6_k_xl",
                    "max_model_len": 262144,
                    "architecture": {"input_modalities": ["text", "image"]},
                }]
            })
        if request.url.path.endswith("/status"):
            return httpx.Response(200, json={
                "vision": {"enabled": vision, "available": vision},
                "concurrency": {"serving": 1},
            })
        if request.url.path.endswith("/chat/completions"):
            if status != 200:
                return httpx.Response(status, json={"error": "fallo"})
            return httpx.Response(200, json={
                "choices": [{
                    "message": {"content": contenido},
                    "finish_reason": "stop",
                }],
                "usage": {
                    "prompt_tokens": 12,
                    "completion_tokens": 3,
                    "total_tokens": 15,
                    "prompt_tokens_details": {"cached_tokens": 2},
                },
            })
        return httpx.Response(404)
    return handler


def _cliente(tmp_path: Path, handler) -> ClienteIALocal:
    cfg = _cfg(tmp_path)
    return ClienteIALocal(cfg, client=httpx.Client(transport=httpx.MockTransport(handler)))


def test_factory_selecciona_local_y_anthropic(tmp_path: Path) -> None:
    cfg_local = _cfg(tmp_path)
    assert isinstance(crear_cliente_ia(cfg_local), ClienteIALocal)
    cfg_anthropic = cargar_config(anthropic_api_key="test", proveedor_ia="anthropic", ruta_base_work=tmp_path / "w", ruta_origen=tmp_path / "o")
    assert crear_cliente_ia(cfg_anthropic).__class__.__name__ == "ClienteAnthropicHaiku"


def test_params_imagen_sin_document_y_thinking_off(tmp_path: Path) -> None:
    cliente = _cliente(tmp_path, _handler())
    params = cliente.construir_params_mensaje(
        ruta_archivo=_png(tmp_path),
        mime_type="image/png",
        prompt_usuario="describe",
        sistema_cacheado="sistema",
        schema_dict={"type": "object", "properties": {"valor": {"type": "integer"}}, "required": ["valor"]},
        effort="medium",
        max_tokens=100,
    )
    assert params["model"] == "qwen4-35b-a3b-ud-q6_k_xl"
    assert params["chat_template_kwargs"] == {"enable_thinking": False}
    assert params["response_format"]["type"] == "json_schema"
    partes = params["messages"][1]["content"]
    assert not any(parte.get("type") == "document" for parte in partes)
    assert any(parte.get("type") == "image_url" for parte in partes)


def test_invocar_estructurado_valida_y_normaliza_usage(tmp_path: Path) -> None:
    cliente = _cliente(tmp_path, _handler())
    res = cliente.invocar_estructurado(
        ruta_archivo=_png(tmp_path),
        mime_type="image/png",
        prompt_usuario="devuelve valor",
        sistema_cacheado="sistema",
        schema_dict={"type": "object", "properties": {"valor": {"type": "integer"}}, "required": ["valor"]},
        effort="low",
        max_tokens=100,
    )
    assert res["json_obj"] == {"valor": 7}
    assert res["costo_usd"] == 0.0
    assert res["usage"]["input_tokens"] == 12
    assert res["usage"]["cache_read_input_tokens"] == 2
    assert res["usage"]["output_tokens"] == 3


def test_schema_invalido_falla(tmp_path: Path) -> None:
    cliente = _cliente(tmp_path, _handler(contenido='{"otro": 1}'))
    with pytest.raises(RespuestaInvalidaIA):
        cliente.invocar_estructurado(
            ruta_archivo=_png(tmp_path),
            mime_type="image/png",
            prompt_usuario="devuelve valor",
            sistema_cacheado="sistema",
            schema_dict={"type": "object", "properties": {"valor": {"type": "integer"}}, "required": ["valor"]},
            effort="low",
            max_tokens=100,
        )


def test_preflight_rechaza_imagen_sin_vision(tmp_path: Path) -> None:
    cliente = _cliente(tmp_path, _handler(vision=False))
    with pytest.raises(RuntimeError, match="visión"):
        cliente.invocar_estructurado(
            ruta_archivo=_png(tmp_path),
            mime_type="image/png",
            prompt_usuario="describe",
            sistema_cacheado="sistema",
            schema_dict={"type": "object"},
            effort="low",
            max_tokens=100,
        )


_SCHEMA_ESTRICTO = {
    "type": "object",
    "properties": {"valor": {"type": "integer"}},
    "required": ["valor"],
    "additionalProperties": False,
}


def _handler_chat(contenidos: list[str], requests_chat: list[dict]):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/models"):
            return httpx.Response(200, json={
                "data": [{
                    "id": "qwen4-35b-a3b-ud-q6_k_xl",
                    "max_model_len": 262144,
                    "architecture": {"input_modalities": ["text", "image"]},
                }]
            })
        if request.url.path.endswith("/status"):
            return httpx.Response(200, json={
                "vision": {"enabled": True, "available": True},
                "concurrency": {"serving": 1},
            })
        if request.url.path.endswith("/chat/completions"):
            import json as _json
            requests_chat.append(_json.loads(request.content))
            contenido = contenidos[min(len(requests_chat) - 1, len(contenidos) - 1)]
            return httpx.Response(200, json={
                "choices": [{
                    "message": {"content": contenido},
                    "finish_reason": "stop",
                }],
                "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
            })
        return httpx.Response(404)
    return handler


def _cliente_con_handler(tmp_path: Path, handler, **cfg_overrides) -> ClienteIALocal:
    cfg = _cfg(tmp_path, **cfg_overrides)
    return ClienteIALocal(cfg, client=httpx.Client(transport=httpx.MockTransport(handler)))


def _invocar(cliente: ClienteIALocal, tmp_path: Path):
    return cliente.invocar_estructurado(
        ruta_archivo=_png(tmp_path),
        mime_type="image/png",
        prompt_usuario="devuelve valor",
        sistema_cacheado="sistema",
        schema_dict=_SCHEMA_ESTRICTO,
        effort="low",
        max_tokens=100,
    )


def test_estructura_invalida_reintenta_una_vez_con_correccion(tmp_path: Path) -> None:
    requests_chat: list[dict] = []
    handler = _handler_chat(
        ['{"valor": 7, "comentario": "extra"}', '{"valor": 7}'],
        requests_chat,
    )
    cliente = _cliente_con_handler(tmp_path, handler, max_reintentos=5, espera_base=0)

    res = _invocar(cliente, tmp_path)

    assert res["json_obj"] == {"valor": 7}
    assert res["validacion"]["corregido"] is True
    assert "comentario" in res["validacion"]["mensaje_error"]
    assert len(requests_chat) == 2
    sistema_correccion = requests_chat[1]["messages"][0]["content"]
    assert "CORRECCIÓN OBLIGATORIA" in sistema_correccion
    assert "comentario" in sistema_correccion


def test_estructura_invalida_persistente_falla_en_dos_llamadas(tmp_path: Path) -> None:
    requests_chat: list[dict] = []
    handler = _handler_chat(['{"valor": 7, "comentario": "extra"}'], requests_chat)
    cliente = _cliente_con_handler(tmp_path, handler, max_reintentos=5, espera_base=0)

    with pytest.raises(RespuestaInvalidaEstructuraIA, match="comentario"):
        _invocar(cliente, tmp_path)

    assert len(requests_chat) == 2  # petición original + una corrección, sin bucle de 5


def test_error_de_conexion_si_reintenta_con_backoff(tmp_path: Path) -> None:
    intentos = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/models"):
            return httpx.Response(200, json={
                "data": [{
                    "id": "qwen4-35b-a3b-ud-q6_k_xl",
                    "max_model_len": 262144,
                    "architecture": {"input_modalities": ["text", "image"]},
                }]
            })
        if request.url.path.endswith("/status"):
            return httpx.Response(200, json={
                "vision": {"enabled": True, "available": True},
                "concurrency": {"serving": 1},
            })
        if request.url.path.endswith("/chat/completions"):
            intentos["n"] += 1
            raise httpx.ConnectError("connection refused", request=request)
        return httpx.Response(404)

    cliente = _cliente_con_handler(tmp_path, handler, max_reintentos=3, espera_base=0)
    with pytest.raises(ConnectionError):
        _invocar(cliente, tmp_path)

    assert intentos["n"] == 3


def test_limpiar_cache_no_toca_otras_rutas(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    cliente = ClienteIALocal(cfg, client=httpx.Client(transport=httpx.MockTransport(_handler())))
    cliente._cache_keys.add("clave")
    objetivo = Path(cfg.ruta_temp_render) / "clave"
    objetivo.mkdir(parents=True)
    (objetivo / "p0001.png").write_bytes(b"x")
    cliente.limpiar_cache_expediente()
    assert not objetivo.exists()
    assert cliente._cache_keys == set()
