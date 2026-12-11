"""Verifica el algoritmo en DOS PASOS, la segunda pasada (compilados), limpieza de temporales y reconciliación split."""

import json
from pathlib import Path
from typing import Any

import pandas as pd
import pypdf

from automata_v2.config import cargar_config
from automata_v2.nucleo.estado import EstadoCarpeta, EstadoLote
from automata_v2.preparacion.preliminar import ejecutar_preliminar
from automata_v2.proceso.lote_sync import procesar_expediente
from automata_v2.proceso.split import reconciliar_subpartes_split


def _escribir_reglas_canonicas(ruta: Path) -> Path:
    def fila(id_doc: int, tipo: str, desc_tipo: str, req_id: str, desc_req: str, output: str) -> dict[str, object]:
        return {
            "id documento": id_doc,
            "tipo de documento": tipo,
            "descripcion tipo de documento": desc_tipo,
            "id_requisito": req_id,
            "descripcion requisito": desc_req,
            "output": output,
        }

    filas = [
        fila(1, "documento_id", "documento de identidad", "documento_id_tipo", "tipo de identificación", "string"),
        fila(2, "contrato_laboral", "contrato laboral", "contrato_laboral_fecha", "fecha", "formato:aaaammdd"),
        fila(2, "contrato_laboral", "contrato laboral", "contrato_laboral_firma", "firma", "SI/NO"),
        fila(2, "contrato_laboral", "contrato laboral", "contrato_laboral_ciudad", "ciudad", "string"),
        fila(4, "curso_cultura", "certificado de curso de cultura", "curso_cultura_firma", "firma", "SI/NO"),
        fila(31, "compilado", "compilado multipágina", "compilado_resumen", "resumen", "string"),
        fila(32, "otros", "tipo residual", "otros_comentario", "comentario", "string"),
    ]

    ruta.parent.mkdir(parents=True, exist_ok=True)
    with pd.ExcelWriter(ruta, engine="odf") as writer:
        pd.DataFrame(filas).to_excel(writer, sheet_name="Hoja 1", index=False)
    return ruta


def _crear_pdf(ruta: Path, paginas: int) -> None:
    ruta.parent.mkdir(parents=True, exist_ok=True)
    w = pypdf.PdfWriter()
    for _ in range(paginas):
        w.add_blank_page(width=595, height=842)
    with open(ruta, "wb") as f:
        w.write(f)


class _ClienteFakeDosPasadas:
    """Mock determinista que simula Paso 1 -> Paso 2 (requisitos) y 2da pasada (segmentador + segs)."""

    def __init__(self, fallar_segmento_p2: bool = False):
        self.fallar_segmento_p2 = fallar_segmento_p2
        self.llamadas: list[tuple[str, str, str]] = []

    def invocar_con_escalado_fiabilidad(
        self,
        ruta_archivo: Path,
        mime_type: str,
        prompt_usuario: str,
        sistema_cacheado: str,
        schema_dict: dict[str, Any],
        effort_inicial: str,
        max_tokens: int,
        log_context: str = "",
        unidad: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        nombre = ruta_archivo.name
        self.llamadas.append(("paso1", nombre, effort_inicial))

        # Respuesta heurística de segmento en compilado
        if "Opciones válidas para este segmento" in sistema_cacheado:
            if "seg002" in nombre and self.fallar_segmento_p2:
                raise RuntimeError("Fallo transitorio simulado en segmento 2")
            if "seg002" in nombre:
                # Simula corrección a 'otros' y valida id=32 (nunca 4_otros.json)
                return {
                    "json_obj": {
                        "id_documento": 32,
                        "tipo_documento": "otros",
                        "verificacion_identidad": "SIN_DATOS",
                        "verificacion_nombre": "NO",
                    "razon_clasificacion": "Documento no coincide",
                    "fiabilidad": 0.95,
                    "pagina_evidencia": 3,
                    "texto_identificador": "segmento residual",
                    "evidencia_real": True,
                },
                "usage": {"input_tokens": 500, "output_tokens": 50},
                "costo_usd": 0.0001,
                "thinking_usado": effort_inicial,
            }
            return {
                "json_obj": {
                    "id_documento": 1,
                    "tipo_documento": "documento_id",
                    "verificacion_identidad": "SI",
                    "verificacion_nombre": "SI",
                    "razon_clasificacion": "Cédula clara",
                    "fiabilidad": 0.99,
                    "pagina_evidencia": 1,
                    "texto_identificador": "documento_id",
                    "evidencia_real": True,
                },
                "usage": {"input_tokens": 500, "output_tokens": 50},
                "costo_usd": 0.0001,
                "thinking_usado": effort_inicial,
            }

        # Paso 1 unidad suelta
        if "compilado" in nombre:
            return {
                "json_obj": {
                    "id_documento": 31,
                    "tipo_documento": "compilado",
                    "verificacion_identidad": "SI",
                    "verificacion_nombre": "SI",
                    "razon_clasificacion": "Contiene múltiples documentos",
                    "fiabilidad": 0.96,
                    "pagina_evidencia": 1,
                    "texto_identificador": "compilado multiple documentos",
                    "evidencia_real": True,
                },
                "usage": {"input_tokens": 800, "output_tokens": 60},
                "costo_usd": 0.0002,
                "thinking_usado": effort_inicial,
            }

        return {
            "json_obj": {
                "id_documento": 2,
                "tipo_documento": "contrato_laboral",
                "verificacion_identidad": "SI",
                "verificacion_nombre": "SI",
                    "razon_clasificacion": "Contrato laboral",
                    "fiabilidad": 0.98,
                    "pagina_evidencia": 1,
                    "texto_identificador": "contrato laboral",
                    "evidencia_real": True,
                },
            "usage": {"input_tokens": 600, "output_tokens": 50},
            "costo_usd": 0.0002,
            "thinking_usado": effort_inicial,
        }

    def invocar_estructurado(
        self,
        ruta_archivo: Path,
        mime_type: str,
        prompt_usuario: str,
        sistema_cacheado: str,
        schema_dict: dict[str, Any],
        effort: str = "medium",
        max_tokens: int = 1024,
        log_context: str = "",
        unidad: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        nombre = ruta_archivo.name
        self.llamadas.append(("paso2_o_seg", nombre, effort))

        if "segmentos" in schema_dict.get("properties", {}):
            return {
                "json_obj": {
                    "segmentos": [
                        {"pagina_inicio": 1, "pagina_fin": 2, "id_documento": 1, "tipo_documento": "documento_id"},
                        {"pagina_inicio": 3, "pagina_fin": 4, "id_documento": 4, "tipo_documento": "curso_cultura"},
                    ]
                },
                "usage": {"input_tokens": 1200, "output_tokens": 120},
                "costo_usd": 0.0004,
                "thinking_usado": effort,
            }

        # Paso 2 requisitos: entrega todos los campos esperados en el schema
        props = schema_dict.get("properties", {})
        res = {}
        for k in props:
            if k == "contrato_laboral_fecha":
                res[k] = "20260901"
            elif k in ("contrato_laboral_firma",):
                res[k] = "SI"
            elif k == "contrato_laboral_ciudad":
                res[k] = "BOGOTA"
            elif k == "documento_id_tipo":
                res[k] = "CC"
            else:
                res[k] = "N/A"
        return {
            "json_obj": res,
            "usage": {"input_tokens": 400, "output_tokens": 40},
            "costo_usd": 0.0001,
            "thinking_usado": effort,
        }


def test_dos_pasos_segunda_pasada_reintento_parcial_y_limpieza_temporales(tmp_path: Path):
    origen = tmp_path / "origen"
    work = tmp_path / "work"
    exp_dir = origen / "ASESOR" / "CLIENTE" / "79976825 JUAN TEST"
    _crear_pdf(exp_dir / "contrato.pdf", paginas=2)
    _crear_pdf(exp_dir / "compilado_mix.pdf", paginas=4)

    rules = _escribir_reglas_canonicas(work / origen.name / "reglas.ods")
    cfg = cargar_config(
        ruta_origen=origen,
        ruta_base_work=work,
        ruta_ods_reglas=rules,
        proveedor_ia="anthropic",
        limpiar_temp_segmentos=True,
    )
    assert cfg.ruta_work == cfg.ruta_auditoria
    assert cfg.ruta_auditoria == work / origen.name

    inv = ejecutar_preliminar(cfg, exportar_ods=False)
    exp = next(iter(inv["expedientes"].values()))
    key = exp["expediente_key"]

    estado_lote = EstadoLote(cfg.ruta_salida_json)
    estado_lote.inicializar_checklist([key])

    # Corrida 1: segmento 2 falla; debe terminar PARCIAL y segmento 1 SÍ debe persistir en JSON
    cli_fail = _ClienteFakeDosPasadas(fallar_segmento_p2=True)
    r1 = procesar_expediente(exp, cfg, cli_fail, estado_lote)
    assert r1["estado"] == "PARCIAL"

    carpeta_out = cfg.ruta_salida_json / key
    assert (carpeta_out / "2_contrato_laboral.json").exists()
    data_contrato = json.loads((carpeta_out / "2_contrato_laboral.json").read_text(encoding="utf-8"))
    # Verifica Paso 2 ejecutado sobre contrato_laboral
    assert data_contrato["contrato_laboral_fecha"] == "20260901"
    assert data_contrato["contrato_laboral_ciudad"] == "BOGOTA"
    # Trazabilidad de validación de IA presente en el JSON de salida
    assert data_contrato["ia_validacion"] == {"paso1": {}, "paso2": {}}
    # Verifica segmento 1 persistido con Paso 2 documento_id_tipo='CC'
    assert (carpeta_out / "1_documento_id.json").exists()
    seg1 = json.loads((carpeta_out / "1_documento_id.json").read_text(encoding="utf-8"))
    assert seg1["documento_id_tipo"] == "CC"
    assert seg1["ia_validacion"] == {"paso1": {}, "paso2": {}}

    # Los PDFs temporales de segmentos DEBEN haberse eliminado tras verificarse
    assert not any(cfg.ruta_temp_segmentos.rglob("*.pdf"))

    # Corrida 2: reintento NO debe volver a segmentar el compilado ni re-llamar contrato/seg1
    cli_ok = _ClienteFakeDosPasadas(fallar_segmento_p2=False)
    r2 = procesar_expediente(exp, cfg, cli_ok, estado_lote)
    assert r2["estado"] == "COMPLETADO"

    llamadas_paso1_o_seg = [c for c in cli_ok.llamadas]
    assert len(llamadas_paso1_o_seg) == 2  # Solo seg002 (paso1 heurístico + paso2 otros_comentario)
    assert not any("compilado_mix" in c[1] for c in llamadas_paso1_o_seg)

    # Verifica fin del bug '4_otros.json': el segmento bajado a 'otros' DEBE llamarse 32_otros.json
    assert not (carpeta_out / "4_otros.json").exists()
    assert (carpeta_out / "32_otros.json").exists()
    assert not any(cfg.ruta_temp_segmentos.rglob("*.pdf"))

    # Los JSONs y checklists permanecen persistentes
    assert (carpeta_out / "0_ecumenico.json").exists()
    assert (carpeta_out / EstadoCarpeta.ARCHIVO).exists()
    assert (cfg.ruta_salida_json / EstadoLote.ARCHIVO).exists()


def test_reconciliacion_3_partes_descarta_corte_medio_y_deduplica(tmp_path: Path):
    carpeta = tmp_path / "salida_exp"
    carpeta.mkdir(parents=True)

    # Documento partido en el corte p22|23 visto incompleto en mitad_1 (18-22) y mitad_2 (23-25),
    # pero visto COMPLETO en puente (18-25), más un duplicado interior (5-8)
    ejemplos = {
        "9_arl.json": {
            "id_documento": 9, "tipo_documento": "arl", "verificacion_identidad": "SI",
            "verificacion_nombre": "SI", "fiabilidad": 0.90, "split_grupo_id": "g1",
            "rol_split": "mitad_1", "rango_global_inicio": 5, "rango_global_fin": 8,
            "punto_corte_siguiente": 22, "es_segmento": True,
        },
        "10_ccf.json": {  # Borde cortado en mitad_1 (termina justo en 22)
            "id_documento": 10, "tipo_documento": "ccf", "verificacion_identidad": "SIN_DATOS",
            "verificacion_nombre": "NO", "fiabilidad": 0.65, "split_grupo_id": "g1",
            "rol_split": "mitad_1", "rango_global_inicio": 18, "rango_global_fin": 22,
            "punto_corte_siguiente": 22, "es_segmento": True,
        },
        "10_ccf_1.json": {  # Borde cortado en mitad_2 (empieza justo en 23)
            "id_documento": 10, "tipo_documento": "ccf", "verificacion_identidad": "SIN_DATOS",
            "verificacion_nombre": "NO", "fiabilidad": 0.70, "split_grupo_id": "g1",
            "rol_split": "mitad_2", "rango_global_inicio": 23, "rango_global_fin": 25,
            "punto_corte_siguiente": 22, "es_segmento": True,
        },
        "10_ccf_2.json": {  # Puente lo captura íntegro cruzando 22->23!
            "id_documento": 10, "tipo_documento": "ccf", "verificacion_identidad": "SI",
            "verificacion_nombre": "SI", "fiabilidad": 0.99, "split_grupo_id": "g1",
            "rol_split": "puente", "rango_global_inicio": 18, "rango_global_fin": 25,
            "punto_corte_siguiente": 22, "es_segmento": True,
        },
        "9_arl_1.json": {  # Duplicado interior menor fiabilidad en puente
            "id_documento": 9, "tipo_documento": "arl", "verificacion_identidad": "SI",
            "verificacion_nombre": "SI", "fiabilidad": 0.85, "split_grupo_id": "g1",
            "rol_split": "puente", "rango_global_inicio": 5, "rango_global_fin": 8,
            "punto_corte_siguiente": 22, "es_segmento": True,
        },
    }
    for nombre, payload in ejemplos.items():
        (carpeta / nombre).write_text(json.dumps(payload), encoding="utf-8")

    stats = reconciliar_subpartes_split(carpeta)
    assert stats["descartados_puente"] == 2
    assert stats["duplicados_split"] == 1

    assert json.loads((carpeta / "10_ccf.json").read_text())["descartado_por_puente"] is True
    assert json.loads((carpeta / "10_ccf_1.json").read_text())["descartado_por_puente"] is True
    assert not json.loads((carpeta / "10_ccf_2.json").read_text()).get("descartado_por_puente")
    assert json.loads((carpeta / "9_arl_1.json").read_text())["duplicado_split_de"] == "9_arl.json"
